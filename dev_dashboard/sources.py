"""各情報源から表示に必要なデータを取得する。"""

import importlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from heapq import nlargest
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from recorders import state_io
from recorders.state_io import configured_state

from .claude import read_sessions, read_usage

JST = timezone(timedelta(hours=9))
BOARD_COLUMNS = ("ID", "件名", "状態", "次の一手", "記録")
CANDIDATE_COLUMNS = ("#", "候補", "扱い")
TASK_ID = re.compile(
    r"(?:[A-Z][A-Za-z0-9-]*(?:/[A-Z][A-Za-z0-9-]*)*|"
    r"[一-龯ぁ-ゖァ-ヺ]+(?:（[A-Z]\d+〜[A-Z]\d+）)?)"
)
BOARD_LIMIT = 1024 * 1024
UPDATE_TAIL_LIMIT = 16 * 1024
BOARD_DATE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?"
)
RUN_FIELDS = ("task", "frame", "start", "end")
RUN_COUNT_FIELDS = ("undeclared_changes", "secret_pattern_hits", "verification_failed")
RUN_REQUEST_FIELDS = ("github_request", "commit_request")
RUN_META_FIELDS = frozenset((*RUN_FIELDS, *RUN_COUNT_FIELDS, *RUN_REQUEST_FIELDS,
                             "exit", "result", "pid", "birth"))
CLAUDE_NOTE = "アプリの外からは取得不能（段階2で検討）"


class FetchError(Exception):
    """利用者に表示できる固定の理由コード。"""


@dataclass(frozen=True)
class Source:
    code: str
    name: str
    interval: int | None
    minimum: int | None
    fetch: Callable[[], object]


def timestamp(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value).timestamp()
    raise ValueError


def iso(epoch, tz=None):
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz).astimezone(tz).isoformat(timespec="seconds")


def display_time(epoch):
    return None if epoch is None else datetime.fromtimestamp(epoch, JST).strftime("%m-%d %H:%M")


def cells(line):
    if not line.startswith("|") or not line.endswith("|"):
        return ()
    return tuple(part.strip() for part in line[1:-1].split("|"))


def table(lines, columns):
    rows = [cells(line) for line in lines]
    if (len(rows) < 2 or rows[0] != columns or len(rows[1]) != len(columns)
            or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])):
        return [], True
    valid = [row for row in rows[2:] if len(row) == len(columns) and row[0]]
    return valid, len(valid) != len(rows) - 2


def parse_board(content, mtime):
    sections = {}
    current = None
    last_updated = None
    for line in content.splitlines():
        line = line.strip().replace("**", "")
        if line.startswith("## "):
            heading = re.match(r"## (\d+)[.．](?:\s|$)", line)
            current = int(heading[1]) if heading else None
            if current is not None:
                sections.setdefault(current, [])
        elif current in sections and line:
            sections[current].append(line)
        elif not sections and line.startswith("- 最終更新"):
            value = re.sub(r"^- 最終更新\s*[:：]\s*", "", line)
            if match := BOARD_DATE.match(value):
                try:
                    date = datetime.fromisoformat(match[0])
                    last_updated = (date.isoformat(sep=" ", timespec="seconds")
                                    if len(match[0]) > 10 else date.date().isoformat())
                except ValueError:
                    pass

    rows, broken_rows = table(sections.get(1, []), BOARD_COLUMNS)
    tasks = []
    for ident, title, status, next_step, _record in rows:
        if TASK_ID.fullmatch(ident):
            tasks.append(dict(id=ident, title=title, status=status, next_step=next_step))
        else:
            broken_rows = True

    waiting = []
    broken_waiting = 2 not in sections
    for line in sections.get(2, []):
        match = re.fullmatch(r"-\s+([^：]+)：\s*(.+)", line)
        if match and TASK_ID.fullmatch(match[1].strip()):
            waiting.append(dict(id=match[1].strip(), text=match[2]))
        else:
            broken_waiting = True

    # §5 には表の前に説明文がある。
    candidates_section = sections.get(5, [])
    first_row = next((i for i, line in enumerate(candidates_section)
                      if line.startswith("|")), len(candidates_section))
    candidate_rows, broken_candidates = table(candidates_section[first_row:], CANDIDATE_COLUMNS)
    priorities = [
        dict(number=number, title=title, treatment=treatment)
        for number, title, treatment in candidate_rows
        if re.match(r"^優先(?:$|[。 、：:（(])", treatment)
    ]
    errors = {
        section: "PARSE_FAILED"
        for section, broken in (("1", broken_rows), ("2", broken_waiting),
                                ("5", broken_candidates), ("header", last_updated is None))
        if broken
    }
    return dict(tasks=tasks, waiting=waiting, priorities=priorities, errors=errors,
                last_updated=last_updated, mtime=int(mtime))


class Board:
    def __init__(self, path):
        self.path = path
        self.signature = None
        self.data = None

    def fetch(self):
        stat = self.path.stat()
        signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if signature != self.signature:
            if stat.st_size > BOARD_LIMIT:
                raise FetchError("INPUT_TOO_LARGE")
            with self.path.open("rb") as stream:
                content = stream.read(BOARD_LIMIT + 1)
            if len(content) > BOARD_LIMIT:
                raise FetchError("INPUT_TOO_LARGE")
            self.data = parse_board(content.decode("utf-8"), stat.st_mtime)
            self.signature = signature
        return self.data


def tail_lines(path, count):
    with path.open("rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        offset = max(0, end - UPDATE_TAIL_LIMIT)
        stream.seek(offset)
        tail = stream.read(UPDATE_TAIL_LIMIT)
    if offset:
        # 先頭の断片は、行境界を確認できる場合だけ候補にする。
        if tail.count(b"\n") < count + int(tail.endswith(b"\n")):
            raise FetchError("INPUT_TOO_LARGE")
        tail = tail.partition(b"\n")[2]
    return tail.decode("utf-8", errors="replace").splitlines()[-count:]


def fetch_updates(directory, board_path, board_mtime=None):
    if board_mtime is None:
        board_mtime = int(board_path.stat().st_mtime)
    updates = {}
    for path in sorted(directory.iterdir()):
        if (path.suffix != ".md" or not TASK_ID.fullmatch(path.stem)
                or path.is_symlink() or not path.is_file()):
            continue
        mtime = int(path.stat().st_mtime)
        newer = mtime > board_mtime
        status = None
        if newer:
            status = next((line.strip() for line in reversed(tail_lines(path, 20))
                           if re.search(r"状態[：:]", line)), None)
        updates[path.stem] = dict(mtime=mtime, newer=newer, status=status)
    return updates


class Runs:
    def __init__(self, codex_home):
        self.home = codex_home
        self.status = None

    def load_status(self):
        library = self.home / "lib"
        previous = sys.dont_write_bytecode
        sys.path.insert(0, str(library))
        modules = ("status", "records")
        cached = {name: sys.modules.pop(name) for name in modules if name in sys.modules}
        try:
            # status とその依存を import する際も外部ディレクトリに書き込まない。
            sys.dont_write_bytecode = True
            if not (library / "status.py").is_file():
                raise ImportError
            module = importlib.import_module("status")
            if Path(module.__file__).resolve() != (library / "status.py").resolve():
                raise ImportError
            if not callable(getattr(module, "state", None)):
                raise ImportError
            return module
        except Exception:
            raise FetchError("IMPORT_FAILED") from None
        finally:
            sys.dont_write_bytecode = previous
            sys.path.pop(0)
            for name in modules:
                sys.modules.pop(name, None)
            sys.modules.update(cached)

    def fetch(self):
        if self.status is None:
            self.status = self.load_status()
        today = datetime.now().strftime("%Y%m%d")
        records = []
        parse_failures = 0
        for run in (self.home / "runs").iterdir():
            meta_path = run / "meta.txt"
            try:
                if (run.is_symlink() or not run.is_dir()
                        or meta_path.is_symlink() or not meta_path.is_file()):
                    continue
                meta = {}
                with meta_path.open(encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        key, separator, value = line.partition("=")
                        if separator and key in RUN_META_FIELDS:
                            meta[key] = value.rstrip("\r\n")
                if not meta.get("task"):
                    raise ValueError
                exit_code = int(meta["exit"]) if "exit" in meta else None
                counts = {}
                for field in RUN_COUNT_FIELDS:
                    value = meta.get(field, "")
                    counts[field] = int(value) if re.fullmatch(r"[0-9]{1,20}", value) else 0
                policy_violation = meta.get("result") == "policy_violation"
                is_today = today in run.name
                if not is_today and exit_code is not None and not (policy_violation or counts["secret_pattern_hits"]):
                    continue
                record = self.record(run, meta, exit_code, today if is_today else None)
                record.update(counts, policy_violation=policy_violation, meta_mtime=meta_path.stat().st_mtime,
                              request_rejected=any(meta.get(field) == "rejected" for field in RUN_REQUEST_FIELDS))
                records.append((run.stat().st_mtime, run.name, record))
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                parse_failures += 1
        records.sort(reverse=True)
        return dict(records=[record for _, _, record in records], parse_failures=parse_failures)

    def record(self, run, meta, exit_code, selection_date):
        state = self.status.state(meta)
        try:
            event_stat = (run / "events.jsonl").lstat()
            log_mtime = event_stat.st_mtime if stat.S_ISREG(event_stat.st_mode) else None
        except FileNotFoundError:
            log_mtime = None
        record = {field: meta.get(field) for field in RUN_FIELDS}
        for field in ("start", "end"):
            if record[field]:
                timestamp(record[field])
            else:
                record[field] = None
        record["exit"] = exit_code
        if state not in ("running", "interrupted", "completed", "error", "timeout",
                         "unknown", "policy_violation"):
            state = "error"
        return dict(record, state=state, log_mtime=log_mtime, selection_date=selection_date)


def codex_status(home, option):
    env = dict(PATH=os.environ.get("PATH", os.defpath),
               HOME=os.environ.get("HOME", str(Path.home())),
               LANG=os.environ.get("LANG", "C.UTF-8"), CODEX_RUN_HOME=str(home))
    try:
        return subprocess.run(
            [str(home / "bin" / "codex-status"), option],
            shell=False, timeout=45 if option == "--usage" else 20, env=env, capture_output=True,
            text=True, encoding="utf-8", check=True,
        )
    except subprocess.TimeoutExpired:
        raise FetchError("COMMAND_TIMEOUT") from None
    except (OSError, subprocess.CalledProcessError):
        raise FetchError("COMMAND_FAILED") from None


def parse_quota(output):
    raw = json.loads(output)
    if not isinstance(raw, dict) or "fetchedAt" not in raw:
        raise ValueError
    quota = {"fetchedAt": iso(timestamp(raw["fetchedAt"]), timezone.utc)}
    for name in ("primary", "secondary"):
        window = raw.get(name)
        if window is None:
            continue
        if not isinstance(window, dict):
            raise ValueError
        used = window.get("usedPercent")
        if type(used) not in (int, float) or not 0 <= used <= 100 or not math.isfinite(used):
            raise ValueError
        quota[name] = {"usedPercent": used}
        for key in ("windowDurationMins", "resetsAt"):
            value = window.get(key)
            if value is not None:
                if type(value) is not int or value < 0:
                    raise ValueError
                quota[name][key] = iso(value, JST) if key == "resetsAt" else value
    for key in ("rateLimitReachedTypePresent", "spendControlReached", "ordinaryUsageAllowed"):
        if type(raw.get(key)) is bool:
            quota[key] = raw[key]
    if isinstance(raw.get("planType"), str):
        quota["planType"] = raw["planType"]
    return quota


def parse_usage(output, warnings):
    frames = []
    for line in output.splitlines():
        if not line.startswith("frame="):
            continue
        fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
        if not fields["frame"] or "runs" not in fields:
            raise ValueError
        frame = {"frame": fields["frame"]}
        for key in ("runs", "remaining_runs", "remaining_seconds", "consecutive_failures", "expired"):
            if key in fields:
                value = int(fields[key])
                if value < 0 or (key == "expired" and value > 1):
                    raise ValueError
                frame[key] = value
        if "expires" in fields:
            frame["expires"] = fields["expires"]
        frames.append(frame)
    return dict(frames=frames, total_runs=sum(frame["runs"] for frame in frames),
                unknown_token_warnings=sum("token usage unknown" in line
                                           for line in (output + "\n" + warnings).splitlines()),
                date=datetime.now().date().isoformat())


BOT_ID = re.compile(r"[a-z0-9-]{1,40}")
PM_ID = re.compile(r"[A-Z0-9][A-Z0-9-]{0,31}")
BOT_STATES = frozenset("running idle paused degraded failed disabled".split())
JOB_RESULTS = frozenset("running succeeded failed timeout skipped unknown".split())
BOT_REASONS = frozenset(("STOP_FILE", "condition", "timeout", "exit_code"))
BOT_LIMIT = 8 * 1024
# D0 の許可リスト内の対応。ma1 の timer と service は名前が異なる。
BOT_SERVICES = {"crv-watch.timer": "crv-watch.service", "ma1-due-pc.timer": "ma1-run-due.service"}
BOT_PROPERTIES = ("Id", "LoadState", "ActiveState", "ConditionResult", "ConditionTimestamp",
                  "Result", "ExecMainExitTimestamp", "UnitFileState", "NextElapseUSecRealtime",
                  "NextElapseUSecMonotonic")


def markdown_value(value):
    return value.strip().strip("`").strip()


BOT_HEADING = re.compile(r"#{1,6}\s")
BOT_BLOCK = re.compile(r"(?:[-*+]|[0-9]+[.)])\s|>")
BOT_FENCE = re.compile(r"`{3,}")
BOT_SEPARATOR = re.compile(r":?-{3,}:?")


def bot_cells(line):
    line = line.strip().removeprefix("|")
    cells = []
    start = 0
    for match in re.finditer(r"\\.|(\|)", line):
        if match[1]:
            cells.append(line[start:match.start()].strip())
            start = match.end()
    if start < len(line) or not cells:
        cells.append(line[start:].strip())
    return cells


def parse_bots(content):
    rows = []
    seen = set()
    in_section = False
    fence_width = 0
    columns = None
    found_table = False
    header = None
    for raw_line in content.splitlines():
        line = raw_line.lstrip()
        fence = BOT_FENCE.match(line)
        if fence_width:
            if fence and fence.end() >= fence_width and not line[fence.end():].strip():
                fence_width = 0
            continue
        if fence:
            fence_width = fence.end()
            columns = header = None
            continue
        if not in_section:
            in_section = bool(re.fullmatch(r"#{1,6}\s+定期 Bot\s*#*\s*", raw_line))
            continue
        if BOT_HEADING.match(line):
            break
        if not line or BOT_BLOCK.match(line):
            columns = header = None
            continue
        values = bot_cells(line)
        if columns is None:
            if header and len(values) == len(header) and all(BOT_SEPARATOR.fullmatch(col) for col in values):
                columns = header
                found_table = True
            else:
                header = values if "|" in line and "id" in values else None
            continue

        row = dict(zip(columns, map(markdown_value, values)))
        ident = re.sub(r"\s*（[^（）]+）$", "", row.get("id", ""))
        if not BOT_ID.fullmatch(ident) or ident in seen:
            label = "ID 重複" if ident in seen else "ID 不正"
            rows.append(dict(id=label, name=None, stage=None, location=None, owner=None,
                             notification=None, kind=None, target=None, has_status=False))
            continue
        seen.add(ident)
        name, *role = re.split(r"[、・：（(]", row.get("名前・役割", ""), maxsplit=1)
        name = name.rstrip()
        owner = re.match(r"[A-Z0-9][A-Z0-9-]{0,31}(?=$|[ （(：:、])", row.get("持ち主", ""))
        notification = re.fullmatch(
            r"slack:[a-zA-Z0-9_-]{1,40}|なし|(VM1 経由)(?:の slack)?", row.get("通知先", ""),
        )
        stage = re.match(r"^(検討開始|試験運用|本番運用|停止中|廃止)(?=$|[ （(])", row.get("段階", ""))
        location = row.get("場所")
        interval = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", row.get("期待間隔", ""))
        launch = re.match(r"(systemd-user|agent-hub):([a-zA-Z0-9_.@-]+)(?=$|[ `（(])",
                          row.get("起動", ""))
        if launch:
            kind, target = launch.groups()
        else:
            value = row.get("起動", "")
            kind = "vps" if value.startswith("vps:") else (
                "manual" if re.match(r"manual(?=$|[ `（(])", value) else None)
            target = None
        rows.append(dict(
            id=ident, name=name if role and re.fullmatch(r"[\w ー＋+&＆-]{1,40}", name) else None,
            stage=stage[0] if stage else None,
            location=location if location in ("pc", "vps", "external") else None,
            owner=owner[0] if owner else None,
            notification=(notification[1] or notification[0]) if notification else None,
            interval=int(interval[1]) * {"m": 60, "h": 3600, "d": 86400}[interval[2]] if interval else None,
            kind=kind, target=target,
            has_status=row.get("状態ファイル") == f"~/.local/state/bots/{ident}/status.json",
        ))
    if not found_table:
        raise ValueError
    return rows


def read_bot_file(path, limit=BOT_LIMIT):
    # 末端だけでなく途中のディレクトリも symlink を辿らない。
    path = path.absolute()
    with ExitStack() as stack:
        directory = stack.enter_context(state_io.directory(path.anchor))
        for part in path.parts[1:-1]:
            directory = stack.enter_context(state_io.directory(part, parent=directory))
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise FetchError("INPUT_TOO_LARGE")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise FetchError("INPUT_TOO_LARGE")
            return data


def bot_epoch(value):
    return state_io.epoch(value) if isinstance(value, str) else None


def bot_integer(value):
    return value if type(value) is int and 0 <= value <= 2147483647 else None


def status_file(path, ident):
    data = state_io.decode_object(read_bot_file(path))
    if data is None or data.get("schema") != "bot-status/1" or data.get("bot") != ident:
        raise ValueError
    state = data.get("state")
    observed = bot_epoch(data.get("observed_at"))
    next_run = bot_epoch(data.get("next_run_at"))
    job = data.get("last_job")
    if (not isinstance(state, str) or state not in BOT_STATES or observed is None
            or (data.get("next_run_at") is not None and next_run is None)
            or (job is not None and not isinstance(job, dict))):
        raise ValueError
    has_job = job is not None
    job = job or {}
    result = job.get("result")
    started = bot_epoch(job.get("started_at"))
    ended = bot_epoch(job.get("ended_at"))
    if ((has_job and (not isinstance(result, str) or result not in JOB_RESULTS))
            or (job.get("started_at") is not None and started is None)
            or (job.get("ended_at") is not None and ended is None)
            or (started is not None and ended is not None and started > ended)
            or (job.get("exit_code") is not None and bot_integer(job["exit_code"]) is None)):
        raise ValueError
    reason = data.get("reason_code")
    if reason is not None:
        if not isinstance(reason, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", reason):
            raise ValueError
        reason = reason if reason in BOT_REASONS else "unknown_reason"
    last_job = dict(result=result, exit_code=job.get("exit_code"), started_at=started,
                    ended_at=ended) if has_job else None
    return dict(state=state, observed_at=observed, last_run=ended if ended is not None else started,
                next_run=next_run, reason=reason, last_job=last_job)


def bot_unit(unit):
    from recorders.ops_ledger import UNITS

    if unit not in UNITS:
        raise ValueError
    reply = subprocess.run(
        ["systemctl", "--user", "show", unit, "-p", ",".join(BOT_PROPERTIES)],
        shell=False, timeout=10, env=dict(os.environ, LANG="C", LC_ALL="C", TZ="UTC"),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
    )
    fields = {}
    for line in reply.stdout.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in BOT_PROPERTIES or key in fields:
            raise ValueError
        fields[key] = value
    # systemctl は未導入 unit で非ゼロを返す場合もある。
    if fields.get("Id") == unit and fields.get("LoadState") == "not-found":
        return None
    if (reply.returncode or fields.get("Id") != unit
            or fields.get("LoadState") not in ("loaded", "masked")):
        raise ValueError
    return fields


def has_monotonic_schedule(value):
    # systemctl のマイクロ秒値と期間表記を扱う。0 と無限大は予定なし。
    if re.fullmatch(r"[0-9]{1,20}", value):
        return 0 < int(value) < 2**64 - 1
    return bool(re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?(?:y|month|w|d|h|min|s|ms|us)(?: |$))+",
                             value) and re.search(r"[1-9]", value))


def system_bot(timer, service, query):
    from recorders.ops_ledger import ACTIVE_STATES, FILE_STATES, SERVICE_RESULTS, systemd_time

    timer_data = query(timer)
    if timer_data is None:
        return dict(state="not_installed")
    service_data = query(service)
    if service_data is None:
        return dict(state="not_installed")
    ended = systemd_time(service_data.get("ExecMainExitTimestamp", ""))
    condition = systemd_time(service_data.get("ConditionTimestamp", ""))
    last_run = max((stamp for stamp in (ended, condition) if stamp is not None), default=None)
    active = service_data.get("ActiveState")
    result = service_data.get("Result")
    checked = service_data.get("ConditionResult")
    enabled = timer_data.get("UnitFileState")
    if (active not in ACTIVE_STATES or result not in SERVICE_RESULTS
            or checked not in ("yes", "no") or enabled not in FILE_STATES):
        raise ValueError
    reason = None
    if active in ("activating", "active"):
        state = "running"
    elif checked == "no" and condition is not None and condition == last_run:
        state, reason = "paused", "condition"
    elif result != "success":
        state, reason = "failed", result
    else:
        state = "disabled" if enabled == "disabled" else "idle"
    next_run = systemd_time(timer_data.get("NextElapseUSecRealtime", ""))
    return dict(state=state, reason=reason, last_run=last_run, next_run=next_run,
                next_run_monotonic=next_run is None and
                has_monotonic_schedule(timer_data.get("NextElapseUSecMonotonic", "")))


def bot_history(directory, now, keys):
    from recorders.ops_ledger import FILE_LIMIT

    if not keys:
        return {}, "対象なし"
    month = datetime.fromtimestamp(now, JST).replace(day=1)
    previous = month - timedelta(days=1)
    runs = {key: [] for key in keys}
    found = damaged = False
    for date in (previous, month):
        try:
            raw = read_bot_file(directory / f"bot_run-{date:%Y%m}.jsonl", FILE_LIMIT)
        except FileNotFoundError:
            continue
        except (OSError, FetchError):
            damaged = True
            continue
        found = True
        for line in raw.splitlines():
            sample = state_io.decode_object(line)
            if not sample or sample.get("schema") != "ops-sample/1" or sample.get("kind") != "bot_run":
                damaged = True
                continue
            values = sample.get("values")
            if not isinstance(values, dict):
                damaged = True
                continue
            key = values.get("bot")
            result = values.get("result")
            if not isinstance(key, str) or key not in runs or result is None:
                continue
            stamp = state_io.epoch(values.get("ended_at"))
            if stamp is None:
                stamp = bot_epoch(sample.get("observed_at"))
            exit_code = bot_integer(values.get("exit_code"))
            if (result not in ("succeeded", "failed", "skipped") or stamp is None
                    or sample.get("quality") != "ok"
                    or (values.get("exit_code") is not None and exit_code is None)):
                damaged = True
                continue
            runs[key].append(dict(result=result, at=stamp, exit_code=exit_code))
    history = {key: nlargest(10, entries, key=lambda row: row["at"])
               for key, entries in runs.items() if entries}
    return history, ("一部または全部が取得不能" if damaged else "取得済み" if found else "蓄積なし")


def fetch_bots(management, home, clock=time.time):
    from recorders.ops_ledger import LedgerError, UNITS

    rows = parse_bots(read_bot_file(management / "bots.md", BOARD_LIMIT).decode("utf-8"))
    now = clock()
    state_dir = home / ".local/state"
    keys = set()
    pending = []

    for row in rows:
        kind, target = row.pop("kind"), row.pop("target")
        has_status = row.pop("has_status")
        row.update(origin="台帳のみ", observed_at=now, state="ledger_only")
        if row["location"] != "pc" or kind in ("manual", "vps"):
            continue
        service = BOT_SERVICES.get(target) if kind == "systemd-user" and target in UNITS else None
        history_key = UNITS.get(service)
        row["history_key"] = history_key
        if history_key:
            keys.add(history_key)
        if has_status:
            try:
                row.update(status_file(state_dir / "bots" / row["id"] / "status.json", row["id"]),
                           origin="status.json")
                continue
            except FileNotFoundError:
                pass
            except (OSError, ValueError, FetchError):
                row.update(origin="status.json", state="unavailable", reason="invalid_status",
                           observed_at=None)
                continue
        if history_key:
            pending.append((row, target, service))
        elif kind == "systemd-user":
            row["state"] = "out_of_scope"
        elif kind == "agent-hub":
            if PM_ID.fullmatch(target):
                row.update(pm_id=target, state="unknown")
        else:
            row["state"] = "unknown"
    if pending:
        units = dict.fromkeys(unit for _, timer, service in pending for unit in (timer, service))
        with ThreadPoolExecutor(max_workers=len(units)) as pool:
            queries = {unit: pool.submit(bot_unit, unit) for unit in units}

            def query(unit):
                return queries[unit].result()

            for row, timer, service in pending:
                row["origin"] = "systemd"
                try:
                    row.update(system_bot(timer, service, query), observed_at=clock())
                except (OSError, ValueError, LedgerError, subprocess.SubprocessError):
                    row.update(state="unavailable", reason="systemd_unavailable", observed_at=None)
    history, history_status = bot_history(state_dir / "ops-ledger", now, keys)
    for row in rows:
        row["history"] = history.get(row.pop("history_key", None), [])
    return dict(rows=rows, history_status=history_status)


def optional_pm_file(path, parse, limit=BOT_LIMIT):
    try:
        return parse(read_bot_file(path, limit)) or {}
    except (OSError, ValueError, FetchError):
        return {}


def pm_limits(raw):
    limits = {}
    for line in raw.decode("utf-8").splitlines():
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if sep and key in ("max_daily_turns", "max_daily_requests"):
            limits[key] = int(value) if re.fullmatch(r"[0-9]{1,9}", value) else None
    return limits


def pm_flags(folder):
    # STOP と reviewed は存在だけを確認し、内容を開かない。
    with state_io.directory(folder) as task:
        try:
            os.stat("STOP", dir_fd=task, follow_symlinks=False)
            stopped = True
        except FileNotFoundError:
            stopped = False
        except OSError:
            stopped = None
        try:
            with state_io.directory("escalations", parent=task) as escalations:
                with os.scandir(escalations) as entries:
                    pending_files = set()
                    reviewed = set()
                    for entry in entries:
                        if entry.name.endswith(".reviewed"):
                            reviewed.add(entry.name[:-9])
                        elif entry.name.endswith(".md") and entry.is_file(follow_symlinks=False):
                            pending_files.add(entry.name[:-3])
                pending = len(pending_files - reviewed)
        except OSError:
            pending = None
    return stopped, pending


def fetch_pm(management, clock=time.time):
    now = clock()
    today = datetime.fromtimestamp(now).date().isoformat()
    root = management / "pm"
    config = management.parent / "agent-hub/config/tasks"
    rows = []
    with state_io.directory(root) as pm:
        with os.scandir(pm) as entries:
            ids = sorted(entry.name for entry in entries
                         if PM_ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False))
    for ident in ids:
        folder = root / ident
        try:
            stopped, pending = pm_flags(folder)
        except OSError:
            stopped = pending = None
        counters = optional_pm_file(folder / "hub/counters.json", state_io.decode_object, 4 * 1024**2)
        owner = optional_pm_file(folder / "OWNER", state_io.decode_object)
        limits = optional_pm_file(config / f"{ident}.conf", pm_limits)
        rows.append(dict(
            id=ident, stopped=stopped, pending=pending, observed_at=now,
            turns=bot_integer(counters.get("turns")) if counters.get("date") == today else None,
            requests=bot_integer(counters.get("requests")) if counters.get("date") == today else None,
            max_turns=limits.get("max_daily_turns"), max_requests=limits.get("max_daily_requests"),
            expires_at=bot_epoch(owner.get("expires_at")),
        ))
    return dict(rows=rows)


def make_sources(board, updates, codex_home, state=None, gh=None, map_issue=None):
    from .issues import GH, MAP_ISSUE, fetch_issues
    state = (configured_state() if state is None else state.expanduser()).absolute()
    codex_home = codex_home.expanduser().resolve()
    board_source = Board(board)

    def updates_since_board():
        mtime = board_source.data["mtime"] if board_source.data is not None else None
        return fetch_updates(updates, board, mtime)

    def usage():
        result = codex_status(codex_home, "--usage")
        return parse_usage(result.stdout, result.stderr)

    return [
        Source("B", "進捗ボード", 30, 5, board_source.fetch),
        Source("U", "タスク更新記録", 60, 5, updates_since_board),
        Source("X", "Codex 実行記録", 30, 5, Runs(codex_home).fetch),
        Source("Q1", "Codex 公式利用枠", 600, 120,
               lambda: parse_quota(codex_status(codex_home, "--quota").stdout)),
        Source("Q2", "Codex 委譲枠", 300, 60, usage),
        Source("BT", "Bot 台帳・実行状態・D0", 60, 5,
               lambda: fetch_bots(board.parent, Path.home())),
        Source("PM", "Bot・agent-hub PM 台帳", 60, 5, lambda: fetch_pm(board.parent)),
        Source("G", "GitHub Issue", 300, 60,
               lambda: fetch_issues(gh or GH, MAP_ISSUE if map_issue is None else map_issue)),
        Source("S", "Claude セッション", 15, 5, lambda: read_sessions(state)),
        Source("C", "Claude 利用枠", 30, 5, lambda: read_usage(state)),
    ]
