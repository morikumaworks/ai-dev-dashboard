#!/usr/bin/env python3
"""Claude Code hook の最後のイベントをセッションごとに記録する。"""

import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import os
import re
import stat
import struct
import time
from pathlib import Path

if __package__:
    from . import claude_process, state_io
else:
    import claude_process
    import state_io

EVENTS = ("SessionStart", "UserPromptSubmit", "PermissionRequest", "Notification",
          "Stop", "StopFailure", "SessionEnd")
NOTIFICATIONS = ("permission_prompt", "idle_prompt", "elicitation_dialog", "auth_success")
SESSION_FILE = re.compile(r"[0-9a-f]{16}\.json")
DIRENT = struct.Struct("=QqHB")  # Linux dirent64 の名前より前のフィールド
RETENTION_NS = 7 * 86400 * 10**9


def capture(data, now_ns):
    event = data.get("hook_event_name")
    key = state_io.session_key(data.get("session_id"))
    if event not in EVENTS or key is None:
        return None
    cwd = data.get("cwd")
    hint = None
    if isinstance(cwd, str) and ".." not in Path(cwd).parts:
        jobs = Path.home() / "develop/jobs"
        if Path(cwd).is_relative_to(jobs):
            parts = Path(cwd).relative_to(jobs).parts
            if parts and state_io.TASK_HINT.fullmatch(parts[0]):
                hint = parts[0]
    pid, ticks = claude_process.find_claude()
    row = dict(key=key, event=event, ts_ns=now_ns, cwd_name=state_io.cwd_label(cwd),
               task_hint=hint, pid=pid, pid_start_ticks=ticks, boot_id=claude_process.boot_id())
    if event == "Notification":
        kind = data.get("notification_type")
        row["notification_type"] = kind if kind in NOTIFICATIONS else "other"
    if event == "SessionEnd":
        reason = data.get("reason")
        valid_reason = isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,32}", reason)
        row["end_reason"] = reason if valid_reason else "other"
    return row


def cleanup(sessions, now_ns):
    deadline = time.monotonic() + 0.05
    # Linux のディレクトリ位置を保存して、先頭からの再走査を避ける。
    import ctypes

    # 走査位置は片付け専用ロックに保存する。記録の書き手はこのロックを使わない。
    with state_io.record_lock(sessions, ".cleanup.lock", timeout=0) as cursor:
        try:
            position = max(0, int(os.read(cursor, 32) or b"0"))
        except ValueError:
            position = 0
        getdents = ctypes.CDLL(None).getdents64
        getdents.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)
        buffer = ctypes.create_string_buffer(4096)
        with state_io.directory(".", parent=sessions) as scan:
            try:
                os.lseek(scan, position, os.SEEK_SET)
            except OSError:
                position = os.lseek(scan, 0, os.SEEK_SET)
            offset = size = 0
            for _ in range(100):
                if time.monotonic() >= deadline:
                    break
                if offset == size:
                    size = getdents(scan, buffer, len(buffer))
                    if size <= 0:
                        position = 0
                        break
                    offset = 0
                _, position, length, _ = DIRENT.unpack_from(buffer, offset)
                name = os.fsdecode(buffer.raw[offset + DIRENT.size:offset + length].split(b"\0", 1)[0])
                offset += length
                if SESSION_FILE.fullmatch(name):
                    remove_expired(sessions, name, now_ns - RETENTION_NS)
        os.pwrite(cursor, str(position).encode().ljust(32), 0)


def remove_expired(sessions, name, cutoff):
    try:
        info = os.stat(name, dir_fd=sessions, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns >= cutoff:
            return
        with state_io.record_lock(sessions, name.removesuffix(".json") + ".lock", timeout=0):
            info = os.stat(name, dir_fd=sessions, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_mtime_ns < cutoff:
                os.unlink(name, dir_fd=sessions)
    except (OSError, ValueError):
        pass


def save(sessions, row):
    state_io.save_latest(sessions, row["key"] + ".json", "ts_ns", row)
    if row["event"] == "SessionStart":
        cleanup(sessions, row["ts_ns"])


def main():
    try:
        now_ns = time.time_ns()
        data = state_io.stdin_object()
        row = capture(data, now_ns) if data is not None else None
        if row is not None:
            with state_io.state_directory() as state, state_io.directory(
                "sessions", parent=state, create=True
            ) as sessions:
                save(sessions, row)
    except Exception:
        # hook の失敗を Claude に伝えない。
        pass


if __name__ == "__main__":
    main()
