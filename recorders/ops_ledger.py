"""ローカルの運用スナップショットを月別の JSONL に追記する。"""

import argparse
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dev_dashboard import sources
from recorders import state_io

FILE_LIMIT = 5 * 1024**2
TOTAL_LIMIT = 100 * 1024**2
CODEX_INTERVAL = timedelta(minutes=55)
EVENTS = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "user_prompt_submit",
    "PermissionRequest": "permission_request",
    "Notification": "notification",
    "Stop": "stop",
    "StopFailure": "stop_failure",
    "SessionEnd": "session_end",
}
UNITS = {
    "crv-watch.service": "crv_watch",
    "ma1-run-due.service": "ma1_run_due",
    "crv-watch.timer": "crv_watch_timer",
    "ma1-due-pc.timer": "ma1_due_pc_timer",
}
ACTIVE_STATES = frozenset(
    "active reloading inactive failed activating deactivating maintenance refreshing".split()
)
FILE_STATES = frozenset(
    "enabled enabled-runtime linked linked-runtime alias masked masked-runtime "
    "static disabled indirect generated transient bad".split()
)
TIMER_FILE_STATES = {state.replace("-", "_") for state in FILE_STATES}
SERVICE_RESULTS = frozenset(
    "success resources protocol timeout exit-code signal core-dump watchdog "
    "start-limit-hit oom-kill skipped exec-condition".split()
)
SERVICE_CHANGE = ("ExecMainExitTimestamp", "Result", "ExecMainStatus", "ConditionTimestamp")
PROPERTIES = (
    "Id", "ActiveState", "Result", "ExecMainStatus", "ExecMainStartTimestamp",
    "ExecMainExitTimestamp", "ConditionResult", "ConditionTimestamp",
    "LastTriggerUSec", "UnitFileState",
)
SOURCES = {
    "claude_quota": "dev-dashboard/claude-usage",
    "claude_session": "dev-dashboard/sessions",
    "codex_quota": "codex-status",
    "bot_run": "systemd",
}
QUOTA_FIELDS = {
    f"{window}_{suffix}" for window in state_io.WINDOWS for suffix in ("used", "resets_at")
}


class LedgerError(Exception):
    """引数はコード内の固定の理由コードだけ。"""


def report(code):
    print(code, file=sys.stderr)


def allow(value, choices):
    if not isinstance(value, str) or value not in choices:
        raise LedgerError("invalid_value")
    return value


def is_number(value, lower, upper):
    return type(value) in (int, float) and lower <= value <= upper


def number(value, lower, upper):
    if not is_number(value, lower, upper):
        raise LedgerError("invalid_value")
    return value


def reset_epoch(value):
    result = state_io.epoch(value)
    if result is None:
        raise LedgerError("invalid_value")
    return result


def read_input(directory_fd, name):
    row = state_io.read_object(directory_fd, name)
    if row is None:
        raise LedgerError("invalid_input")
    return row


def claude_quota(args, previous, now):
    values = {}
    try:
        with state_io.directory(args.dashboard_state) as directory_fd:
            row = read_input(directory_fd, "claude-usage.json")
    except FileNotFoundError:
        row = {}
    for window in state_io.WINDOWS:
        entry = row.get(window)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            raise LedgerError("invalid_input")
        if entry.get("used_percentage") is not None:
            values[f"{window}_used"] = number(entry["used_percentage"], 0, 100)
        if entry.get("resets_at") is not None:
            values[f"{window}_resets_at"] = reset_epoch(entry["resets_at"])
    return ([] if previous == values else [values]), values, 0


def claude_session(args, previous, now):
    previous = previous or {}
    old_events = previous.get("events", {})
    events = {}
    samples = []
    failures = 0
    try:
        with state_io.directory(args.dashboard_state) as dashboard_fd, state_io.directory(
            "sessions", parent=dashboard_fd
        ) as directory_fd:
            for name in sorted(os.listdir(directory_fd)):
                key = name.removesuffix(".json")
                if not name.endswith(".json") or not state_io.KEY.fullmatch(key):
                    continue
                try:
                    row = read_input(directory_fd, name)
                    event = EVENTS[allow(row.get("event"), EVENTS)]
                    stamp = state_io.ns_epoch(row.get("ts_ns"))
                    if stamp is None:
                        raise LedgerError("invalid_value")
                except FileNotFoundError:
                    continue
                except (LedgerError, OSError, ValueError) as error:
                    report(error.args[0] if isinstance(error, LedgerError) else "invalid_input")
                    failures += 1
                    if key in old_events:
                        events[key] = old_events[key]
                    continue
                events[key] = event
                if old_events.get(key) != event:
                    samples.append(dict(key=key, event=event, event_at=stamp))
    except FileNotFoundError:
        return ([] if previous.get("missing") else [{}]), dict(events=old_events, missing=True), 0
    for key in sorted(old_events.keys() - events.keys()):
        samples.append(dict(key=key, event="gone", event_at=now.timestamp()))
    checkpoint = dict(events=events)
    if not events and not samples and (not previous or previous.get("missing")
                                       or previous.get("awaiting_observation")):
        if failures:
            checkpoint["awaiting_observation"] = True
        else:
            samples.append(dict(sessions=0))
    return samples, checkpoint, failures


def codex_quota(args, previous, now):
    if previous is not None and 0 <= now.timestamp() - previous < CODEX_INTERVAL.total_seconds():
        return [], previous, 0
    values = {}
    failures = 0
    try:
        reply = sources.codex_status(args.codex_home, "--quota")
        quota = sources.parse_quota(reply.stdout)
        for name, default in (("primary", "five_hour"), ("secondary", "seven_day")):
            if name not in quota:
                continue
            entry = quota[name]
            duration = entry.get("windowDurationMins")
            if duration is None:
                window = default
            else:
                window = {300: "five_hour", 10080: "seven_day"}.get(duration)
                if window is None:
                    continue
            if f"{window}_used" in values:
                raise LedgerError("invalid_value")
            values[f"{window}_used"] = entry["usedPercent"]
            if "resetsAt" in entry:
                values[f"{window}_resets_at"] = reset_epoch(entry["resetsAt"])
    except sources.FetchError:
        report("codex_unavailable")
        failures = 1
    except (LedgerError, ValueError, TypeError, OverflowError, OSError, RecursionError):
        report("invalid_quota")
        failures = 1
        values = {}
    return [values], now.timestamp(), failures


def systemd_time(value):
    if value in ("", "n/a"):
        return None
    # systemctl の表示を C ロケール・UTC に固定して照会する。
    if not re.fullmatch(r"[A-Z][a-z]{2} [0-9]{4}-[0-9]{2}-[0-9]{2} "
                        r"[0-9]{2}:[0-9]{2}:[0-9]{2} UTC", value):
        raise LedgerError("invalid_value")
    # ISO 形式に変換し、Python プロセスのロケールに依存しない。
    return reset_epoch(value[4:23].replace(" ", "T") + "Z")


def unit_properties(command, unit):
    try:
        reply = subprocess.run(
            [command, "--user", "show", unit, "-p", ",".join(PROPERTIES)],
            shell=False, timeout=10, env=dict(os.environ, LANG="C", LC_ALL="C", TZ="UTC"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise LedgerError("systemctl_unavailable") from None

    fields = {}
    for line in reply.stdout.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in PROPERTIES or key in fields:
            raise LedgerError("invalid_input")
        fields[key] = value
    if fields.get("Id") != unit:
        raise LedgerError("invalid_input")
    return fields


def bot_sample(fields, unit, bot):
    if unit.endswith(".timer"):
        if not fields.get("UnitFileState"):
            raise LedgerError("systemctl_unavailable")
        values = dict(
            active_state=allow(fields.get("ActiveState"), ACTIVE_STATES),
            unit_file_state=allow(fields.get("UnitFileState"), FILE_STATES).replace("-", "_"),
        )
        return values, dict(bot=bot, **values)

    if not fields.get("Result"):
        raise LedgerError("systemctl_unavailable")
    result = allow(fields["Result"], SERVICE_RESULTS)
    status = fields.get("ExecMainStatus", "")
    if not re.fullmatch(r"[0-9]{1,10}", status):
        raise LedgerError("invalid_value")
    exit_code = number(int(status), 0, 2147483647)
    ended = systemd_time(fields.get("ExecMainExitTimestamp", ""))
    condition_time = systemd_time(fields.get("ConditionTimestamp", ""))
    condition = allow(fields.get("ConditionResult"), ("yes", "no"))
    change = dict(zip(SERVICE_CHANGE, (ended, result, exit_code, condition_time)))
    if condition == "no" and condition_time is not None and (
        ended is None or condition_time >= ended
    ):
        return change, dict(bot=bot, result="skipped", reason_code="condition",
                            ended_at=condition_time)
    succeeded = result == "success" and exit_code == 0
    if ended is None and succeeded:
        return change, None

    values = dict(bot=bot, result="succeeded" if succeeded else "failed")
    if ended is not None:
        values["ended_at"] = ended
    started = systemd_time(fields.get("ExecMainStartTimestamp", ""))
    if started is not None and (ended is None or started <= ended):
        values["started_at"] = started
        if ended is not None:
            values["exit_code"] = exit_code
    values["reason_code"] = (
        "exit_code" if result == "success" and exit_code else result.replace("-", "_")
    )
    return change, values


def bot_run(args, previous, now):
    previous = previous or {}
    samples = []
    current = dict(previous)
    failures = 0
    # 4 照会を並行し、Codex 照会を含めてもユニットの制限時間に余裕を持たせる。
    with ThreadPoolExecutor(max_workers=len(UNITS)) as pool:
        queries = {unit: pool.submit(unit_properties, args.systemctl, unit) for unit in UNITS}
        for unit, bot in UNITS.items():
            before = previous.get(bot, {})
            try:
                fields = queries[unit].result()
                if unit.endswith(".service") and fields.get("ActiveState") == "activating":
                    continue
                change, values = bot_sample(fields, unit, bot)
            except LedgerError as error:
                report(error.args[0])
                failures += 1
                if error.args[0] == "systemctl_unavailable" and not before.get("missing"):
                    samples.append(dict(bot=bot))
                    current[bot] = dict(before, missing=True)
                continue
            if before.get("missing"):
                samples.append(values if values is not None else dict(bot=bot, state="available"))
            elif values is not None and change != before.get("change"):
                samples.append(values)
            current[bot] = dict(change=change)
    return samples, current, failures


COLLECTORS = (claude_quota, claude_session, codex_quota, bot_run)


def is_epoch(value):
    return is_number(value, state_io.MIN_EPOCH, state_io.MAX_EPOCH)


def is_month(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]{4}(0[1-9]|1[0-2])", value)


def checkpoint_fields(value, valid):
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if valid(key, item)}


def checkpoint_bot(value, unit):
    row = checkpoint_fields(value, lambda key, item: (
        key == "missing" and type(item) is bool or key == "change" and isinstance(item, dict)
    ))
    if "change" in row:
        if unit.endswith(".timer"):
            change = checkpoint_fields(row["change"], lambda key, item: isinstance(item, str) and (
                key == "active_state" and item in ACTIVE_STATES
                or key == "unit_file_state" and item in TIMER_FILE_STATES
            ))
        else:
            change = checkpoint_fields(row["change"], valid_service_change)
        if change:
            row["change"] = change
        else:
            del row["change"]
    return row


def valid_service_change(key, value):
    if key in ("ExecMainExitTimestamp", "ConditionTimestamp"):
        return value is None or is_epoch(value)
    if key == "Result":
        return isinstance(value, str) and value in SERVICE_RESULTS
    return key == "ExecMainStatus" and type(value) is int and 0 <= value <= 2147483647


def sanitize_checkpoint(state):
    clean = {}
    for kind, value in state.items():
        if kind == "codex_quota" and is_epoch(value):
            clean[kind] = value
        elif kind == "claude_quota" and isinstance(value, dict):
            clean[kind] = checkpoint_fields(value, lambda key, item: key in QUOTA_FIELDS and (
                is_number(item, 0, 100) if key.endswith("_used") else is_epoch(item)
            ))
        elif kind == "claude_session" and isinstance(value, dict):
            session = checkpoint_fields(value, lambda key, item: (
                key == "events" and isinstance(item, dict)
                or key in ("missing", "awaiting_observation") and type(item) is bool
            ))
            if "events" in session:
                session["events"] = checkpoint_fields(session["events"], lambda key, item: (
                    state_io.KEY.fullmatch(key) and isinstance(item, str) and item in EVENTS.values()
                ))
            clean[kind] = session
        elif kind == "bot_run" and isinstance(value, dict):
            bots = {}
            for unit, bot in UNITS.items():
                row = checkpoint_bot(value.get(bot), unit)
                if row:
                    bots[bot] = row
            clean[kind] = bots
        elif kind == "ledger_months" and isinstance(value, dict):
            clean[kind] = checkpoint_fields(value, lambda key, item: key in SOURCES and is_month(item))
    return clean


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def sample_line(kind, now, values):
    if kind in ("claude_quota", "codex_quota"):
        allowed = QUOTA_FIELDS
    elif kind == "claude_session":
        allowed = {"key", "event", "event_at", "sessions"}
    else:
        allowed = {"bot", "result", "reason_code", "exit_code", "started_at", "ended_at",
                   "active_state", "unit_file_state", "state"}
    words = {
        "event": {*EVENTS.values(), "gone"},
        "bot": UNITS.values(),
        "result": ("succeeded", "failed", "skipped"),
        "reason_code": {"condition", *(result.replace("-", "_") for result in SERVICE_RESULTS)},
        "active_state": ACTIVE_STATES,
        "unit_file_state": TIMER_FILE_STATES,
        "state": ("available",),
    }
    for key, value in values.items():
        if key not in allowed:
            raise LedgerError("invalid_value")
        if key in words:
            allow(value, words[key])
        elif key == "key":
            if not isinstance(value, str) or not state_io.KEY.fullmatch(value):
                raise LedgerError("invalid_value")
        elif key.endswith("_used"):
            number(value, 0, 100)
        elif key == "exit_code":
            number(value, 0, 2147483647)
        elif key == "sessions":
            if type(value) is not int or value != 0:
                raise LedgerError("invalid_value")
        else:
            number(value, state_io.MIN_EPOCH, state_io.MAX_EPOCH)
    quality = "ok" if values and (kind != "bot_run" or len(values) > 1) else "unavailable"
    return encode(dict(schema="ops-sample/1", kind=kind, observed_at=now.isoformat(timespec="seconds"),
                       source=SOURCES[kind], quality=quality, values=values))


def check_mode(info, expected):
    if stat.S_IMODE(info.st_mode) != expected or info.st_uid != os.geteuid():
        raise LedgerError("unsafe_permissions")


@contextmanager
def private_file(directory_fd, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise LedgerError("unsafe_file")
        check_mode(info, 0o600)
        yield fd
    finally:
        os.close(fd)


def load_last(directory_fd):
    try:
        with private_file(directory_fd, "last.json", os.O_RDONLY) as fd:
            with os.fdopen(os.dup(fd), "rb") as stream:
                state = state_io.decode_object(stream.read())
    except FileNotFoundError:
        return {}, False
    if state is None:
        report("invalid_checkpoint")
        return {}, True
    clean = sanitize_checkpoint(state)
    dirty = clean != state
    if dirty:
        report("invalid_checkpoint")
    return clean, dirty


def append_and_checkpoint(directory_fd, args, name, lines, previous, current):
    payload = b"".join(lines)
    if not payload and previous == current:
        return
    # replace_object の一時ファイルもディレクトリ上限に含める。
    checkpoint = json.dumps(current, allow_nan=False).encode() + b"\n"
    info = {}
    for entry in os.listdir(directory_fd):
        item = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
        if stat.S_ISREG(item.st_mode):
            info[entry] = item.st_size
    with ExitStack() as stack:
        fd = None
        repair = False
        if payload:
            try:
                fd = stack.enter_context(private_file(directory_fd, name, os.O_RDWR | os.O_APPEND))
            except FileNotFoundError:
                pass
            if fd is not None:
                end = os.fstat(fd).st_size
                repair = end > 0 and os.pread(fd, 1, end - 1) != b"\n"
                if repair:
                    payload = b"\n" + payload
        if ((payload and info.get(name, 0) + len(payload) > args.file_limit)
                or len(checkpoint) > args.file_limit
                or sum(info.values()) + len(payload) + len(checkpoint) > args.total_limit):
            raise LedgerError("size_limit")
        if payload:
            if fd is None:
                fd = stack.enter_context(private_file(
                    directory_fd, name, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                ))
            with os.fdopen(os.dup(fd), "ab") as stream:
                stream.write(payload)
            if repair:
                report("partial_line_repaired")
    state_io.replace_object(directory_fd, "last.json", current)


def collect(args, directory_fd):
    last, dirty = load_last(directory_fd)
    now = datetime.now(sources.JST)
    month = f"{now:%Y%m}"
    counts = dict(records=0, failures=0)
    for collector in COLLECTORS:
        kind = collector.__name__
        try:
            name = f"{kind}-{month}.jsonl"
            months = last.get("ledger_months", {})
            last_month = months.get(kind)
            before = last.get(kind)
            if last_month is None and kind == "codex_quota" and before is not None:
                last_month = f"{datetime.fromtimestamp(before, sources.JST):%Y%m}"
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                exists = False
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise LedgerError("unsafe_permissions")
                check_mode(info, 0o600)
                exists = True
            missing = not exists and last_month == month
            if missing:
                report("ledger_missing")
                before = None
            samples, previous, failures = collector(args, before, now)
            counts["failures"] += failures
            lines = [sample_line(kind, now, values) for values in samples]
            updated = dict(last, **{kind: previous})
            if lines or (exists and kind not in months):
                updated["ledger_months"] = dict(months, **{kind: month})
            append_and_checkpoint(directory_fd, args, name, lines, None if dirty else last, updated)
            last = updated
            dirty = False
            counts["records"] += len(lines)
        except LedgerError as error:
            report(error.args[0])
            counts["failures"] += 1
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
            report("collector_failed")
            counts["failures"] += 1
    print(f"records={counts['records']} failures={counts['failures']}")
    return int(counts["failures"] != 0)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        report("invalid_arguments")
        raise SystemExit(2)


def positive_int(value):
    result = int(value)
    if result <= 0:
        raise ValueError
    return result


def main(argv=None):
    parser = Parser(add_help=False)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", add_help=False)
    run.add_argument("--state-dir", type=Path, default=Path("~/.local/state/ops-ledger"))
    run.add_argument("--dashboard-state", type=Path, default=state_io.DEFAULT_STATE)
    run.add_argument("--codex-home", type=Path, default=Path("~/develop/work/codex-delegation"))
    run.add_argument("--systemctl", default="/usr/bin/systemctl")
    run.add_argument("--file-limit", type=positive_int, default=FILE_LIMIT)
    run.add_argument("--total-limit", type=positive_int, default=TOTAL_LIMIT)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        args.state_dir = args.state_dir.expanduser()
        args.dashboard_state = args.dashboard_state.expanduser()
        args.codex_home = args.codex_home.expanduser()
        if args.state_dir.is_symlink():
            raise LedgerError("unsafe_directory")
        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with state_io.directory(args.state_dir) as directory_fd:
            check_mode(os.fstat(directory_fd), 0o700)
            with private_file(directory_fd, ".lock", os.O_RDWR | os.O_CREAT) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return collect(args, directory_fd)
    except LedgerError as error:
        report(error.args[0])
    except (OSError, RuntimeError, ValueError):
        report("state_failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
