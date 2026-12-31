"""取得済みのデータを dev-status の区分に当てはめる。"""

import hmac
import math
import re
import secrets
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from heapq import nlargest

from recorders.state_io import TASK_HINT, WINDOWS

from .claude import ACTION_STATES, FAULT_STATES, HIDDEN_STATES, SESSION_RETENTION, USAGE_MISSING
from .sources import BOT_ID, BOT_STATES, JST, display_time, iso, timestamp

MODES = ("summary", "detail", "action")
_BOT_CARD_KEY_SECRET = secrets.token_bytes(32)
CLAUDE_USAGE_MAX_AGE = 5 * 3600
SECTIONS = ("action", "running", "usage", "next", "deps", "stalls", "today", "projects",
            "freshness", "safety_warnings", "bots")
WARNING_HISTORY_LIMIT = 100
AI_NOTE = "推奨順・依存は AI の推定が必要（dev-status で確認）"
GROUPS = {
    "FX分析": ("FX",),
    "収益化": ("MR",),
    "インフラ・基盤": ("RB", "RD", "VR", "VCA", "OP", "INF", "VM", "TR", "CDX"),
    "運用ツール": ("CRV", "XO", "XI"),
    "家計簿": ("HB",),
    "バックテスト": ("BT",),
}

# codex-delegation/lib/common.sh の SECRET_RE と同じパターン。
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|"
    r"eyJ[A-Za-z0-9_-]{20,}\.|-----BEGIN [A-Z ]*PRIVATE KEY-----|hooks\.slack\.com/services/)"
)
SESSION_DISPLAY_KEY = re.compile(r"[0-9a-f]{8}")
OID_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,64}(?![0-9a-f])", re.I)
SECRET_SUFFIX_RE = re.compile(
    r"hooks\.slack\.com/services/[^\s`'\"<>（）()]+"
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_.-]+"
)
EMAIL_RE = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")
FIELD_RE = re.compile(
    r"(?:pid|account|user|token|password|passwd|secret|key|cookie|session)\s*[=:]\s*\S+", re.I
)
URL_SCHEME = r"[A-Za-zＡ-Ｚａ-ｚ][A-Za-zＡ-Ｚａ-ｚ0-9０-９+.\-＋．－]*[:：][/／]{2}"
DOMAIN_LABEL = r"[^\W_](?:[^\W_]|-(?=[^\W_]))*"
FILE_EXTENSIONS = r"md|py|txt|json|jsonl|sh|bash|yaml|yml|toml|csv|log|html|css|js|ts|xml|ini|conf"
URL_DOMAIN_PATH = (
    rf"(?<![\w./\\-])(?:{DOMAIN_LABEL}\.)+"
    rf"(?!(?ai:{FILE_EXTENSIONS})/)[^\W\d_]{{2,}}/"
)
URL_START = rf"(?:{URL_SCHEME}|(?ai:www\.)|{URL_DOMAIN_PATH})"
URL_TAIL = r"\S*"
URL_RE = re.compile(URL_START + URL_TAIL)
RESPONSE_URL_RE = re.compile(rf"(?:{URL_START}|[:：][/／]{{2}}){URL_TAIL}")
URL_PLACEHOLDER = "（URL省略）"
SAFETY_WARNING = "安全上の警告"
NANOSECOND_RE = re.compile(r"(?<=\d{2}:\d{2}:\d{2})[.,]\d{7,9}")
PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|(?:~|\.{1,2})?/|\bruns[/\\])"
    r"[^\s`'\"<>「」『』（）()\[\]、。]+"
    r"|\b[A-Z][A-Z0-9-]*-\d{8}-\d{6}-[A-Za-z0-9]{8}\b"
)


def omit_path(match):
    value = match[0]
    if re.fullmatch(r"/(?:[A-Z][A-Z0-9-]*|\d{1,2})", value):
        if match.start() and match.string[match.start() - 1].isalnum():
            return value
    if value.startswith("/") and match.start():
        if match.string[match.start() - 1].isalnum():
            return "/…"
    return "…"


def omit_response_urls(value):
    if isinstance(value, str):
        return RESPONSE_URL_RE.sub(URL_PLACEHOLDER, value)
    if isinstance(value, dict):
        return {omit_response_urls(key): omit_response_urls(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [omit_response_urls(item) for item in value]
    return value


def redact(value, limit=160):
    if isinstance(value, str):
        value = URL_RE.sub(URL_PLACEHOLDER, value)
        value = FIELD_RE.sub("[伏せ字]", value)
        value = EMAIL_RE.sub("[伏せ字]", value)
        value = SECRET_SUFFIX_RE.sub("[伏せ字]", value)
        value = SECRET_RE.sub("[伏せ字]", value)
        value = PATH_RE.sub(omit_path, value)
        value = NANOSECOND_RE.sub("…", value)
        # 日付の YYYYMMDD は OID と区別する。
        value = OID_RE.sub(lambda match: match[0] if match[0].isdigit() and len(match[0]) == 8
                           and match[0].startswith(("19", "20")) else "…", value)
        return value[:limit]
    if isinstance(value, dict):
        cleaned = {key: redact(item, 120 if key in ("title", "status") else 160)
                   for key, item in value.items()}
        if value.keys() == {"result", "at", "exit_code"}:
            # D0 の列挙値は OID やパスとして伏せず、履歴の描画に使う。
            result = value["result"]
            if result in ("succeeded", "failed", "skipped"):
                cleaned["result"] = result
        if value.get("source") == "S":
            # 形式を検証した表示用ハッシュと ID を OID として伏せない。
            for field, pattern in (("key", SESSION_DISPLAY_KEY), ("task_hint", TASK_HINT)):
                original = value.get(field)
                if isinstance(original, str) and pattern.fullmatch(original):
                    cleaned[field] = original
        return cleaned
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def item(source, certainty="confirmed", **data):
    return dict(source=source, certainty=certainty, **data)


def board_state(status):
    for pattern, category in (
        (r"保留|一旦終了|中断|^未着手[（(][^）)]*指示待ち", "意図的な保留"),
        (r"^(完了|終了|確定)", "完了"),
        (r"^未着手", "未着手"),
        (r"^(実施中|進行中|作業中)", "進行中"),
        (r"待ち", "待ち"),
    ):
        if re.search(pattern, status):
            return category
    return "未分類"


def project_group(ident):
    matches = ((len(prefix), name) for name, prefixes in GROUPS.items()
               for prefix in prefixes if ident.startswith(prefix))
    return max(matches, key=lambda match: match[0], default=(0, "その他"))[1]


def display_stamp(value):
    return None if value is None else display_time(timestamp(value))


def run_item(record, now):
    data = {key: record[key] for key in
            ("task", "frame", "state", "start", "end")}
    age = None if record["log_mtime"] is None else max(0, int(now - record["log_mtime"]))
    state = data["state"]
    certainty = "confirmed"
    if state in ("error", "timeout") or record["exit"] not in (None, 0):
        category = "異常終了"
    elif state == "interrupted":
        category = "中断"
    elif state == "running" and age is None:
        category, certainty = "ログ未記録", "not_recorded"
    elif state == "running" and now - record["log_mtime"] >= 1800:
        category, certainty = "停滞の疑い", "estimated"
    elif state == "running" and data["start"] and now - timestamp(data["start"]) > 7200:
        category = "長時間実行"
    elif state == "running":
        category = "実行中"
    else:
        category = "終了"
    for key in ("start", "end"):
        data[key] = display_stamp(data[key])
    return item("X", certainty, **data, category=category, log_age_seconds=age)


def safety_warning(record, entry):
    hits = record.get("secret_pattern_hits", 0)
    if not (record.get("policy_violation") or hits):
        return None
    reasons = []
    if changes := record.get("undeclared_changes", 0):
        reasons.append(f"宣言外の変更 {changes}件")
    if hits:
        reasons.append(f"秘密らしい文字列 {hits}件")
    if record.get("verification_failed"):
        reasons.append("検証の失敗")
    if record.get("request_rejected"):
        reasons.append("要求の拒否")
    return item("X", category=SAFETY_WARNING,
                reasons=reasons or ["理由の内訳は記録されていません"],
                **{key: entry[key] for key in ("task", "frame", "start", "end")})


def comparison_time(epoch):
    return None if epoch is None else datetime.fromtimestamp(epoch, JST).strftime("%m-%d %H:%M:%S")


def adopted_tasks(board, updates):
    tasks = {task["id"]: task for task in board.get("tasks", [])}
    board_mtime = board.get("mtime")
    for ident in dict.fromkeys((*tasks, *updates)):
        task = tasks.get(ident)
        update = updates.get(ident, {})
        update_mtime = update.get("mtime")
        status = update.get("status")
        if status and (board_mtime is None or int(update_mtime) > int(board_mtime)):
            status = re.split(r"状態[：:]", status.replace("**", ""), maxsplit=1)[-1].strip()
            base = task or dict(id=ident, title="", next_step="")
            yield ("U", dict(base, status=status), update_mtime)
        elif task is not None:
            yield ("B", task, update_mtime)


def status_valid_until(now, snapshot):
    # キャッシュした判定が変わり得る最初の時刻。経過時間は generated_at 時点の値。
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    deadlines = [(midnight + timedelta(days=1)).timestamp()]
    for source, state in snapshot:
        if source.interval is not None and state.status == "ok":
            deadlines.append(math.nextafter(state.succeeded + source.interval * 3, math.inf))
        if source.code == "BT" and state.value:
            deadlines.extend(math.nextafter(deadline, math.inf) for row in state.value["rows"]
                             for deadline in bot_deadlines(row))
        if source.code == "U" and state.value:
            deadlines.extend(row["mtime"] + 3 * 86400 for row in state.value.values())
        if source.code == "X" and state.value:
            for record in state.value["records"]:
                if record["state"] == "running" and record["log_mtime"] is not None:
                    deadlines.append(record["log_mtime"] + 1800)
                    if record["start"]:
                        deadlines.append(math.nextafter(timestamp(record["start"]) + 7200, math.inf))
        if source.code == "S" and state.value:
            deadlines.extend(row["stamp"] + SESSION_RETENTION for row in state.value["rows"]
                             if row["category"] in HIDDEN_STATES)
        if source.code == "C" and state.value:
            deadlines.append(math.nextafter(state.value["captured"] + CLAUDE_USAGE_MAX_AGE, math.inf))
            deadlines.extend(state.value[key]["reset"] for key in WINDOWS
                             if state.value[key]["reset"] is not None)
    return min(deadline for deadline in deadlines if deadline > now)


def add_claude_sessions(sections, sessions, board_ids, now):
    if sessions is None:
        sections["running"].append(item("S", "unavailable"))
        return
    hidden = 0
    for row in sessions["rows"]:
        category = row["category"]
        elapsed = max(0, int(now - row["stamp"]))
        if category in HIDDEN_STATES and elapsed >= SESSION_RETENTION:
            hidden += 1
            continue
        entry = dict(source="S", category=category, key=row["key"], cwd_name=row["cwd_name"],
                     last_event_at=display_time(row["stamp"]), elapsed_seconds=elapsed,
                     liveness=row["liveness"])
        if row["task_hint"] in board_ids:
            entry["task_hint"] = row["task_hint"]
        sections["running"].append(entry)
        if category in ACTION_STATES:
            sections["action"].append(entry)
        if category in FAULT_STATES:
            sections["stalls"].append(entry)
    return dict(source="S", corrupt=sessions["corrupt"], skipped=sessions["skipped"], hidden=hidden)


def claude_usage(value, now):
    result = {}
    captured = value["captured"]
    old = now > captured + CLAUDE_USAGE_MAX_AGE
    for key in WINDOWS:
        used, reset = value[key]["used"], value[key]["reset"]
        result[key] = dict(used_percentage=used, remaining=None if used is None else 100 - used,
                           resets_at=display_time(reset), captured_at=display_time(captured), old=old,
                           reset_passed=reset is not None and now >= reset)
        if value.get("source") == "get_usage":
            result[key]["source"] = "get_usage"
    return result


BOT_TIMES = ("last_run", "next_run", "observed_at")


def bot_deadlines(row):
    interval = row.get("interval")
    if interval is None:
        return ()
    stamps = [row.get("last_run")]
    if row["origin"] == "status.json":
        stamps.append(row.get("observed_at"))
    return tuple(stamp + interval * 2 + 300 for stamp in stamps if stamp is not None)


def add_bots(sections, values, sources, now, bt_updated_at):
    bots = values.get("BT") or {}
    pm = values.get("PM") or {}
    statuses = {row["code"]: row["status"] for row in sources}
    pm_by_id = {}
    actions = []
    pm_rows = []
    for row in pm.get("rows", []):
        ident = row["id"]
        pm_by_id[ident] = row
        pm_rows.append(dict(row, origin="agent-hub", observed_at=display_time(row["observed_at"]),
                            expires_at=display_time(row["expires_at"])))
        if statuses.get("PM") != "ok":
            continue
        if row["stopped"]:
            actions.append(item("PM", id=ident, key="pm-stop", category="STOP", count=1))
        if row["pending"]:
            actions.append(item("PM", id=ident, key="pm-escalation", category="未回答の上申",
                                count=row["pending"]))

    rows = []
    for raw in bots.get("rows", []):
        row = {key: raw[key] for key in ("id", "name", "stage", "location", "owner", "notification", "origin")}
        state = raw["state"]
        reason = raw.get("reason")
        stamps = {key: raw.get(key) for key in BOT_TIMES}
        pm_id = raw.get("pm_id")
        if pm_id is not None:
            row["origin"] = "agent-hub"
            task = pm_by_id.get(pm_id)
            if task and statuses.get("PM") == "ok" and task["stopped"] is not None:
                stamps["observed_at"] = task["observed_at"]
                state, reason = ("paused", "STOP_FILE") if task["stopped"] else ("unknown", None)
            else:
                state = "unavailable"
                stamps["observed_at"] = None
        if state in BOT_STATES:
            if statuses.get("BT") == "stale":
                state, reason = "stale", "collection_stale"
            elif any(now > deadline for deadline in bot_deadlines(raw)):
                state, reason = "stale", "overdue"
        if state in ("failed", "stale"):
            actions.append(item("BT", id=row["id"], title=row["name"] or row["id"], key="bot-state",
                                category=state, reasons=[reason] if reason else [], count=1))
        history = raw["history"]
        summary = None
        if history:
            counts = Counter(run["result"] for run in history)
            failure = next((run["at"] for run in history if run["result"] == "failed"), None)
            summary = dict(succeeded=counts["succeeded"], failed=counts["failed"],
                           skipped=counts["skipped"], last_failure=display_time(failure))
        display_stamps = {key: display_time(stamp) for key, stamp in stamps.items()}
        if raw.get("next_run_monotonic"):
            display_stamps["next_run"] = "—（単調時計）"
        last_job = raw.get("last_job")
        if last_job is not None:
            last_job = dict(last_job, started_at=iso(last_job["started_at"], JST),
                            ended_at=iso(last_job["ended_at"], JST))
        runs = [
            dict(result=run["result"], at=iso(run["at"], JST), exit_code=run["exit_code"])
            for run in sorted(history, key=lambda run: run["at"], reverse=True)[:10]
        ]
        rows.append(dict(row, state=state, reason=reason, history=summary, last_job=last_job,
                         runs=runs, interval=raw.get("interval"),
                         last_run_at=iso(stamps["last_run"], JST),
                         next_run_at=None if raw.get("next_run_monotonic") else iso(stamps["next_run"], JST),
                         **display_stamps))
    sections["bots"] = dict(
        rows=rows, pm=pm_rows, normal=sum(row["state"] in ("running", "idle") for row in rows),
        action_count=sum(row["count"] for row in actions), generated_at_iso=iso(now, JST),
        bt_updated_at=iso(bt_updated_at, JST),
    )
    sections["action"].extend(actions)
    for origin in ("systemd", "status.json"):
        observed = [row for row in rows if row["origin"] == origin]
        if observed:
            sections["freshness"].append(dict(
                source="BT", origin=origin, count=len(observed),
                unavailable=sum(row["state"] == "unavailable" for row in observed),
                stale=sum(row["state"] == "stale" for row in observed),
                not_installed=sum(row["state"] == "not_installed" for row in observed),
            ))
    if bots:
        sections["freshness"].append(dict(source="BT", origin="D0", status=bots["history_status"]))


def build_status(collector, mode, refresh_result=None, *, captured=None):
    now, snapshot = collector.snapshot() if captured is None else captured
    sources = [state.describe(source, now) for source, state in snapshot]
    values = {source.code: state.value for source, state in snapshot}
    reasons = {row["code"]: row["reason"] for row in sources}
    board = values.get("B") or {}
    updates = values.get("U") or {}
    x_data = values.get("X") or {}
    records = x_data.get("records", [])
    active = {record["task"] for record in records if record["state"] == "running"}
    today = datetime.fromtimestamp(now).date()
    warning_date = datetime.fromtimestamp(now, JST).date()
    dates = (today.isoformat(), today.strftime("%Y%m%d"), today.strftime("%Y/%m/%d"),
             f"{today.year}年{today.month}月{today.day}日")
    sections = {key: [] for key in SECTIONS}
    sections["deps"].append(item("B", "unavailable", note=AI_NOTE))

    waiting = {}
    for row in board.get("waiting", []):
        body = row["text"]
        if not body.startswith(("なし", "完了", "確定")):
            category = "判断待ち（開始）" if "開始" in body else "判断待ち"
            waiting.setdefault(row["id"], item("B", **row, category=category))
        else:
            sections["projects"].append(dict(id=row["id"], category="補足"))

    excluded_ids = set()
    board_ids = {task["id"] for task in board.get("tasks", [])}
    for source, task, update_mtime in adopted_tasks(board, updates):
        ident = task["id"]
        status = task["status"]
        category = board_state(status)
        sections["projects"].append(dict(id=ident, category=category, group=project_group(ident)))
        if "承認待ち" in status:
            waiting.setdefault(ident, item(source, id=ident, status=status, category="判断待ち"))
        if category in ("完了", "意図的な保留"):
            if ident in board_ids:
                excluded_ids.add(ident)
        elif task["next_step"] not in ("", "—", "なし"):
            sections["next"].append(item(source, "not_recorded", **task, note=AI_NOTE))
        if category == "完了" and (any(date in status for date in dates) or
                                  source == "U" and datetime.fromtimestamp(update_mtime).date() == today):
            sections["today"].append(item(source, id=ident, title=task["title"], category=category))
        running = any(name == part or name.startswith(part + "-")
                      for part in (ident, *ident.split("/")) for name in active)
        if category == "進行中" and values.get("U") is not None and not running:
            if update_mtime is None:
                sections["stalls"].append(item(["B", "U"], "not_recorded", id=ident,
                                                note="更新記録なし"))
            elif now - update_mtime >= 3 * 86400:
                stall = item(["B", "U"], "estimated", id=ident, category="停滞の疑い",
                             updated_at=display_time(update_mtime))
                sections["stalls"].append(stall)

    for stall in sections["stalls"]:
        if stall["certainty"] != "estimated":
            continue
        ident = stall["id"]
        if ident in waiting:
            waiting[ident] = dict(waiting[ident], warning=stall["category"])
        else:
            waiting[ident] = stall
    sections["action"].extend(waiting.values())
    for candidate in board.get("priorities", []):
        title, treatment = candidate["title"], candidate["treatment"]
        if any(re.search(rf"(?<![A-Za-z0-9/-]){re.escape(ident)}(?![A-Za-z0-9/-])", text)
               for ident in excluded_ids for text in (title, treatment)):
            continue
        sections["next"].append(item("B", "not_recorded", title=title, treatment=treatment,
                                     note=AI_NOTE))

    warnings = []
    warning_counts = Counter()
    for record in records:
        entry = run_item(record, now)
        selected_today = record["selection_date"] == dates[1]
        # 過去の終了記録は安全上の警告の集計にのみ追加する。
        include_run_status = record["exit"] is None or selected_today
        if include_run_status and (record["state"] in ("running", "interrupted") or
                                   entry["category"] == "異常終了"):
            start = record["start"]
            elapsed = None if start is None else max(0, int(
                (timestamp(record["end"]) if record["end"] else now) - timestamp(start)))
            sections["running"].append(dict(entry, elapsed_seconds=elapsed))
        if include_run_status and entry["category"] in ("中断", "異常終了", "停滞の疑い"):
            issue = {key: value for key, value in entry.items() if key != "state"}
            sections["action"].append(issue)
            sections["stalls"].append(issue)
        warning = safety_warning(record, entry)
        if warning is not None:
            stamp = record["end"] or record["start"]
            warning_time = timestamp(stamp) if stamp else None
            if mode == "detail":
                warnings.append((record.get("meta_mtime", 0) if warning_time is None else warning_time,
                                 warning))
                warning_counts.update(reason.split(" ", 1)[0] for reason in warning["reasons"])
            if warning_time is not None and datetime.fromtimestamp(warning_time, JST).date() == warning_date:
                sections["action"].append(warning)
        if selected_today:
            sections["today"].append(entry)

    for code in ("Q1", "Q2", "C"):
        value = values.get(code)
        if value is not None and code == "Q1":
            windows = {}
            for key in ("primary", "secondary"):
                window = value.get(key)
                if window:
                    windows[key] = {field: window[field] for field in ("usedPercent", "windowDurationMins")
                                    if field in window}
                    if "resetsAt" in window:
                        windows[key]["resetsAt"] = display_stamp(window["resetsAt"])
            value = windows
        if code == "Q2" and value is not None:
            fields = ("frame", "remaining_runs", "remaining_seconds", "expires", "consecutive_failures", "expired")
            value = {"frames": [{key: frame[key] for key in fields if key in frame}
                                for frame in value["frames"] if frame.get("expired") == 0]}
        row = dict(source=code, data=value)
        if code == "C":
            if value is not None:
                row["data"] = claude_usage(value, now)
            elif reasons.get("C") == "NOT_RECORDED":
                row["note"] = USAGE_MISSING
        sections["usage"].append(row)
    session_counts = add_claude_sessions(sections, values.get("S"), board_ids, now)
    usage = values.get("Q2")
    if usage is not None and usage["date"] == today.isoformat():
        sections["today"].append(item("Q2", total_runs=usage["total_runs"],
                                      frames=[dict(frame=row["frame"], runs=row["runs"])
                                              for row in usage["frames"]
                                              if row.get("expired") != 1 or row["runs"] > 0]))
    else:
        sections["today"].append(item("Q2", "unavailable", total_runs=None, frames=[]))

    bt_updated_at = next((state.succeeded for source, state in snapshot if source.code == "BT"), None)
    add_bots(sections, values, sources, now, bt_updated_at)

    if mode == "summary":
        sections["next"] = sections["next"][:3]
        sections = {key: sections[key] for key in ("action", "running", "usage", "next", "freshness")}
    elif mode == "action":
        sections = {"action": sections["action"]}
    else:
        latest_warnings = nlargest(WARNING_HISTORY_LIMIT, warnings, key=lambda pair: pair[0])
        sections["safety_warnings"] = dict(total=len(warnings), counts=dict(warning_counts),
                                          rows=[row for _, row in latest_warnings])
        if board:
            sections["freshness"].append(dict(last_updated=board["last_updated"],
                                              mtime=comparison_time(board["mtime"]),
                                              error_count=len(board["errors"])))
        sections["freshness"].extend(
            dict(source="U", id=ident, mtime=comparison_time(update["mtime"])) for ident, update in updates.items()
        )
    if "freshness" in sections and session_counts is not None:
        sections["freshness"].append(session_counts)
    if "freshness" in sections and x_data.get("parse_failures"):
        sections["freshness"].append(dict(parse_failures=x_data["parse_failures"]))

    result = dict(generated_at=display_time(now), sections=sections,
                  sources=[row if row["reason"] == "NOT_RECORDED"
                           else {key: value for key, value in row.items() if key != "note"}
                           for row in sources])
    if refresh_result is not None:
        result["refresh_result"] = {
            code: {key: row[key] for key in ("status", "retry_after_seconds") if key in row}
            for code, row in refresh_result.items()
        }
    cleaned = redact(result)
    if "bots" in sections:
        # 表示 ID は伏せたまま、検証済み ID から導出したキーだけを返す。
        for raw, row in zip(sections["bots"]["rows"], cleaned["sections"]["bots"]["rows"]):
            if BOT_ID.fullmatch(raw["id"]):
                row["card_key"] = hmac.new(
                    _BOT_CARD_KEY_SECRET, raw["id"].encode("ascii"), sha256
                ).hexdigest()[:12]
    return cleaned
