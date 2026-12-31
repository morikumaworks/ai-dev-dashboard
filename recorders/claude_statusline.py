#!/usr/bin/env python3
"""Claude Code statusLine の利用枠を記録する。"""

import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True

import os
import time

if __package__:
    from . import state_io
else:
    import state_io


def display():
    try:
        data = state_io.stdin_object()
        captured_at_ns = time.time_ns()
        rates = (data or {}).get("rate_limits")
        if not isinstance(rates, dict):
            return ""
        windows = {name: state_io.usage_window(rates.get(name)) for name in state_io.WINDOWS}
        if not any(window and any(value is not None for value in window.values())
                   for window in windows.values()):
            return ""
        record = dict(captured_at_ns=captured_at_ns,
                      session_key=state_io.session_key(data.get("session_id")), **windows)
        with state_io.state_directory() as state:
            state_io.save_latest(state, "claude-usage.json", "captured_at_ns", record)
        parts = []
        for name, label in zip(state_io.WINDOWS, ("5h", "7d")):
            percentage = (windows[name] or {}).get("used_percentage")
            if percentage is not None:
                parts.append(f"{label} {percentage:g}%")
        return " ".join(parts)
    except Exception:
        return ""


def main():
    try:
        result = display()
        if result:
            print(result, flush=True)
    except BrokenPipeError:
        # CPython の終了時に壊れた stdout を再フラッシュさせない。
        os._exit(0)
    except Exception:
        pass


if __name__ == "__main__":
    main()
