import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from dev_dashboard.sources import JST
from recorders import ops_ledger


FIXTURES = Path(__file__).parent / "fixtures" / "ops_ledger"
KEY = "fedcba9876543210"


class OpsLedgerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "ledger"
        self.dashboard = self.root / "dashboard"
        self.codex_home = self.root / "codex"
        (self.dashboard / "sessions").mkdir(parents=True)
        self.session = self.dashboard / "sessions" / f"{KEY}.json"
        self.usage = self.dashboard / "claude-usage.json"
        shutil.copyfile(FIXTURES / "session.json", self.session)
        shutil.copyfile(FIXTURES / "claude-usage.json", self.usage)
        self.codex_output = (FIXTURES / "codex-quota.json").read_text()
        self.units = {
            unit: f"Id={unit}\n" + (FIXTURES / ("timer.txt" if unit.endswith(".timer")
                                               else "service.txt")).read_text()
            for unit in ops_ledger.UNITS
        }
        self.command = str(self.root / "fake-systemctl")
        self.now = datetime(2026, 12, 9, tzinfo=JST)
        self.calls = []
        self.codex_fails = False
        self.args = [
            "run", "--state-dir", str(self.state), "--dashboard-state", str(self.dashboard),
            "--codex-home", str(self.codex_home), "--systemctl", self.command,
        ]

    def fake_command(self, command, **kwargs):
        self.calls.append(command)
        if command == [str(self.codex_home / "bin" / "codex-status"), "--quota"]:
            self.assertFalse(kwargs["shell"])
            if self.codex_fails:
                raise subprocess.TimeoutExpired(command, 20, stderr="synthetic private detail")
            return subprocess.CompletedProcess(command, 0, self.codex_output)
        unit = command[3]
        self.assertEqual(command, [self.command, "--user", "show", unit, "-p",
                                   ",".join(ops_ledger.PROPERTIES)])
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(kwargs["env"]["LANG"], "C")
        self.assertEqual(kwargs["env"]["TZ"], "UTC")
        output = self.units.get(unit)
        if output is None:
            raise subprocess.CalledProcessError(1, command, stderr="synthetic private detail")
        return subprocess.CompletedProcess(command, 0, output)

    def run_ledger(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        old_mask = os.umask(0o077)
        try:
            with (patch.object(ops_ledger, "datetime", wraps=datetime) as clock,
                  patch.object(ops_ledger.subprocess, "run", side_effect=self.fake_command),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                clock.now.return_value = self.now
                status = ops_ledger.main([*self.args, *args])
        finally:
            os.umask(old_mask)
        return status, stdout.getvalue(), stderr.getvalue()

    def rows(self, kind, month="202612"):
        target = self.state / f"{kind}-{month}.jsonl"
        if not target.exists():
            return []
        return [json.loads(line) for line in target.read_text().splitlines()]

    def test_four_kinds_and_second_run_is_unchanged(self):
        self.assertEqual(self.run_ledger(), (0, "records=7 failures=0\n", ""))
        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.state.iterdir()})
        self.assertEqual(len([call for call in self.calls if call[-1] == "--quota"]), 1)
        self.assertEqual(self.rows("claude_quota")[0]["values"], {
            "five_hour_used": 18.5, "five_hour_resets_at": 1796745600, "seven_day_used": 0,
        })
        self.assertEqual(self.rows("codex_quota")[0]["values"], {
            "five_hour_used": 5, "five_hour_resets_at": 1796745600, "seven_day_used": 7,
        })
        session = self.rows("claude_session")[0]
        self.assertEqual(session["values"], {"key": KEY, "event": "permission_request",
                                             "event_at": 1796742000})
        self.assertEqual(session["observed_at"], "2026-12-09T00:00:00+09:00")
        self.assertEqual(session["schema"], "ops-sample/1")
        jobs = self.rows("bot_run")
        self.assertEqual(jobs[0]["values"], dict(bot="crv_watch", result="succeeded",
                         exit_code=0, reason_code="success", started_at=1796741820,
                         ended_at=1796741880))
        self.assertEqual(jobs[-1]["values"], dict(bot="ma1_due_pc_timer", active_state="active",
                                                 unit_file_state="enabled"))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        for path in self.state.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        contents = b"".join(before.values())
        for omitted in (b"cwd_name", b"task_hint", b"boot_id", b'"pid"', b"synthetic", b"LastTriggerUSec"):
            self.assertNotIn(omitted, contents)

    def test_changes_gone_jst_rollover_and_skip(self):
        self.run_ledger()
        self.session.write_text(json.dumps(dict(event="Stop", ts_ns=1796742060000000000)))
        service = "ma1-run-due.service"
        self.units[service] = self.units[service].replace(
            "ConditionResult=yes", "ConditionResult=no"
        ).replace("ConditionTimestamp=Tue 2026-12-08 14:57", "ConditionTimestamp=Tue 2026-12-08 14:59")
        self.units["crv-watch.timer"] = self.units["crv-watch.timer"].replace("14:57", "14:59")
        self.units["ma1-due-pc.timer"] = self.units["ma1-due-pc.timer"].replace("enabled", "disabled")
        self.assertEqual(self.run_ledger(), (0, "records=3 failures=0\n", ""))
        self.assertEqual(self.rows("claude_session")[-1]["values"]["event"], "stop")
        self.assertEqual(self.rows("bot_run")[-2]["values"], dict(bot="ma1_run_due",
                         result="skipped", reason_code="condition", ended_at=1796741940))
        self.assertEqual(self.rows("bot_run")[-1]["values"]["unit_file_state"], "disabled")
        self.session.unlink()
        self.now = datetime(2027, 1, 1, tzinfo=JST)
        self.assertEqual(self.run_ledger(), (0, "records=2 failures=0\n", ""))
        self.assertEqual(self.rows("claude_session", "202701")[0]["values"]["event"], "gone")
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_bot_failure_before_main_process_start(self):
        self.run_ledger()
        unit = "crv-watch.service"
        self.units[unit] = self.units[unit].replace(
            "Result=success", "Result=resources"
        ).replace("ExecMainStartTimestamp=Tue 2026-12-08 14:57:00 UTC", "ExecMainStartTimestamp="
        ).replace("ExecMainExitTimestamp=Tue 2026-12-08 14:58:00 UTC", "ExecMainExitTimestamp=")
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.assertEqual(self.rows("bot_run")[-1]["values"], dict(
            bot="crv_watch", result="failed", reason_code="resources",
        ))

    def test_bot_completion_is_deferred_while_service_is_activating(self):
        self.assertIn("ActiveState", ops_ledger.PROPERTIES)
        self.assertEqual(self.run_ledger(), (0, "records=7 failures=0\n", ""))
        previous_rows = self.rows("bot_run")
        checkpoint = self.state / "last.json"
        previous_bots = json.loads(checkpoint.read_text())["bot_run"]
        service = "ma1-run-due.service"
        self.units[service] = self.units[service].replace(
            "ActiveState=inactive", "ActiveState=activating"
        ).replace("ConditionTimestamp=Tue 2026-12-08 14:57", "ConditionTimestamp=Tue 2026-12-08 14:59")
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        self.assertEqual(self.rows("bot_run"), previous_rows)
        self.assertEqual(json.loads(checkpoint.read_text())["bot_run"], previous_bots)

        self.units[service] = self.units[service].replace(
            "ActiveState=activating", "ActiveState=inactive"
        ).replace("ExecMainStartTimestamp=Tue 2026-12-08 14:57", "ExecMainStartTimestamp=Tue 2026-12-08 14:59"
        ).replace("ExecMainExitTimestamp=Tue 2026-12-08 14:58:00",
                  "ExecMainExitTimestamp=Tue 2026-12-08 14:59:30")
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        rows = self.rows("bot_run")
        self.assertEqual(rows[:-1], previous_rows)
        self.assertEqual(rows[-1]["values"], dict(bot="ma1_run_due", result="succeeded",
                         reason_code="success", exit_code=0, started_at=1796741940,
                         ended_at=1796741970))

    def test_codex_failure_and_interval(self):
        self.codex_fails = True
        self.assertEqual(self.run_ledger(), (1, "records=7 failures=1\n", "codex_unavailable\n"))
        self.assertEqual(self.rows("codex_quota")[0]["values"], {})
        self.assertEqual(self.rows("codex_quota")[0]["quality"], "unavailable")
        self.codex_fails = False
        self.now += timedelta(minutes=54, seconds=59)
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        self.now += timedelta(seconds=1)
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.assertEqual(self.rows("codex_quota")[-1]["quality"], "ok")

    def test_no_zero_fill_for_missing_sources(self):
        self.usage.unlink()
        self.session.unlink()
        self.session.parent.rmdir()
        self.units["crv-watch.service"] = None
        self.assertEqual(self.run_ledger(), (1, "records=7 failures=1\n", "systemctl_unavailable\n"))
        for kind in ("claude_quota", "claude_session"):
            self.assertEqual(self.rows(kind)[0]["values"], {})
            self.assertEqual(self.rows(kind)[0]["quality"], "unavailable")
        self.assertEqual(self.rows("bot_run")[0]["values"], {"bot": "crv_watch"})
        self.assertEqual(self.rows("bot_run")[0]["quality"], "unavailable")
        self.assertEqual(self.run_ledger(), (1, "records=0 failures=1\n", "systemctl_unavailable\n"))

    def test_invalid_values_do_not_prevent_other_samples(self):
        self.usage.write_text('{"five_hour":{"used_percentage":"/synthetic/private"}}')
        self.session.write_text('{"event":"arbitrary_word","ts_ns":1796742000000000000}')
        self.units["crv-watch.timer"] = self.units["crv-watch.timer"].replace("enabled", "private text")
        self.assertEqual(self.run_ledger(), (1, "records=4 failures=3\n", "invalid_value\n" * 3))
        self.assertEqual(self.rows("claude_quota"), [])
        self.assertEqual(self.rows("claude_session"), [])
        self.assertEqual(len(self.rows("bot_run")), 3)
        for path in self.state.iterdir():
            self.assertNotRegex(path.read_bytes(), re.compile(rb"/synthetic|arbitrary_word|private text"))

    def test_limits_preserve_existing_files(self):
        self.run_ledger()
        before = {path.name: path.read_bytes() for path in self.state.iterdir()}
        self.now += timedelta(hours=1)
        self.usage.write_text('{"five_hour":{"used_percentage":55}}')
        for options in (("--file-limit", "1"), ("--total-limit", "1")):
            with self.subTest(options=options):
                self.assertEqual(self.run_ledger(*options),
                                 (1, "records=0 failures=2\n", "size_limit\n" * 2))
                self.assertEqual(before, {path.name: path.read_bytes() for path in self.state.iterdir()})

    def test_unsafe_directory_and_file_modes(self):
        self.state.mkdir(mode=0o755)
        self.state.chmod(0o755)
        self.assertEqual(self.run_ledger(), (1, "", "unsafe_permissions\n"))
        self.assertEqual(list(self.state.iterdir()), [])
        self.state.chmod(0o700)
        target = self.state / "claude_quota-202612.jsonl"
        target.touch()
        target.chmod(0o644)
        self.assertEqual(self.run_ledger(), (1, "records=6 failures=1\n", "unsafe_permissions\n"))
        self.assertEqual(target.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)

    def test_cli_rejects_arguments_without_echoing(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "recorders.ops_ledger", *self.args, "/synthetic/private"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (2, "", "invalid_arguments\n"))
        self.assertFalse(self.state.exists())

    def test_unsafe_current_ledger_fails_without_changes_to_its_input(self):
        self.run_ledger()
        target = self.state / "claude_session-202612.jsonl"
        original = target.read_bytes()
        target.chmod(0o644)
        self.assertEqual(self.run_ledger(), (1, "records=0 failures=1\n", "unsafe_permissions\n"))
        self.assertEqual(target.read_bytes(), original)

        target.unlink()
        target.mkdir(mode=0o700)
        unit = "crv-watch.timer"
        self.units[unit] = self.units[unit].replace("enabled", "disabled")
        self.assertEqual(self.run_ledger(), (1, "records=1 failures=1\n", "unsafe_permissions\n"))
        self.assertTrue(target.is_dir())
        self.assertEqual(self.rows("bot_run")[-1]["values"]["unit_file_state"], "disabled")

    def test_symlink_output_directory(self):
        destination = self.root / "destination"
        self.state.symlink_to(destination, target_is_directory=True)
        self.assertEqual(self.run_ledger(), (1, "", "unsafe_directory\n"))
        self.assertFalse(destination.exists())
        destination.mkdir(mode=0o700)
        self.assertEqual(self.run_ledger(), (1, "", "unsafe_directory\n"))
        self.assertEqual(list(destination.iterdir()), [])

    def test_symlink_output_files(self):
        self.state.mkdir(mode=0o700)
        destination = self.root / "destination"
        destination.write_bytes(b"{}\n")
        destination.chmod(0o600)
        for name in ("last.json", "claude_quota-202612.jsonl", ".synthetic.tmp"):
            with self.subTest(name=name):
                link = self.state / name
                link.symlink_to(destination)
                with patch.object(ops_ledger.state_io.secrets, "token_hex", return_value="synthetic"):
                    self.assertEqual(self.run_ledger()[0], 1)
                self.assertTrue(link.is_symlink())
                self.assertEqual(destination.read_bytes(), b"{}\n")
                link.unlink()

    def test_invalid_checkpoint_fields_are_dropped_without_losing_valid_values(self):
        self.run_ledger()
        checkpoint = self.state / "last.json"
        before = json.loads(checkpoint.read_bytes())
        dirty = json.loads(checkpoint.read_bytes())
        dirty["task_hint"] = "/synthetic/private"
        dirty["claude_quota"]["five_hour_resets_at"] = [1796745600]
        dirty["claude_quota"]["seven_day_resets_at"] = 10**15
        dirty["claude_session"].update(missing="yes")
        dirty["claude_session"]["events"].update({"synthetic": "stop", "0" * 16: "gone"})
        dirty["codex_quota"] = True
        dirty["bot_run"]["crv_watch_timer"]["change"]["private"] = "synthetic private"
        dirty["bot_run"]["ma1_run_due"]["change"]["ExecMainStatus"] = 1.5
        dirty["ledger_months"]["bot_run"] = "202613"
        checkpoint.write_text(json.dumps(dirty))
        self.assertEqual(self.run_ledger(), (0, "records=3 failures=0\n", "invalid_checkpoint\n"))
        self.assertEqual(json.loads(checkpoint.read_bytes()), before)
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_partial_line_repair_respects_capacity_and_allows_later_appends(self):
        self.run_ledger()
        target = self.state / "claude_quota-202612.jsonl"
        with target.open("ab") as stream:
            stream.write(b'{"partial":"' + b"x" * (self.state / "last.json").stat().st_size)
        before = target.read_bytes()
        self.usage.write_text('{"five_hour":{"used_percentage":55}}')
        line = ops_ledger.sample_line("claude_quota", self.now, {"five_hour_used": 55})
        self.assertEqual(self.run_ledger("--file-limit", str(len(before) + len(line))),
                         (1, "records=0 failures=1\n", "size_limit\n"))
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", "partial_line_repaired\n"))
        self.assertEqual(target.read_bytes(), before + b"\n" + line)
        self.usage.write_text('{"five_hour":{"used_percentage":60}}')
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.assertEqual(json.loads(target.read_bytes().splitlines()[-1])["values"],
                         {"five_hour_used": 60})

    def test_codex_clock_rollback_restarts_interval(self):
        self.run_ledger()
        self.now -= timedelta(days=1)
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.now += timedelta(minutes=54, seconds=59)
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        self.now += timedelta(seconds=1)
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.assertEqual(sum(call[-1] == "--quota" for call in self.calls), 3)

    def test_bot_recovery_records_unchanged_state(self):
        self.run_ledger()
        unit = "crv-watch.timer"
        original = self.units[unit]
        self.units[unit] = None
        self.assertEqual(self.run_ledger(), (1, "records=1 failures=1\n", "systemctl_unavailable\n"))
        self.assertEqual(self.rows("bot_run")[-1]["quality"], "unavailable")
        self.units[unit] = original
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        rows = self.rows("bot_run")
        self.assertEqual(rows[-1]["quality"], "ok")
        self.assertEqual(rows[-1]["values"], rows[2]["values"])
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_missing_current_ledgers_are_recreated_without_waiting(self):
        self.run_ledger()
        for kind in ops_ledger.SOURCES:
            (self.state / f"{kind}-202612.jsonl").unlink()
        self.assertEqual(self.run_ledger(), (0, "records=7 failures=0\n", "ledger_missing\n" * 4))
        self.assertEqual([len(self.rows(kind)) for kind in ops_ledger.SOURCES], [1, 1, 1, 4])
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_bot_service_recovers_without_execution_history(self):
        unit = "crv-watch.service"
        original = self.units[unit].replace(
            "ExecMainStartTimestamp=Tue 2026-12-08 14:57:00 UTC", "ExecMainStartTimestamp="
        ).replace("ExecMainExitTimestamp=Tue 2026-12-08 14:58:00 UTC", "ExecMainExitTimestamp=")
        self.units[unit] = original
        self.assertEqual(self.run_ledger(), (0, "records=6 failures=0\n", ""))
        self.assertFalse(any(row["values"]["bot"] == "crv_watch" for row in self.rows("bot_run")))

        self.units[unit] = None
        self.assertEqual(self.run_ledger(), (1, "records=1 failures=1\n", "systemctl_unavailable\n"))
        self.assertEqual(self.rows("bot_run")[-1]["quality"], "unavailable")
        self.units[unit] = original
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        recovery = self.rows("bot_run")[-1]
        self.assertEqual(recovery["quality"], "ok")
        self.assertEqual(recovery["values"], {"bot": "crv_watch", "state": "available"})
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_old_checkpoint_keeps_values_and_learns_existing_ledger_months(self):
        self.run_ledger()
        checkpoint = self.state / "last.json"
        old = json.loads(checkpoint.read_bytes())
        months = old.pop("ledger_months")
        checkpoint.write_text(json.dumps(old))
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        self.assertEqual(json.loads(checkpoint.read_bytes()), dict(old, ledger_months=months))

    def test_missing_session_ledger_is_recreated_when_no_sessions_remain(self):
        self.run_ledger()
        self.session.unlink()
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        (self.state / "claude_session-202612.jsonl").unlink()
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", "ledger_missing\n"))
        row = self.rows("claude_session")[0]
        self.assertEqual(row["quality"], "ok")
        self.assertEqual(row["values"], {"sessions": 0})
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_empty_session_source_is_observed_on_recovery(self):
        self.session.unlink()
        self.session.parent.rmdir()
        self.assertEqual(self.run_ledger(), (0, "records=7 failures=0\n", ""))
        self.assertEqual(self.rows("claude_session")[-1]["quality"], "unavailable")
        self.session.parent.mkdir()
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        row = self.rows("claude_session")[-1]
        self.assertEqual(row["quality"], "ok")
        self.assertEqual(row["values"], {"sessions": 0})
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))

    def test_empty_session_source_is_observed_once_after_invalid_input(self):
        self.session.write_text("{}")
        for records in (6, 0):
            status, stdout, _ = self.run_ledger()
            self.assertEqual((status, stdout), (1, f"records={records} failures=1\n"))
            self.assertEqual(self.rows("claude_session"), [])
            checkpoint = json.loads((self.state / "last.json").read_bytes())
            self.assertEqual(checkpoint["claude_session"], dict(events={}, awaiting_observation=True))
        self.session.unlink()
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        row, = self.rows("claude_session")
        self.assertEqual((row["quality"], row["values"]), ("ok", {"sessions": 0}))
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        self.assertEqual(self.rows("claude_session"), [row])

    def test_failed_checkpoint_replace_can_repeat_one_append(self):
        self.run_ledger()
        self.usage.write_text('{"five_hour":{"used_percentage":55}}')
        with patch.object(ops_ledger.state_io, "replace_object", side_effect=OSError):
            self.assertEqual(self.run_ledger(), (1, "records=0 failures=1\n", "collector_failed\n"))
        self.assertEqual(self.run_ledger(), (0, "records=1 failures=0\n", ""))
        self.assertEqual(self.run_ledger(), (0, "records=0 failures=0\n", ""))
        first, second, third = self.rows("claude_quota")
        self.assertNotEqual(first, second)
        self.assertEqual(second, third)

    def test_unit_tolerates_missing_read_only_paths(self):
        service = Path(__file__).resolve().parents[1] / "systemd" / "ops-ledger.service"
        paths = next(line for line in service.read_text().splitlines()
                     if line.startswith("ReadOnlyPaths="))
        self.assertEqual(paths.split("=", 1)[1].split(), [
            "-%h/develop/work", "-%h/develop/tools/dev-dashboard", "-%h/.local/state/dev-dashboard",
        ])

    def test_timer_runs_every_ten_minutes_from_minute_two(self):
        timer = Path(__file__).resolve().parents[1] / "systemd" / "ops-ledger.timer"
        schedules = [line for line in timer.read_text().splitlines() if line.startswith("OnCalendar=")]
        self.assertEqual(schedules, ["OnCalendar=*:02/10"])
