"""ダッシュボードの異常通知候補をローカルに記録する。"""

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from uuid import uuid4

from .claude import FAULT_STATES
from .collector import Collector
from .rules import SESSION_DISPLAY_KEY, build_status, redact
from .sources import BOT_ID, BOT_REASONS, BOT_STATES, JST, PM_ID, make_sources

ACTION_URL = "http://localhost:8780/?mode=action"
SOURCE_NAMES = {
    "B": "進捗ボード", "U": "タスク更新記録", "X": "Codex 実行記録",
    "Q1": "Codex 公式利用枠", "Q2": "Codex 委譲枠",
    "BT": "Bot 台帳・実行状態・D0", "PM": "PM 台帳",
    "S": "Claude セッション", "C": "Claude 利用枠",
}
# 現在の build_status は取得失敗を error と表記する。
SOURCE_FAULTS = {"error": "failed", "failed": "failed", "stale": "stale",
                 "unavailable": "unavailable"}
ACTIONS = {
    "BT": {"failed": "要る", "stale": "確認だけ"},
    "PM": {"STOP": "要る", "未回答の上申": "要る"},
    "S": dict.fromkeys(FAULT_STATES, "確認だけ"),
    "source": {"failed": "確認だけ", "stale": "確認だけ", "unavailable": "確認だけ"},
}
EVENT_ACTIONS = {"回復": "不要", "判定不能": "確認だけ", "抑止": "不要"}
REASON_CODES = {
    *BOT_REASONS, "overdue", "collection_stale", "exit-code", "signal", "resources",
    "protocol", "core-dump", "watchdog", "start-limit-hit", "oom-kill", "skipped",
    "exec-condition", "STALE_AGE", "NOT_RECORDED", "NOT_FETCHED", "IMPORT_FAILED",
    "COMMAND_TIMEOUT", "COMMAND_FAILED", "INPUT_TOO_LARGE", "FETCH_FAILED",
    "PARSE_FAILED", "READ_FAILED", "NOT_IMPLEMENTED_STAGE2",
}
EXISTING = "既存通知あり"
EXTERNAL_QUOTA = {"Q1", "Q2"}
FLAP = "ばたつき"
OUTSIDE = "対象外"
TRANSITIONS = ("発生", "継続", "回復")
REMINDER_SECONDS = 24 * 3600


@dataclass
class Observation:
    faults: dict = field(default_factory=dict)
    known: set = field(default_factory=set)
    existing: set = field(default_factory=set)
    incomplete: bool = False
    outside: int = 0
    complete_sessions: set | None = None

    def knows(self, key):
        return key in self.known or (
            key[0] == "S" and self.complete_sessions is not None
            and key[1] not in self.complete_sessions
        )


def stamp(epoch):
    return datetime.fromtimestamp(epoch, JST).isoformat(timespec="seconds")


def body_for(key, name=None, reason=None):
    if key[0] == "BT" and name is not None:
        name = redact(name) if isinstance(name, str) and re.fullmatch(r"[\w ー＋+&＆-]{1,40}", name) else None
    return dict(id=key[1], name=name or key[1], state=key[2],
                reason_code=reason if isinstance(reason, str) and reason in REASON_CODES else None)


def has_notification(row):
    target = row.get("notification")
    return isinstance(target, str) and bool(
        re.fullmatch(r"slack:[a-zA-Z0-9_-]{1,40}|VM1 経由", target)
    )


def source_observation(observation, code, status, reason=None):
    if code in EXTERNAL_QUOTA:
        observation.existing.add(("source", code))
    if status == "ok":
        observation.known.update(("source", code, category) for category in ACTIONS["source"])
    elif status in SOURCE_FAULTS:
        key = ("source", code, SOURCE_FAULTS[status])
        observation.known.add(key)
        observation.faults[key] = body_for(key, SOURCE_NAMES[code], reason)


def live_observation(collector):
    collector.collect()
    captured = collector.snapshot()
    status = build_status(collector, "action", captured=captured)
    values = {source.code: state.value or {} for source, state in captured[1]}
    statuses = {row["code"]: row for row in status["sources"]}
    bots = {row["id"]: row for row in values.get("BT", {}).get("rows", [])
            if BOT_ID.fullmatch(row["id"])}
    observation = Observation()
    for code, row in statuses.items():
        if code in SOURCE_NAMES and (row["status"] == "ok" or row["status"] in SOURCE_FAULTS):
            source_observation(observation, code, row["status"], row["reason"])
        elif row["status"] != "ok":
            observation.outside += 1

    def available(code):
        return statuses.get(code, {}).get("status") == "ok"

    if available("BT"):
        for ident, bot in bots.items():
            if bot["state"] in BOT_STATES:
                observation.known.update(("BT", ident, category) for category in ACTIONS["BT"])
            if has_notification(bot):
                observation.existing.add(("BT", ident))
    if available("PM"):
        for row in values.get("PM", {}).get("rows", []):
            for field_name, category in (("stopped", "STOP"), ("pending", "未回答の上申")):
                if PM_ID.fullmatch(row["id"]) and row[field_name] is not None:
                    observation.known.add(("PM", row["id"], category))

    sessions = values.get("S", {})
    if available("S"):
        if not (sessions.get("corrupt") or sessions.get("skipped")):
            observation.complete_sessions = {row["key"] for row in sessions["rows"]}
        for row in sessions.get("rows", []):
            if SESSION_DISPLAY_KEY.fullmatch(row["key"]) and row["category"] not in (
                "不明", "再起動前の記録",
            ):
                observation.known.update(("S", row["key"], category) for category in ACTIONS["S"])

    for row in status["sections"]["action"]:
        source, category = row.get("source"), row.get("category")
        ident = row.get("key") if source == "S" else row.get("id")
        if (not isinstance(source, str) or source == "source" or
                not isinstance(category, str) or category not in ACTIONS.get(source, {}) or
                not isinstance(ident, str)):
            observation.outside += 1
            continue
        key = (source, ident, category)
        if source == "BT" and category == "stale":
            observation.known.discard(("BT", ident, "failed"))
        if key in observation.known:
            reasons = row.get("reasons", [])
            observation.faults[key] = body_for(
                key, row.get("title") if source == "BT" else None,
                reasons[0] if reasons else None,
            )
        elif source == "BT" and ident in bots and category == "stale":
            # build_status が保持した前回値の stale は異常として観測できる。
            observation.known.add(key)
            observation.faults[key] = body_for(key, row.get("title"), "collection_stale")
            if has_notification(bots[ident]):
                observation.existing.add(("BT", ident))

    observation.incomplete = (any(not available(code) for code in ("BT", "PM", "S")
                                  if code in statuses) or
                              bool(sessions.get("corrupt") or sessions.get("skipped")))
    return observation


def event(now, kind, key=None, fields=None, suppression=None, **details):
    action = EVENT_ACTIONS.get(kind)
    if action is None:
        action = ACTIONS[key[0]][key[2]]
    return dict(time=stamp(now), kind=kind, key=key,
                body=dict(fields or {}, time=stamp(now), url=ACTION_URL),
                suppression=suppression, action=action, **details)


def evaluate(state, observation, now, consecutive):
    """確認済み異常と最後の通知時刻を保持し、判定不能を回復から除外する。"""
    entries = state.setdefault("entries", {})
    events = []
    undecidable = 0
    keys = {tuple(json.loads(encoded)) for encoded in entries} | observation.faults.keys()
    for key in sorted(keys):
        encoded = json.dumps(key, ensure_ascii=False)
        entry = entries.get(encoded)
        if not observation.knows(key):
            undecidable += 1
            if entry["confirmed"]:
                entry["streak"] = 0
            else:
                del entries[encoded]
            continue
        current = observation.faults.get(key)
        if entry is None:
            entry = entries[encoded] = dict(confirmed=False, streak=0, fields=current)
        if current:
            entry["fields"] = current
        abnormal = current is not None
        if abnormal != entry["confirmed"]:
            entry["streak"] += 1
            if entry["streak"] < consecutive:
                continue
            entry["confirmed"] = abnormal
            kind = "発生" if abnormal else "回復"
        else:
            if not abnormal:
                if entry["streak"]:
                    events.append(event(now, "抑止", key, entry["fields"], FLAP))
                del entries[encoded]
                continue
            entry["streak"] = 0
            if now - entry["last"] < REMINDER_SECONDS:
                continue
            kind = "継続"
        entry["streak"] = 0
        entry["last"] = now
        fields = entry["fields"] if abnormal else dict(entry["fields"], state="解消", reason_code=None)
        events.append(event(now, kind, key, fields,
                            EXISTING if key[:2] in observation.existing else None))
        if not abnormal:
            del entries[encoded]
    if observation.incomplete or undecidable:
        events.append(event(now, "判定不能", count=undecidable))
    if observation.outside:
        events.append(event(now, "抑止", suppression=OUTSIDE, count=observation.outside))
    return events


@contextmanager
def output_directory(path):
    path = path.expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.fstat(fd).st_mode & 0o777 != 0o700:
            raise ValueError("OUTPUT_DIRECTORY_MODE")
        yield path
    finally:
        os.close(fd)


def atomic_write(path, content):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def append_events(path, events, *, retry=False):
    by_month = {}
    for row in events:
        month = row["time"][:7].replace("-", "")
        by_month.setdefault(month, []).append(row)
    for month, rows in by_month.items():
        file = path / f"dryrun-{month}.jsonl"
        fd = os.open(file, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a+b") as output:
            if os.fstat(output.fileno()).st_mode & 0o777 != 0o600:
                raise ValueError("OUTPUT_FILE_MODE")
            recorded = set()
            pending = {row["event_id"]: (encode(row) + "\n").encode() for row in rows}
            if retry:
                output.seek(0)
                while line := output.readline():
                    if not line.endswith(b"\n"):
                        # 中断した追記の末尾を取り除き、保存済みの候補から書き直す。
                        if not any(encoded.startswith(line) for encoded in pending.values()):
                            raise ValueError("OUTPUT_PARTIAL_LINE")
                        output.truncate(output.tell() - len(line))
                        break
                    ident = json.loads(line).get("event_id")
                    if ident in pending:
                        recorded.add(ident)
            output.writelines(line for ident, line in pending.items() if ident not in recorded)
            output.flush()
            os.fsync(output.fileno())


def run_live(path, consecutive, observe, clock=time.time, *, excluded_sources=()):
    with output_directory(path) as directory:
        checkpoint = directory / "last.json"
        try:
            with os.fdopen(os.open(checkpoint, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as stream:
                if os.fstat(stream.fileno()).st_mode & 0o777 != 0o600:
                    raise ValueError("OUTPUT_FILE_MODE")
                state = json.load(stream)
        except FileNotFoundError:
            state = {}
        if pending := state.pop("pending_events", []):
            append_events(directory, pending, retry=True)
        entries = state.get("entries", {})
        for code in excluded_sources:
            for category in ACTIONS["source"]:
                entries.pop(encode(("source", code, category)), None)
        try:
            observation = observe()
        except Exception:
            observation = Observation(incomplete=True)
        events = evaluate(state, observation, clock(), consecutive)
        if events:
            for row in events:
                row["event_id"] = uuid4().hex
            atomic_write(checkpoint, encode(dict(state, pending_events=events)) + "\n")
            append_events(directory, events)
        atomic_write(checkpoint, encode(state) + "\n")


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1 以上を指定してください")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description="異常通知の送らない試行モード")
    parser.add_argument("--dry-run", action="store_true", help="ローカルに記録（既定）")
    parser.add_argument("--state-dir", type=Path, help="状態と出力の保存ディレクトリ")
    parser.add_argument("--consecutive", type=positive, default=2, help="発生・回復の連続観測回数")
    parser.add_argument("--replay", type=Path, help="読み取り専用の ops-ledger ディレクトリ")
    args = parser.parse_args(argv)
    management = Path.home() / "develop/work/management"
    default = Path.home() / ".local/state/ops-notify"
    try:
        if args.replay is None:
            sources = make_sources(
                management / "board.md", management / "updates", management.parent / "codex-delegation",
            )
            collector = Collector(source for source in sources
                                  if source.code not in EXTERNAL_QUOTA and source.code != "G")
            run_live(args.state_dir or default, args.consecutive, lambda: live_observation(collector),
                     excluded_sources=EXTERNAL_QUOTA)
        else:
            from .notify_replay import run_replay

            run_replay(args.replay, args.state_dir, default, management / "bots.md", args.consecutive)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        print("通知の試行に失敗しました。入力形式と出力先の権限を確認してください。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
