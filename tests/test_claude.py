import fcntl
import json
import multiprocessing
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dev_dashboard import claude
from dev_dashboard.collector import Collector
from dev_dashboard.rules import build_status
from dev_dashboard.server import StatusResponse
from dev_dashboard.sources import Source, make_sources
from recorders import claude_hook, claude_process, claude_statusline, claude_usage_tool, state_io

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000
BOOT = "synthetic-boot"
BASE = dict(event="UserPromptSubmit", cwd_name="demo", task_hint="FX1", pid=123,
            pid_start_ticks=12, boot_id=BOOT, ts_ns=NOW * 10**9)
SECRET = "gh" + "p_" + "Z" * 30
EVENT = dict(session_id="synthetic-session", hook_event_name="PermissionRequest",
             cwd=str(Path.home() / "develop/jobs/FX1/demo"))
KEY = state_io.session_key(EVENT["session_id"])


def write_record(path, row):
    with state_io.directory(path) as fd:
        claude_hook.save(fd, row)


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"

    def run_script(self, name, data, path=None):
        env = {**os.environ, "DEV_DASHBOARD_STATE": str(path or self.state)}
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        args = {"claude_statusline.py": ["statusline"], "claude_usage_tool.py": ["usage"]}.get(name, [])
        return subprocess.run([sys.executable, "-B", str(ROOT / "recorders/hook_entry.py"), *args],
                              input=data, capture_output=True, env=env, timeout=5)

    def assert_silent(self, result):
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))

    def test_hook_allowlist_private_permissions_and_invalid_inputs(self):
        private = dict.fromkeys(("prompt", "transcript_path", "tool_input", "tool_response",
                                 "message", "env", "token"), SECRET)
        self.assert_silent(self.run_script("claude_hook.py", dict(EVENT, **private)))
        sessions = self.state / "sessions"
        path = sessions / f"{KEY}.json"
        row = json.loads(path.read_bytes())
        self.assertEqual(set(row), set(BASE) | {"key"})
        self.assertEqual((row["task_hint"], row["cwd_name"]), ("FX1", "demo"))
        self.assertNotIn(SECRET, path.read_text())
        self.assertNotIn(EVENT["session_id"], path.read_text())
        for file in (path, sessions / f"{KEY}.lock"):
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        for directory in (self.state, sessions):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

        event_json = json.dumps(dict(EVENT, hook_event_name="Stop")).encode()
        content = path.read_bytes()
        for invalid in (b"{", event_json.ljust(state_io.INPUT_LIMIT + 1),
                        dict(EVENT, hook_event_name="PreToolUse")):
            self.assert_silent(self.run_script("claude_hook.py", invalid))
            self.assertEqual(path.read_bytes(), content)
        self.assert_silent(self.run_script("claude_hook.py", EVENT, path=path))
        alias = Path(self.tmp.name) / "alias"
        alias.symlink_to(sessions, target_is_directory=True)
        self.assert_silent(self.run_script("claude_hook.py", EVENT, path=alias))
        self.assertFalse((sessions / "sessions").exists())

    def test_lock_timeout(self):
        self.assert_silent(self.run_script("claude_hook.py", EVENT))
        path = self.state / "sessions" / f"{KEY}.json"
        content = path.read_bytes()
        with (path.with_suffix(".lock")).open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            start = time.monotonic()
            self.assert_silent(self.run_script("claude_hook.py", dict(EVENT, hook_event_name="Stop")))
            self.assertGreaterEqual(time.monotonic() - start, 0.19)
        self.assertEqual(path.read_bytes(), content)

    def test_concurrent_latest_wins_and_invalid_json_is_replaced(self):
        self.state.mkdir()
        path = self.state / f"{KEY}.json"
        path.write_text("{")
        write_record(self.state, dict(BASE, key=KEY))
        self.assertEqual(json.loads(path.read_bytes())["ts_ns"], BASE["ts_ns"])
        offsets = (7, 3, 9, 1, 4, 2)
        context = multiprocessing.get_context("spawn")
        children = [context.Process(target=write_record, args=(self.state, dict(
            BASE, key=KEY, ts_ns=BASE["ts_ns"] + value))) for value in offsets]
        for child in children:
            child.start()
        for child in children:
            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()
            self.assertEqual(child.exitcode, 0)
        write_record(self.state, dict(BASE, key=KEY, ts_ns=BASE["ts_ns"] - 1))
        self.assertEqual(json.loads(path.read_bytes())["ts_ns"], BASE["ts_ns"] + max(offsets))

    def test_notification_reason_task_and_cleanup(self):
        with patch.object(claude_process, "boot_id", return_value=BOOT), \
                patch.object(claude_process, "find_claude", return_value=(None, None)):
            for event, key, value, field, expected in (
                ("Notification", "notification_type", "permission_prompt", "notification_type", "permission_prompt"),
                ("Notification", "notification_type", SECRET, "notification_type", "other"),
                ("SessionEnd", "reason", "user_exit", "end_reason", "user_exit"),
                ("SessionEnd", "reason", "a" * 33, "end_reason", "other"),
            ):
                row = claude_hook.capture(dict(EVENT, hook_event_name=event, **{key: value}), 1)
                self.assertEqual(row[field], expected)
            for cwd in ("/test/FX1", EVENT["cwd"].replace("/FX1/", "/FX1/../"),
                        EVENT["cwd"].replace("/jobs/", "/jobs-extra/")):
                self.assertIsNone(claude_hook.capture(dict(EVENT, cwd=cwd), 1)["task_hint"])

        self.assert_silent(self.run_script("claude_hook.py", EVENT))
        sessions = self.state / "sessions"
        old = sessions / "f123456789abcdef.json"
        old.write_text("{}")
        old_lock = old.with_suffix(".lock")
        old_lock.touch()
        outside = self.state / old.name
        outside.touch()
        for path in (old, old_lock, outside):
            mark = time.time() - 8 * 86400
            os.utime(path, (mark, mark))
        self.assert_silent(self.run_script("claude_hook.py", dict(EVENT, hook_event_name="SessionStart")))
        self.assertFalse(old.exists())
        self.assertTrue(old_lock.exists())
        self.assertTrue(outside.exists())

    def test_proc_matches_only_argv_zero_or_executable(self):
        proc = Path(self.tmp.name)
        for pid, parent, command in (
            (24, 23, b"/usr/bin/python\0claude\0"), (23, 1, b"/custom/bin/claude\0opaque\0"),
        ):
            folder = proc / str(pid)
            folder.mkdir()
            (folder / "cmdline").write_bytes(command)
            (folder / "stat").write_bytes(f"{pid} (process ) name) S {parent} ".encode() +
                                         b"0 " * 17 + b"42 0")
        with patch.object(claude_process.os, "getppid", return_value=24):
            self.assertEqual(claude_process.find_claude(proc), (23, 42))
            (proc / "24/exe").symlink_to("/example/claude/versions/1.0")
            self.assertEqual(claude_process.find_claude(proc), (24, 42))

    def test_input_limit_and_deadline_without_eof(self):
        script = ROOT / "recorders/hook_entry.py"
        for payload in (b"{}", b" " * (state_io.INPUT_LIMIT + 1)):
            with self.subTest(size=len(payload)), subprocess.Popen(
                [sys.executable, "-B", str(script)], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**os.environ, "DEV_DASHBOARD_STATE": str(self.state)},
            ) as child:
                try:
                    start = time.monotonic()
                    child.stdin.write(payload)
                    child.stdin.flush()
                    child.wait(timeout=2)
                    elapsed = time.monotonic() - start
                    self.assertEqual((child.returncode, child.stdout.read(), child.stderr.read()),
                                     (0, b"", b""))
                    if len(payload) > state_io.INPUT_LIMIT:
                        self.assertLess(elapsed, 0.45)
                    else:
                        self.assertGreaterEqual(elapsed, 0.5)
                finally:
                    if child.poll() is None:
                        child.kill()
        self.assertFalse(self.state.exists())

    def test_cleanup_limits_resume_and_keeps_other_session_write(self):
        self.state.mkdir()
        for index in range(105):
            path = self.state / f"{index:016x}.json"
            path.touch()
            os.utime(path, (0, 0))
        other = "a" * 16
        start = dict(BASE, key=KEY, event="SessionStart", ts_ns=time.time_ns())

        def remove_and_write(fd, name, cutoff):
            if not (self.state / f"{other}.json").exists():
                write_record(self.state, dict(BASE, key=other))
            original(fd, name, cutoff)

        original = claude_hook.remove_expired
        with patch.object(claude_hook, "remove_expired", side_effect=remove_and_write):
            write_record(self.state, start)
        self.assertTrue((self.state / f"{other}.json").is_file())
        self.assertGreater(len(list(self.state.glob("*.json"))), 2)
        for _ in range(3):
            write_record(self.state, start)
        self.assertEqual({path.stem for path in self.state.glob("*.json")}, {KEY, other})

    def test_cleanup_stops_at_deadline(self):
        self.state.mkdir()
        (self.state / f"{KEY}.json").touch()
        with state_io.directory(self.state) as fd, \
                patch.object(claude_hook, "remove_expired") as remove, \
                patch.object(claude_hook.time, "monotonic", side_effect=(0, 0, 0.05)):
            claude_hook.cleanup(fd, NOW * 10**9)
        remove.assert_not_called()

    def test_state_rejects_parent_replaced_by_symlink(self):
        root = Path(self.tmp.name)
        parent = root / "parent"
        parent.mkdir()
        outside = root / "outside"
        outside.mkdir()
        real_open = os.open

        def replace_parent(path, *args, **kwargs):
            if path == parent.name:
                parent.rename(root / "original")
                parent.symlink_to(outside, target_is_directory=True)
            return real_open(path, *args, **kwargs)

        with patch.dict(os.environ, DEV_DASHBOARD_STATE=str(parent / "next/state")), \
                patch.object(state_io.os, "open", side_effect=replace_parent):
            with self.assertRaises(OSError):
                with state_io.state_directory():
                    self.fail("symlink accepted")
        self.assertEqual(list(outside.iterdir()), [])

    def test_entry_absorbs_import_and_missing_script_failures(self):
        directory = Path(self.tmp.name)
        entry = directory / "hook_entry.py"
        shutil.copyfile(ROOT / "recorders/hook_entry.py", entry)
        for module, args in (("claude_hook", []), ("claude_statusline", ["statusline"])):
            (directory / f"{module}.py").write_text(
                'import sys\nprint("debug")\nprint("error", file=sys.stderr)\nraise ImportError\n')
            self.assert_silent(subprocess.run([sys.executable, "-B", str(entry), *args],
                                              capture_output=True, timeout=5))
        entry.unlink()
        self.assert_silent(subprocess.run(
            ["/bin/sh", "-c", '"$1" -B "$2" 2>/dev/null || true', "sh", sys.executable, str(entry)],
            capture_output=True, timeout=5))

    def test_state_rejects_normalized_monitored_paths_before_writes(self):
        home = Path("/home/u")
        for path in (
            "//home/u/develop/work/x", "/home//u/develop/work/x",
            "/home/u/./develop/work/x", "//home/u/.",
            "/home/u/develop/work/../../state",
            "//physical/work/x",
        ):
            with self.subTest(path=path), patch.dict(os.environ, DEV_DASHBOARD_STATE=path), \
                    patch.object(Path, "home", return_value=home), \
                    patch.object(Path, "resolve", side_effect=(home, Path("/physical/work"))), \
                    patch.object(state_io.os, "open") as open_directory, \
                    patch.object(state_io.os, "mkdir") as mkdir, \
                    patch.object(state_io.os, "fchmod") as fchmod:
                with self.assertRaises(ValueError), state_io.state_directory():
                    self.fail("unsafe path accepted")
                open_directory.assert_not_called()
                mkdir.assert_not_called()
                fchmod.assert_not_called()

    def test_readme_commands_time_out_silently(self):
        settings = json.loads((ROOT / "README.md").read_text().split("```json\n")[1].split("```")[0])
        entry = Path(self.tmp.name) / "hook_entry.py"
        entry.write_text(
            'import signal\nimport sys\nimport time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'print("diagnostic", file=sys.stderr, flush=True)\n'
            'time.sleep(10)\nprint("late result")\n')
        hook = settings["hooks"]["SessionStart"][0]["hooks"][0]
        self.assertEqual(hook["timeout"], 3)
        for config, seconds in ((hook, 2), (settings["statusLine"], 1)):
            command = config["command"].replace(
                "/absolute/path/to/dev-dashboard/recorders/hook_entry.py", shlex.quote(str(entry)))
            with self.subTest(seconds=seconds):
                self.assertIn(f"timeout -k 0.5 {seconds} python3", command)
                started = time.monotonic()
                self.assert_silent(subprocess.run(["bash", "-c", command],
                                                  capture_output=True, timeout=seconds + 2))
                self.assertGreaterEqual(time.monotonic() - started, seconds)

    def test_statusline_older_capture_cannot_overwrite_newer_save(self):
        data = {"rate_limits": {"five_hour": {"used_percentage": 10}}}
        newer = {"rate_limits": {"five_hour": {"used_percentage": 20}}}
        save = state_io.save_latest

        def reverse_order(*args):
            with patch.object(state_io, "save_latest", wraps=save), \
                    patch.object(state_io, "stdin_object", return_value=newer):
                self.assertEqual(claude_statusline.display(), "5h 20%")
            save(*args)

        with patch.dict(os.environ, DEV_DASHBOARD_STATE=str(self.state)), \
                patch.object(state_io, "stdin_object", return_value=data), \
                patch.object(state_io, "save_latest", side_effect=reverse_order), \
                patch.object(claude_statusline.time, "time_ns", side_effect=(1, 2)):
            self.assertEqual(claude_statusline.display(), "5h 10%")
        row = json.loads((self.state / "claude-usage.json").read_bytes())
        self.assertEqual((row["captured_at_ns"], row["five_hour"]["used_percentage"]), (2, 20))

    def test_proc_desktop_cli_and_relay_boundary(self):
        proc = Path(self.tmp.name)
        for pid, parent, executable in (
            (24, 23, "/home/sample/.claude/remote/ccd-cli/2.1.334-dd2480e155ad"),
            (23, 22, "/home/sample/.claude/remote/srv/version"),
            (22, 1, "/example/claude/versions/1.0"),
        ):
            folder = proc / str(pid)
            folder.mkdir()
            (folder / "exe").symlink_to(executable)
            (folder / "stat").write_bytes(f"{pid} (process) S {parent} ".encode() +
                                         b"0 " * 17 + b"42 0")
        with patch.object(claude_process.os, "getppid", return_value=24):
            self.assertEqual(claude_process.find_claude(proc), (24, 42))
            (proc / "24/exe").unlink()
            self.assertEqual(claude_process.find_claude(proc), (None, None))

    def test_statusline_filters_and_retains_last_record(self):
        data = dict(EVENT, rate_limits={
            "five_hour": {"used_percentage": 56, "resets_at": NOW, "token": SECRET},
            "seven_day": {"used_percentage": 27, "resets_at": "2027-01-01T00:00:00Z", "env": SECRET},
            "other_window": {"used_percentage": 10},
        }, prompt=SECRET)
        result = self.run_script("claude_statusline.py", data)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"5h 56% 7d 27%\n", b""))
        path = self.state / "claude-usage.json"
        content = path.read_bytes()
        row = json.loads(content)
        self.assertEqual(set(row), {"five_hour", "seven_day", "session_key", "captured_at_ns"})
        self.assertEqual(row["session_key"], KEY)
        self.assertEqual(row["five_hour"], {"used_percentage": 56, "resets_at": NOW})
        self.assertEqual(row["seven_day"], {"used_percentage": 27, "resets_at": "2027-01-01T00:00:00Z"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for invalid in (EVENT, b"{", json.dumps(data).encode().ljust(state_io.INPUT_LIMIT + 1),
                        {"rate_limits": {"five_hour": {"used_percentage": True,
                                                      "resets_at": "2027-02-31T00:00:00Z"},
                                         "seven_day": {"used_percentage": 101,
                                                       "resets_at": "2027-01-01T00:00:00+00:60"}}}):
            self.assert_silent(self.run_script("claude_statusline.py", invalid))
            self.assertEqual(path.read_bytes(), content)
        self.assert_silent(self.run_script("claude_statusline.py", data, path=path))


    def test_get_usage_formats_allowlist_and_missing_window(self):
        reset = "2026-12-03T13:10:00.052Z"
        first = dict(label="5-hour limit", percentUsed=52, resetsAt=reset, resetsIn=SECRET)
        second = dict(label="WEEKLY ・ ALL MODELS", percentUsed=66, resetsAt=reset)
        response = dict(plan=dict(status="ok", plan="Pro", extraUsage=SECRET,
                                  windows=[first, second, dict(second, label="Weekly · Sonnet")]),
                        context=dict(tokensUsed=715448, session=SECRET))
        event = dict(EVENT, hook_event_name="PostToolUse", tool_name=claude_usage_tool.TOOL_NAME,
                     transcript_path=SECRET, tool_input=SECRET)
        path = self.state / "claude-usage.json"
        expected = dict(source="get_usage", plan="Pro", session_key=KEY,
                        five_hour=dict(used_percentage=52, resets_at=reset),
                        seven_day=dict(used_percentage=66, resets_at=reset))
        for wrapped in ([dict(type="image"), dict(type="text", text=json.dumps(response))],
                        response, json.dumps(response)):
            self.assert_silent(self.run_script("claude_usage_tool.py", dict(event, tool_response=wrapped)))
            content = path.read_text()
            row = json.loads(content)
            self.assertGreater(row.pop("captured_at_ns"), 0)
            self.assertEqual(row, expected)
            for private in (SECRET, EVENT["session_id"], "715448", "context", "tokensUsed",
                            "transcript_path", "tool_input", "session_id", "resetsIn", "extraUsage"):
                self.assertNotIn(private, content)

        invalid_windows = [
            dict(first, label="Weekly · Sonnet"), dict(first, percentUsed=101),
            dict(first, percentUsed="52"), dict(first, percentUsed=True),
            dict(first, resetsAt=123), dict(first, resetsAt="2026-02-31T13:10:00Z"),
        ]
        valid = dict(event, tool_response=response)
        ignored = [dict(valid, tool_name=name) for name in ("Bash", "mcp__ccd_session_mgmt__list_sessions")]
        ignored.append(dict(valid, hook_event_name="PreToolUse"))
        ignored.extend(dict(event, tool_response=value) for value in (
            [dict(type="text", text="{"), dict(type="text", text=json.dumps(response))],
            dict(plan=dict(status="ok")), dict(plan=dict(status="error", windows=[first])),
            *(dict(plan=dict(status="ok", windows=[window])) for window in invalid_windows),
        ))
        untouched = Path(self.tmp.name) / "ignored"
        for payload in ignored:
            self.assert_silent(self.run_script("claude_usage_tool.py", payload, path=untouched))
            self.assertFalse(untouched.exists())
            self.assert_silent(self.run_script("claude_usage_tool.py", payload))
            self.assertEqual(path.read_text(), content)

        partial = dict(plan=dict(status="ok", plan="Pro!", windows=[first, *invalid_windows]))
        self.assert_silent(self.run_script("claude_usage_tool.py", dict(event, tool_response=partial)))
        row = json.loads(path.read_bytes())
        self.assertIsNone(row["plan"])
        self.assertIsNone(row["seven_day"])
        self.assertEqual(row["five_hour"], expected["five_hour"])

    def test_get_usage_concurrent_writes_keep_latest_capture(self):
        event = dict(EVENT, hook_event_name="PostToolUse", tool_name=claude_usage_tool.TOOL_NAME,
                     tool_response=dict(plan=dict(status="ok", plan="Pro", windows=[
                         dict(label="5-hour limit", percentUsed=52, resetsAt="2026-12-03T13:10:00Z"),
                     ])))
        env = {**os.environ, "DEV_DASHBOARD_STATE": str(self.state)}
        code = (
            "import json, sys; from unittest.mock import patch; "
            "from recorders import claude_usage_tool as tool; "
            "event = json.loads(sys.stdin.read()); "
            "patch.object(tool.state_io, 'stdin_object', return_value=event).start(); "
            "patch.object(tool.time, 'time_ns', return_value=int(sys.argv[1])).start(); tool.main()"
        )

        def launch(stamp):
            child = subprocess.Popen([sys.executable, "-B", "-c", code, str(stamp)],
                                     cwd=ROOT, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            child.stdin.write(json.dumps(event).encode())
            child.stdin.close()
            child.stdin = None
            return child

        children = [launch(stamp) for stamp in (2, 5, 3, 4)]
        for child in children:
            self.assertEqual(child.communicate(timeout=5), (b"", b""))
            self.assertEqual(child.returncode, 0)
        older = launch(1)
        self.assertEqual(older.communicate(timeout=5), (b"", b""))
        self.assertEqual(older.returncode, 0)
        row = json.loads((self.state / "claude-usage.json").read_bytes())
        self.assertEqual((row["captured_at_ns"], row["five_hour"]["used_percentage"]), (5, 52))


class DashboardClaudeTest(unittest.TestCase):
    def test_classification(self):
        def alive(_pid):
            return b"S", 1, 12

        for event, notification, category in (
            ("SessionStart", None, "応答完了（待機中）"),
            ("UserPromptSubmit", None, "作業中"),
            ("PermissionRequest", None, "承認待ち"),
            ("Notification", "permission_prompt", "承認待ち"),
            ("Notification", "elicitation_dialog", "入力待ち"),
            ("Notification", "idle_prompt", "応答完了（待機中）"),
            ("Stop", None, "応答完了（待機中）"),
            ("StopFailure", None, "エラー"),
            ("SessionEnd", None, "セッション終了"),
            ("Notification", "auth_success", "不明"),
            ("unknown", None, "不明"),
        ):
            row = dict(BASE, event=event, notification_type=notification)
            with self.subTest(event=event, notification=notification):
                self.assertEqual(claude.classify(row, BOOT, alive), (category, "alive"))
                unchecked = dict(row, pid=None, pid_start_ticks=None)
                self.assertEqual(claude.classify(unchecked, BOOT, alive), (category, "unknown"))

        def gone(_pid):
            raise FileNotFoundError

        for event, notification in (("UserPromptSubmit", None), ("PermissionRequest", None),
                                    ("Notification", "elicitation_dialog")):
            row = dict(BASE, event=event, notification_type=notification)
            self.assertEqual(claude.classify(row, BOOT, gone), ("異常終了の疑い", "dead"))
            self.assertEqual(claude.classify(row, BOOT, lambda _: (b"S", 1, 13)), ("異常終了の疑い", "dead"))
            self.assertEqual(claude.classify(row, BOOT, lambda _: (b"Z", 1, 12)), ("異常終了の疑い", "dead"))
            self.assertEqual(claude.classify(row, "new-boot", gone), ("再起動前の記録", "unknown"))
        self.assertEqual(claude.classify(dict(BASE, event="SessionEnd"), BOOT, gone),
                         ("セッション終了", "dead"))
        missing = dict(BASE)
        del missing["pid"]
        self.assertEqual(claude.classify(missing, BOOT, alive), ("不明", "unknown"))

    def test_read_limit_and_corrupt_files(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            sessions = state / "sessions"
            sessions.mkdir()
            for index in range(claude.SESSION_LIMIT + 3):
                key = f"{index:016x}"
                (sessions / f"{key}.json").write_bytes(b" " * (state_io.STATE_LIMIT + 1))
            snapshot = claude.read_sessions(state, boot_id=lambda: BOOT)
            self.assertEqual(snapshot, {"rows": [], "corrupt": 200, "skipped": 3})

    def test_full_status_view_join_and_exposure(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            sessions = state / "sessions"
            sessions.mkdir(parents=True)
            cases = [
                dict(event="PermissionRequest"),
                dict(event="Notification", notification_type="elicitation_dialog", task_hint="FX1-W1"),
                dict(event="StopFailure", task_hint="ONLY-UPDATE"),
                dict(event="Stop", task_hint="FX"),
                dict(event="SessionEnd", ts_ns=(NOW - 86401) * 10**9),
                dict(boot_id="previous-boot", ts_ns=(NOW - 86401) * 10**9),
                dict(pid=999),
                dict(event="SessionEnd", ts_ns=(NOW - 86400 + 1) * 10**9),
            ]
            for index, changes in enumerate(cases):
                key = f"abcdef{index:010x}"
                row = dict(BASE, key=key, prompt=SECRET, cwd="/private/full/path")
                row.update(changes)
                (sessions / f"{key}.json").write_text(json.dumps(row))
            (sessions / "1122334455667788.json").write_text("{")
            usage = dict(captured_at_ns=(NOW - 60) * 10**9, source="get_usage",
                         five_hour=dict(used_percentage=56, resets_at=NOW + 1),
                         seven_day=dict(used_percentage=27, resets_at="2027-01-01T00:00:00Z"),
                         session_key=KEY, prompt=SECRET)
            (state / "claude-usage.json").write_text(json.dumps(usage))
            board = dict(tasks=[dict(id="FX1", status="進行中", title="", next_step="")],
                         mtime=NOW, last_updated=None, errors=[])
            sources = make_sources(state, state, state, state)
            self.assertEqual([(source.interval, source.minimum) for source in sources[-2:]],
                             [(15, 5), (30, 5)])
            now = NOW
            collector = Collector([Source("B", "board", 30, 5, lambda: board), *sources[-2:]],
                                  clock=lambda: now)
            before = {file: file.read_bytes() for file in state.rglob("*.json")}

            def process_stat(pid):
                if pid == 999:
                    raise FileNotFoundError
                return b"S", 1, 12

            with patch.object(claude_process, "boot_id", return_value=BOOT), \
                    patch.object(claude_process, "process_stat", side_effect=process_stat):
                collector.collect()
            response = StatusResponse(collector)
            payload = response.encode("detail", None).decode()
            for private in ('"pid"', "pid_start_ticks", "boot_id", BOOT, '"prompt"',
                            SECRET, "/private/full/path", KEY, '"session_key"'):
                self.assertNotIn(private, payload)
            sections = json.loads(payload)["sections"]
            rows = {row["category"]: row for row in sections["running"]}
            self.assertEqual(len(rows), 6)
            self.assertEqual(rows["承認待ち"]["task_hint"], "FX1")
            self.assertRegex(rows["承認待ち"]["key"], r"^[a-f0-9]{8}$")
            for category in ("入力待ち", "エラー", "応答完了（待機中）"):
                self.assertNotIn("task_hint", rows[category])
            self.assertEqual(rows["異常終了の疑い"]["liveness"], "dead")
            self.assertEqual(sections["projects"][0]["category"], "進行中")
            self.assertEqual({row["category"] for row in sections["action"]}, set(claude.ACTION_STATES))
            self.assertEqual({row["category"] for row in sections["stalls"]}, set(claude.FAULT_STATES))
            self.assertIn(dict(source="S", hidden=2, corrupt=1, skipped=0), sections["freshness"])
            original = sections["usage"][2]["data"]["five_hour"]
            self.assertEqual(original["source"], "get_usage")
            self.assertFalse(original["reset_passed"])
            self.assertFalse(original["old"])
            now += 1
            sections = json.loads(response.encode("detail", None))["sections"]
            self.assertEqual(sections["usage"][2]["data"]["five_hour"], dict(original, reset_passed=True))
            self.assertEqual((original["used_percentage"], original["remaining"]), (56, 44))
            self.assertIn(dict(source="S", hidden=3, corrupt=1, skipped=0), sections["freshness"])
            for age, old in ((5 * 3600, False), (5 * 3600 + 1, True)):
                now = NOW - 60 + age
                window = json.loads(response.encode("detail", None))["sections"]["usage"][2]["data"]["five_hour"]
                self.assertEqual(window, dict(original, reset_passed=True, old=old))
            self.assertEqual({file: file.read_bytes() for file in state.rglob("*.json")}, before)

    def test_missing_state_and_missing_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "absent"
            for existing in (False, True):
                sources = make_sources(path, path, path, path)
                collector = Collector(sources[-2:])
                collector.collect()
                status = build_status(collector, "summary")
                self.assertEqual(status["sources"][0]["status"], "unavailable")
                self.assertEqual(status["sources"][1]["reason"], "NOT_RECORDED")
                self.assertEqual(status["sources"][1]["note"], claude.USAGE_MISSING)
                self.assertEqual(status["sections"]["usage"][2]["note"], claude.USAGE_MISSING)
                if not existing:
                    self.assertFalse(path.exists())
                    path.mkdir()


    def test_missing_records_keep_last_session_and_usage_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            sessions = path / "sessions"
            sessions.mkdir()
            session = sessions / f"{KEY}.json"
            usage = path / "claude-usage.json"
            session.write_text(json.dumps(dict(BASE, key=KEY)))
            usage.write_text(json.dumps(dict(captured_at_ns=NOW * 10**9,
                                             five_hour=dict(used_percentage=20))))
            now = NOW
            collector = Collector(make_sources(path, path, path, path)[-2:],
                                  clock=lambda: now, monotonic=lambda: now)
            collector.collect()
            before = dict((source.code, state) for source, state in collector.snapshot()[1])
            session.unlink()
            usage.unlink()
            now += 31
            collector.collect()
            for source, state in collector.snapshot()[1]:
                self.assertEqual((state.status, state.reason), ("stale", "NOT_RECORDED"))
                self.assertEqual(state.value, before[source.code].value)
                self.assertEqual(state.succeeded, NOW)
            for source in build_status(collector, "summary")["sources"]:
                self.assertEqual(source["note"], f'{source["last_success"][6:]} 時点の値'
                                                '（今回は記録が見つかりません）')

    def test_empty_sessions_directory_is_success(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "sessions").mkdir()
            collector = Collector(make_sources(path, path, path, path)[-2:-1])
            collector.collect()
            state = collector.snapshot()[1][0][1]
            self.assertEqual((state.status, state.reason), ("ok", None))
            self.assertEqual(state.value, dict(rows=[], corrupt=0, skipped=0))

    def test_sessions_disappearing_during_scan_keep_last_success(self):
        for step in ("stat", "read"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                sessions = path / "sessions"
                sessions.mkdir()
                session = sessions / f"{KEY}.json"
                sources = make_sources(path, path, path, path)[-2:-1]
                now = NOW
                collector = Collector(sources, clock=lambda: now, monotonic=lambda: now)
                session.write_text(json.dumps(dict(BASE, key=KEY)))
                collector.collect()
                before = collector.snapshot()[1][0][1]
                self.assertEqual(before.status, "ok")
                now += 16
                if step == "stat":
                    entry = SimpleNamespace(name=session.name, stat=Mock(side_effect=FileNotFoundError))
                    disappearance = patch.object(claude.os, "scandir", return_value=nullcontext([entry]))
                else:
                    disappearance = patch.object(state_io, "read_object", side_effect=FileNotFoundError)
                first_fetch = Collector(sources, clock=lambda: now, monotonic=lambda: now)
                with disappearance:
                    collector.collect()
                    first_fetch.collect()
                after = collector.snapshot()[1][0][1]
                self.assertEqual((after.status, after.reason), ("stale", "NOT_RECORDED"))
                self.assertEqual((after.value, after.succeeded), (before.value, before.succeeded))
                initial = first_fetch.snapshot()[1][0][1]
                self.assertEqual((initial.status, initial.reason), ("unavailable", "NOT_RECORDED"))

    def test_sessions_prioritize_newest_mtime_at_end_of_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            sessions = state / "sessions"
            sessions.mkdir()
            for index in range(claude.SESSION_LIMIT + 1):
                (sessions / f"{index:016x}.json").touch()
            with os.scandir(sessions) as entries:
                names = [entry.name for entry in entries]
            newest = sessions / names[-1]
            for name in names:
                os.utime(sessions / name, (0, 0))
            newest.write_text(json.dumps(dict(BASE, key=newest.stem, event="PermissionRequest")))
            result = claude.read_sessions(state, boot_id=lambda: BOOT,
                                          process_stat=lambda _: (b"S", 1, 12))
            self.assertEqual([row["category"] for row in result["rows"]], ["承認待ち"])
            self.assertEqual((result["corrupt"], result["skipped"]), (199, 1))
