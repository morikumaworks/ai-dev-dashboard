"""D0 の変更記録を10分刻みで通知判定に渡し、ローカルで評価する。"""

from collections import Counter, defaultdict
from datetime import datetime
from itertools import groupby
import json
import math
import os
from pathlib import Path
import tempfile

from recorders.ops_ledger import EVENTS, QUOTA_FIELDS, SERVICE_RESULTS, UNITS
from recorders.state_io import KEY

from .claude import EVENT_STATES
from .notify import (
    ACTIONS, EXISTING, FLAP, REMINDER_SECONDS, TRANSITIONS, Observation, atomic_write, body_for, encode,
    evaluate, has_notification, output_directory, source_observation,
)
from .rules import bot_deadlines
from .sources import BOT_SERVICES, BOARD_LIMIT, parse_bots, read_bot_file

STEP = 600
QUOTA_CODES = {"claude_quota": "C", "codex_quota": "Q1"}
KINDS = ("bot_run", "claude_session", *QUOTA_CODES)
SESSION_EVENTS = {recorded: EVENT_STATES.get(original) for original, recorded in EVENTS.items()}
RESULTS = {"succeeded", "failed", "skipped"}
BOT_REASON_CODES = {"condition", "exit_code", *(word.replace("-", "_") for word in SERVICE_RESULTS)}
REPRODUCIBLE = {
    "Bot failed": "記録対象の systemd サービスの実行結果から近似",
    "Bot stale": "現在の台帳の期待間隔と実行終了時刻から近似",
    "Claude セッションのエラー": "StopFailure と後続イベントから近似",
    "Claude / Codex 利用枠の unavailable": "D0 の unavailable から近似",
}
UNREPRODUCIBLE = [
    "PM STOP・未回答の上申、D0 にない Bot と取得元（B/U/X/Q2/BT/PM など）",
    "Claude セッションの異常終了の疑い、再起動、セッション取得失敗の厳密な区別",
    "利用枠の failed と unavailable の区別、取得元の stale、D0 に残らない取得失敗",
    "Bot の実行中・状態ファイルの優先・現在の期待間隔の過去値・PC 停止やスリープの実時刻",
]


def read_samples(directory):
    samples = []
    for kind in KINDS:
        for path in sorted(directory.glob(f"{kind}-[0-9][0-9][0-9][0-9][0-9][0-9].jsonl")):
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    row = json.loads(line)
                    time = datetime.fromisoformat(row["observed_at"])
                    if (time.tzinfo is None or row["schema"] != "ops-sample/1" or
                            row["kind"] != kind or row["quality"] not in ("ok", "unavailable") or
                            not isinstance(row["values"], dict)):
                        raise ValueError("LEDGER_SAMPLE")
                    samples.append((time.timestamp(), kind, row["quality"], row["values"]))
    return sorted(samples, key=lambda row: row[0])


def bot_metadata(ledger):
    metadata = {}
    for bot in ledger:
        service = BOT_SERVICES.get(bot.get("target"))
        if service:
            metadata[UNITS[service]] = bot
    return metadata


class ReplayObservations:
    def __init__(self, metadata):
        self.metadata = metadata
        self.bots = {}
        self.sessions = {}
        self.sessions_available = False
        self.sessions_empty = False
        self.quotas = {}

    def apply(self, sample):
        _, kind, quality, values = sample
        if kind == "bot_run":
            bot = values["bot"]
            if bot in self.metadata:
                if quality == "ok" and values.get("result") in RESULTS:
                    self.bots[bot] = values
                else:
                    self.bots[bot] = None
        elif kind in QUOTA_CODES:
            if quality == "ok" and not QUOTA_FIELDS.intersection(values):
                raise ValueError("QUOTA_SAMPLE")
            self.quotas[QUOTA_CODES[kind]] = quality
        elif quality == "unavailable":
            self.sessions_available = False
            self.sessions_empty = False
            self.sessions = dict.fromkeys(self.sessions)
        elif values.get("sessions") == 0:
            self.sessions_available = True
            self.sessions_empty = True
            self.sessions = dict.fromkeys(self.sessions, "gone")
        else:
            key = values["key"]
            event = values["event"]
            if not KEY.fullmatch(key) or event not in (*SESSION_EVENTS, "gone"):
                raise ValueError("SESSION_SAMPLE")
            self.sessions_available = True
            self.sessions_empty = False
            self.sessions[key[:8]] = event

    def observe(self, now):
        result = Observation(incomplete=(
            any(row is None for row in self.bots.values()) or
            not self.sessions_available or None in self.sessions.values()
        ))
        for code, quality in self.quotas.items():
            source_observation(result, code, "ok" if quality == "ok" else quality)
        for bot, row in self.bots.items():
            info = self.metadata[bot]
            ident = info["id"]
            if has_notification(info):
                result.existing.add(("BT", ident))
            if row is None:
                continue
            result.known.update(("BT", ident, category) for category in ACTIONS["BT"])
            ended = row.get("ended_at")
            if ended is not None and (type(ended) not in (int, float) or not math.isfinite(ended)):
                raise ValueError("BOT_SAMPLE")
            deadlines = bot_deadlines(dict(interval=info["interval"], origin="systemd",
                                           last_run=ended))
            if deadlines and now > deadlines[0]:
                category, reason = "stale", "overdue"
                result.known.discard(("BT", ident, "failed"))
            elif row["result"] == "failed":
                raw = row.get("reason_code")
                category = "failed"
                reason = raw if raw in BOT_REASON_CODES else None
                if reason and reason != "exit_code":
                    reason = reason.replace("_", "-")
            else:
                continue
            key = ("BT", ident, category)
            result.faults[key] = body_for(key, info["name"], reason)
        for ident, recorded in self.sessions.items():
            if recorded is None:
                continue
            # Notification は細分類を欠くが、StopFailure ではないイベントとして扱える。
            result.known.add(("S", ident, "エラー"))
            category = SESSION_EVENTS.get(recorded)
            if category == "エラー":
                key = ("S", ident, category)
                result.faults[key] = body_for(key)
        if self.sessions_empty:
            result.complete_sessions = set()
        return result


class ReplayExpectations:
    """入力の最終記録から各対象の正常・異常・不明を検証する。"""

    def __init__(self, samples, metadata):
        recorded_bots = {values["bot"] for _, kind, _, values in samples if kind == "bot_run"}
        self.bots = {info["id"]: (bot, info["interval"]) for bot, info in metadata.items()
                     if bot in recorded_bots}
        self.quotas = {QUOTA_CODES[kind] for _, kind, _, _ in samples if kind in QUOTA_CODES}
        self.has_sessions = any(kind == "claude_session" for _, kind, _, _ in samples)
        self.latest = {}
        self.sessions = {}
        self.session_snapshot = None

    def apply(self, sample):
        _, kind, quality, values = sample
        if kind == "bot_run":
            self.latest["bot_run", values["bot"]] = sample
        elif kind in QUOTA_CODES:
            self.latest["quota", QUOTA_CODES[kind]] = sample
        elif quality == "unavailable" or values.get("sessions") == 0:
            # 全体記録は、それ以前に見たすべてのセッションに適用する。
            self.session_snapshot = True if quality == "ok" else None
            self.sessions = dict.fromkeys(self.sessions, self.session_snapshot)
        else:
            self.sessions[values["key"][:8]] = values["event"] != "stop_failure"

    def bot_status(self, ident, now):
        bot, interval = self.bots[ident]
        sample = self.latest.get(("bot_run", bot))
        if sample is None or sample[2] != "ok":
            return None
        values = sample[3]
        ended = values.get("ended_at")
        if values.get("result") not in RESULTS:
            return None
        if interval is not None and ended is not None and now > ended + 2 * interval + 300:
            return "stale"
        return values["result"]

    def recovered(self, key, now):
        source, ident, category = key
        if source == "BT" and ident in self.bots:
            status = self.bot_status(ident, now)
            if category == "failed":
                return status in ("succeeded", "skipped")
            if category == "stale":
                return status in RESULTS
        if source == "S" and category == "エラー":
            return self.sessions.get(ident, self.session_snapshot) is True
        if source == "source" and ident in self.quotas and category == "unavailable":
            sample = self.latest.get(("quota", ident))
            return sample is not None and sample[2] == "ok"
        return False

    def coverage(self, now):
        bots = [self.bot_status(ident, now) for ident in self.bots]
        quotas = [self.latest.get(("quota", code)) for code in self.quotas]
        sessions = list(self.sessions.values())
        if self.has_sessions and not sessions:
            sessions.append(self.session_snapshot)
        known = [value is not None for value in (*bots, *quotas, *sessions)]
        if not any(known):
            return "unknown", False
        if not all(known):
            return "partial", False
        healthy = (all(status in ("succeeded", "skipped") for status in bots)
                   and all(sample[2] == "ok" for sample in quotas)
                   and all(sessions))
        return "complete", healthy


def tick(epoch):
    return math.ceil(epoch / STEP) * STEP


def replay(samples, metadata, consecutive):
    observations = ReplayObservations(metadata)
    expectations = ReplayExpectations(samples, metadata)
    state = {}
    events = []
    healthy = 0
    healthy_unexpected = 0
    invalid_recoveries = 0
    correct_recoveries = 0
    coverage = dict.fromkeys(("complete", "partial", "unknown"), 0)
    stale_candidates = []
    stale_episodes = {}
    observed_kinds = Counter(sample[1] for sample in samples)
    ticks = 0
    if samples:
        grouped = {when: list(rows) for when, rows in groupby(samples, lambda row: tick(row[0]))}
        if max(grouped) - min(grouped) > 60 * 60 * 24 * 366 * 10:
            raise ValueError("LEDGER_TIME_RANGE")
        for now in range(min(grouped), max(grouped) + 1, STEP):
            ticks += 1
            previous_bots = observations.bots.copy()
            for sample in grouped.get(now, []):
                observations.apply(sample)
                expectations.apply(sample)
            observation = observations.observe(now)
            batch = evaluate(state, observation, now, consecutive)
            events.extend(batch)
            for row in batch:
                if row["kind"] == "回復":
                    if expectations.recovered(row["key"], now):
                        correct_recoveries += 1
                    else:
                        invalid_recoveries += 1
            completeness, all_healthy = expectations.coverage(now)
            coverage[completeness] += 1
            if all_healthy:
                healthy += 1
                healthy_unexpected += sum(row["kind"] in ("発生", "継続") and
                                          row["suppression"] is None for row in batch)
            for row in batch:
                key = row["key"]
                if key and key[0] == "BT" and key[2] == "stale" and row["kind"] == "発生":
                    stale_episodes[key] = row
            # 再開が観測できた長い実行間隔を候補にする。原因は D0 から確定できない。
            for bot, current in observations.bots.items():
                key = ("BT", metadata[bot]["id"], "stale")
                if (current is not None and current != previous_bots.get(bot)
                        and key in stale_episodes and key in observation.known
                        and key not in observation.faults):
                    stale_candidates.append(stale_episodes.pop(key))
    summary = summarize(events)
    summary.update(
        samples={kind: observed_kinds[kind] for kind in KINDS}, observations=ticks,
        step_seconds=STEP, consecutive=consecutive,
        reproducible=REPRODUCIBLE, unreproducible=UNREPRODUCIBLE,
        coverage=coverage,
        recovery=dict(sent=summary["notifications"]["回復"],
                      existing_suppressed=summary["existing_by_transition"]["回復"],
                      correct=correct_recoveries, on_unknown_or_fault=invalid_recoveries,
                      unknown_observations=coverage["partial"] + coverage["unknown"]),
        healthy=dict(observations=healthy, unexpected_notifications=healthy_unexpected),
    )
    summary["false_positive_candidates"].update(
        stale_before_resumption=len(stale_candidates), stale_before_resumption_rows=stale_candidates,
    )
    return summary, events, state


def summarize(events):
    by_type_day = defaultdict(lambda: dict.fromkeys(TRANSITIONS, 0))
    suppressions = Counter()
    actions = dict.fromkeys(("要る", "確認だけ", "不要"), 0)
    notifications = dict.fromkeys(TRANSITIONS, 0)
    existing = dict.fromkeys(TRANSITIONS, 0)
    duplicates = 0
    last_notification = {}
    early_reminders = 0
    flap_rows = []
    for row in events:
        key, kind, suppression = row["key"], row["kind"], row["suppression"]
        if suppression:
            suppressions[suppression] += row.get("count", 1)
        if suppression == FLAP:
            flap_rows.append(row)
        if kind not in TRANSITIONS:
            continue
        date = row["time"][:10]
        by_type_day[(date, key[0], key[2])][kind] += 1
        if suppression == EXISTING:
            existing[kind] += 1
        else:
            notifications[kind] += 1
            actions[row["action"]] += 1
            if kind == "発生":
                duplicates += key in last_notification
            when = datetime.fromisoformat(row["time"]).timestamp()
            if kind == "継続" and key in last_notification:
                early_reminders += when - last_notification[key] < REMINDER_SECONDS
            last_notification[key] = when
        if kind == "回復":
            last_notification.pop(key, None)
    return dict(
        by_type_day=[dict(day=day, source=source, category=category, **counts)
                     for (day, source, category), counts in sorted(by_type_day.items())],
        suppressions=dict(suppressions), notifications=notifications, existing_by_transition=existing,
        duplicates=dict(repeated_onset=duplicates, early_reminders=early_reminders,
                        existing_overlap_suppressed=sum(existing.values())),
        false_positive_candidates=dict(cleared_before_confirmation=len(flap_rows), flap_rows=flap_rows),
        actions=actions,
    )


def markdown(summary):
    lines = ["# D0 replay 評価", "",
             f"入力 {sum(summary['samples'].values())} 件、観測 {summary['observations']} 回"
             f"（10分間隔、連続 {summary['consecutive']} 回）。最終記録を含む観測枠まで。",
             "", "## 再現可能な種類", ""]
    lines.extend(f"- {name} — {basis}" for name, basis in summary["reproducible"].items())
    lines.extend(["", "## 再現できない種類", "",
                  *(f"- {item}" for item in summary["unreproducible"]),
                  "", "## 日別・種類別の件数（既存通知による抑止を含む）", "",
                  "| 日付 (JST) | 情報源 | 種類 | 発生 | 継続 | 回復 |",
                  "| --- | --- | --- | ---: | ---: | ---: |"])
    for row in summary["by_type_day"]:
        lines.append("| " + " | ".join(str(row[key]) for key in
                     ("day", "source", "category", *TRANSITIONS)) + " |")
    duplicate = summary["duplicates"]
    false = summary["false_positive_candidates"]
    recovery = summary["recovery"]
    healthy = summary["healthy"]
    coverage = summary["coverage"]
    counts = lambda values: "、".join(f"{key} {count} 件" for key, count in values.items()) or "0 件"
    lines.extend(["", "## 評価", "",
                  f"- 送信予定は {counts(summary['notifications'])}。"
                  f"抑止の内訳は {counts(summary['suppressions'])}。",
                  f"- ① 重複した発生は {duplicate['repeated_onset']} 件、"
                  f"24時間未満の継続は {duplicate['early_reminders']} 件。"
                  f"既存通知との重なりの抑止は {duplicate['existing_overlap_suppressed']} 件。",
                  f"- ② 長い実行間隔の後に解消した stale は {false['stale_before_resumption']} 件。"
                  f"確定前に解消して抑止した異常は {false['cleared_before_confirmation']} 件。",
                  f"- ③ 回復の送信予定は {recovery['sent']} 件、"
                  f"既存通知による抑止は {recovery['existing_suppressed']} 件。"
                  f"入力履歴と照合した正しい回復は {recovery['correct']} 件、"
                  f"判定不能または異常継続中の誤った回復は {recovery['on_unknown_or_fault']} 件。",
                  f"- 観測の内訳は全体判定 {coverage['complete']} 回、"
                  f"部分判定 {coverage['partial']} 回、判定不能 {coverage['unknown']} 回。",
                  f"- ④ 全体を判定でき、異常がない観測は {healthy['observations']} 回。"
                  f"その際の発生・継続の送信予定は {healthy['unexpected_notifications']} 件。",
                  f"- ⑤ 送信予定の対応内訳は {counts(summary['actions'])}。",
                  "", "D0 は変更記録です。記録の間は直近の値を引き継ぎ、"
                  "同じ10分枠の変更はその枠の最終状態で評価します。"
                  "stale 候補の原因と既存チャネルでの実際の送信は D0 から確認できません。", ""])
    return "\n".join(lines)


def run_replay(ledger, output, live, bot_ledger, consecutive):
    ledger = ledger.expanduser().resolve(strict=True)
    if not ledger.is_dir():
        raise ValueError("LEDGER_DIRECTORY")
    # gettempdir() は候補の書き込み可否を試すため、ここでは呼ばない。
    temporary = output is None
    if temporary:
        configured = tempfile.tempdir or os.getenv("TMPDIR") or os.getenv("TEMP") or os.getenv("TMP")
        output = Path(os.fsdecode(configured)) if configured else Path("/tmp")
    output = output.expanduser().resolve()
    state_home = Path.home() / ".local/state"
    protected = (ledger, live, state_home / "ops-ledger", state_home / "ops-notify")
    if any(output.is_relative_to(path.expanduser().resolve()) for path in protected):
        raise ValueError("REPLAY_OUTPUT_DIRECTORY")
    metadata = bot_metadata(parse_bots(read_bot_file(bot_ledger, BOARD_LIMIT).decode("utf-8")))
    summary, events, state = replay(read_samples(ledger), metadata, consecutive)
    report = markdown(summary)
    if temporary:
        output = Path(tempfile.mkdtemp(prefix="ops-notify-replay-", dir=output))
    with output_directory(output) as directory:
        atomic_write(directory / "replay-last.json", encode(state) + "\n")
        atomic_write(directory / "replay-events.jsonl", "".join(encode(row) + "\n" for row in events))
        atomic_write(directory / "replay-summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        atomic_write(directory / "replay-summary.md", report)
    print(report)
    print("成果物の出力先", output)
