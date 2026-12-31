"""Claude 記録の入出力と、両側で使う入力検証。"""

import fcntl
import hashlib
import json
import os
import re
import secrets
import select
import stat
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

DEFAULT_STATE = Path("~/.local/state/dev-dashboard")
STATE_LIMIT = 8 * 1024
INPUT_LIMIT = 256 * 1024
KEY = re.compile(r"[0-9a-f]{16}")
TASK_HINT = re.compile(r"[A-Z0-9][A-Z0-9-]{0,31}")
ISO_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
WINDOWS = ("five_hour", "seven_day")
# JST に変換したときも datetime の範囲内に収める。
MIN_EPOCH = -62135596800
MAX_EPOCH = 253402268399


def stdin_object():
    fd = sys.stdin.fileno()
    deadline = time.monotonic() + 0.5
    raw = bytearray()
    while len(raw) <= INPUT_LIMIT:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            return None
        chunk = os.read(fd, min(65536, INPUT_LIMIT + 1 - len(raw)))
        if not chunk:
            return decode_object(raw)
        raw.extend(chunk)
    return None

def reject_constant(_value):
    raise ValueError


def decode_object(raw):
    try:
        value = json.loads(raw, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def session_key(value):
    if isinstance(value, str) and value:
        return hashlib.sha256(value.encode()).hexdigest()[:16]
    return None


def cwd_label(value):
    if not isinstance(value, str):
        return ""
    name = Path(value).name
    if name in (".", "..") or "\\" in name:
        return ""
    return "".join(char for char in name[:64] if char.isprintable())


def configured_state():
    return Path(os.environ.get("DEV_DASHBOARD_STATE") or DEFAULT_STATE).expanduser()


def epoch(value):
    try:
        if isinstance(value, str) and ISO_TIME.fullmatch(value):
            value = datetime.fromisoformat(value).timestamp()
        if type(value) in (int, float) and MIN_EPOCH <= value < MAX_EPOCH:
            return value
    except (ValueError, OverflowError):
        pass
    return None


def ns_epoch(value):
    if type(value) is int and 0 < value < MAX_EPOCH * 10**9:
        return value / 10**9
    return None


def usage_window(value):
    if not isinstance(value, dict):
        return None
    percentage = value.get("used_percentage")
    if type(percentage) not in (int, float) or not 0 <= percentage <= 100:
        percentage = None
    reset = value.get("resets_at")
    return dict(used_percentage=percentage, resets_at=reset if epoch(reset) is not None else None)


@contextmanager
def directory(path, *, parent=None, create=False):
    if create:
        try:
            os.mkdir(path, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if create and os.fstat(fd).st_mode & 0o777 != 0o700:
            os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def state_directory():
    configured = configured_state().absolute()
    path = Path("/" + os.path.normpath(configured).lstrip("/"))
    home = Path("/" + os.path.normpath(Path.home().absolute()).lstrip("/"))
    monitored = home / "develop/work"
    if (not path.name or ".." in configured.parts or path in (home, home.resolve()) or
            path.is_relative_to(monitored) or path.is_relative_to(monitored.resolve())):
        raise ValueError
    # ルートから全成分のリンクを拒否し、開いた親からだけ次の成分を操作する。
    with ExitStack() as stack:
        fd = stack.enter_context(directory(path.anchor))
        for part in path.parts[1:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            fd = stack.enter_context(directory(part, parent=fd))
        yield stack.enter_context(directory(path.name, parent=fd, create=True))


@contextmanager
def record_lock(directory_fd, name, timeout=0.2):
    deadline = time.monotonic() + timeout
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.01, remaining))
        os.fchmod(fd, 0o600)
        yield fd
    finally:
        os.close(fd)


def save_latest(directory_fd, name, stamp, row):
    with record_lock(directory_fd, name.removesuffix(".json") + ".lock"):
        try:
            previous = read_object(directory_fd, name)
        except (OSError, ValueError):
            previous = None
        old = (previous or {}).get(stamp)
        if type(old) is not int or old <= row[stamp]:
            replace_object(directory_fd, name, row)


def read_object(directory_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > STATE_LIMIT:
            raise ValueError
        raw = stream.read(STATE_LIMIT)
        if os.fstat(fd).st_size > STATE_LIMIT:
            raise ValueError
    return decode_object(raw)


def replace_object(directory_fd, name, value):
    raw = json.dumps(value, allow_nan=False).encode() + b"\n"
    temporary = f".{secrets.token_hex(12)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
