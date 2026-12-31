"""Claude Code の get_usage 応答から利用枠を記録する。"""

import re
import time

if __package__:
    from . import state_io
else:
    import state_io

TOOL_NAME = "mcp__ccd_session_mgmt__get_usage"
PLAN_NAME = re.compile(r"[A-Za-z0-9 ]{1,32}")


def response_object(response):
    if isinstance(response, list):
        response = next((item.get("text") for item in response
                         if isinstance(item, dict) and item.get("type") == "text"), None)
        return state_io.decode_object(response) if isinstance(response, str) else None
    if isinstance(response, str):
        return state_io.decode_object(response)
    return response if isinstance(response, dict) else None


def main():
    data = state_io.stdin_object() or {}
    captured_at_ns = time.time_ns()
    if data.get("hook_event_name") != "PostToolUse" or data.get("tool_name") != TOOL_NAME:
        return
    response = response_object(data.get("tool_response")) or {}
    plan = response.get("plan")
    if not isinstance(plan, dict) or plan.get("status") != "ok":
        return
    windows = plan.get("windows")
    if not isinstance(windows, list):
        return

    name = plan.get("plan")
    record = dict(captured_at_ns=captured_at_ns, source="get_usage",
                  plan=name if isinstance(name, str) and PLAN_NAME.fullmatch(name) else None,
                  session_key=state_io.session_key(data.get("session_id")),
                  five_hour=None, seven_day=None)
    for window in windows:
        label = window.get("label") if isinstance(window, dict) else None
        if label == "5-hour limit":
            key = "five_hour"
        elif isinstance(label, str) and label.lower().replace("・", "·") == "weekly · all models":
            key = "seven_day"
        else:
            continue
        reset = window.get("resetsAt")
        if not isinstance(reset, str):
            continue
        clean = state_io.usage_window(dict(used_percentage=window.get("percentUsed"), resets_at=reset))
        if all(value is not None for value in clean.values()):
            record[key] = clean

    if any(record[key] is not None for key in state_io.WINDOWS):
        with state_io.state_directory() as state:
            state_io.save_latest(state, "claude-usage.json", "captured_at_ns", record)
