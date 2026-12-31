"""Claude の状態ファイルを読み取り、公開可能な判定結果を作る。"""

import os
from contextlib import contextmanager

from recorders import claude_process, state_io

SESSION_LIMIT = 200
SESSION_RETENTION = 24 * 3600
MISSING_NOTE = "記録の仕組みが未導入（hooks・statusLine の設定前）"
USAGE_MISSING = "未取得（どのセッションも get_usage をまだ呼んでいない、または記録の設定前）"
EVENT_STATES = {
    "SessionStart": "応答完了（待機中）",
    "UserPromptSubmit": "作業中",
    "PermissionRequest": "承認待ち",
    "Stop": "応答完了（待機中）",
    "StopFailure": "エラー",
    "SessionEnd": "セッション終了",
}
NOTIFICATION_STATES = {
    "permission_prompt": "承認待ち",
    "elicitation_dialog": "入力待ち",
    "idle_prompt": "応答完了（待機中）",
}
HIDDEN_STATES = ("セッション終了", "再起動前の記録")
FAULT_STATES = ("エラー", "異常終了の疑い")
ACTION_STATES = ("承認待ち", "入力待ち", *FAULT_STATES)


class NotRecorded(Exception):
    """状態ディレクトリや記録が見つからない。"""


@contextmanager
def open_state(path):
    try:
        with state_io.directory(path) as fd:
            yield fd
    except FileNotFoundError:
        raise NotRecorded from None


def classify(row, current_boot, process_stat):
    event = row.get("event")
    known_event = isinstance(event, str) and event in EVENT_STATES
    category = EVENT_STATES[event] if known_event else "不明"
    if event == "Notification" and isinstance(kind := row.get("notification_type"), str):
        known_event = True
        category = NOTIFICATION_STATES.get(kind, "不明")

    recorded_boot = row.get("boot_id")
    pid, ticks = row.get("pid"), row.get("pid_start_ticks")
    if not current_boot or not isinstance(recorded_boot, str) or not recorded_boot:
        return "不明", "unknown"
    if recorded_boot != current_boot:
        return "再起動前の記録", "unknown"
    if "pid" not in row or "pid_start_ticks" not in row or not isinstance(row.get("cwd_name"), str):
        return "不明", "unknown"
    if pid is None and ticks is None:
        return category, "unknown"
    if type(pid) is not int or pid <= 0 or type(ticks) is not int or ticks < 0:
        return "不明", "unknown"
    try:
        state, _, start = process_stat(pid)
        alive = start == ticks and state not in (b"Z", b"X", b"x")
    except (FileNotFoundError, ProcessLookupError):
        alive = False
    except (OSError, ValueError):
        return category, "unknown"
    if not alive and known_event and event != "SessionEnd":
        category = "異常終了の疑い"
    return category, "alive" if alive else "dead"


def read_sessions(path, *, boot_id=None, process_stat=None):
    boot_id = boot_id or claude_process.boot_id
    process_stat = process_stat or claude_process.process_stat
    rows = []
    corrupt = missing = 0
    with open_state(path) as state:
        sessions_dir = state_io.directory("sessions", parent=state)
        with sessions_dir as sessions, os.scandir(sessions) as entries:
            try:
                current_boot = boot_id()
            except (OSError, ValueError):
                current_boot = None
            candidates = []
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                except FileNotFoundError:
                    missing += 1
                    continue
                except OSError:
                    corrupt += 1
                    continue
                candidates.append((mtime, entry.name))
            candidates.sort(reverse=True)
            skipped = max(0, len(candidates) - SESSION_LIMIT)
            for _, name in candidates[:SESSION_LIMIT]:
                key = name[:-5]
                try:
                    if not state_io.KEY.fullmatch(key):
                        raise ValueError
                    row = state_io.read_object(sessions, name)
                    stamp = state_io.ns_epoch(row.get("ts_ns")) if row else None
                    if stamp is None or row.get("key") != key:
                        raise ValueError
                except FileNotFoundError:
                    missing += 1
                    continue
                except (OSError, ValueError):
                    corrupt += 1
                    continue
                category, liveness = classify(row, current_boot, process_stat)
                hint = row.get("task_hint")
                rows.append(dict(key=key[:8], cwd_name=state_io.cwd_label(row.get("cwd_name")),
                                 task_hint=hint if isinstance(hint, str) and
                                 state_io.TASK_HINT.fullmatch(hint) else None,
                                 category=category, liveness=liveness, stamp=stamp))
    if not rows and missing:
        raise NotRecorded
    rows.sort(key=lambda row: row["stamp"], reverse=True)
    return dict(rows=rows, corrupt=corrupt, skipped=skipped + missing)


def read_usage(path):
    with open_state(path) as state:
        row = state_io.read_object(state, "claude-usage.json")
    captured = state_io.ns_epoch(row.get("captured_at_ns")) if row else None
    if captured is None:
        raise ValueError
    result = dict(captured=captured)
    if row.get("source") == "get_usage":
        result["source"] = "get_usage"
    for name in state_io.WINDOWS:
        window = state_io.usage_window(row.get(name)) or {}
        result[name] = dict(used=window.get("used_percentage"),
                            reset=state_io.epoch(window.get("resets_at")))
    if all(all(value is None for value in result[name].values()) for name in state_io.WINDOWS):
        raise ValueError
    return result
