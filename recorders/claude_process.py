"""Linux のプロセス識別子。cmdline は argv[0] の境界まで読む。"""

import os
from pathlib import Path

PROC = Path("/proc")


def boot_id(proc=PROC):
    return (proc / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()


def process_stat(pid, proc=PROC):
    raw = (proc / str(pid) / "stat").read_bytes()
    _, separator, tail = raw.rpartition(b") ")
    if not separator:
        raise ValueError
    fields = tail.split()
    if len(fields) < 20:
        raise ValueError
    return fields[0], int(fields[1]), int(fields[19])


def is_claude_command(pid, proc):
    folder = proc / str(pid)
    try:
        with (folder / "cmdline").open("rb", buffering=0) as stream:
            command = bytearray()
            for _ in range(4096):
                char = stream.read(1)
                if char in (b"", b"\0"):
                    return os.path.basename(bytes(command)) == b"claude"
                command.extend(char)
    except OSError:
        pass
    return False


def find_claude(proc=PROC):
    pid = os.getppid()
    for _ in range(8):
        if pid <= 1:
            break
        try:
            _, parent, ticks = process_stat(pid, proc)
        except (OSError, ValueError):
            break
        try:
            executable = os.readlink(proc / str(pid) / "exe")
        except OSError:
            executable = ""
        if "/.claude/remote/srv/" in executable:
            break
        if ("/claude/versions/" in executable or "/.claude/remote/ccd-cli/" in executable
                or is_claude_command(pid, proc)):
            return pid, ticks
        pid = parent
    return None, None
