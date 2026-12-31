import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from dev_dashboard import notify
from dev_dashboard.collector import Collector
from dev_dashboard.notify import (
    EXISTING, FLAP, Observation, body_for, evaluate, event, live_observation, run_live,
    source_observation,
)
from dev_dashboard.notify_replay import markdown, read_samples, replay, run_replay
from dev_dashboard.sources import FetchError, Source, parse_bots


BOT = ("BT", "crv-watch", "failed")
START = datetime(2026, 12, 9, tzinfo=timezone.utc)
SESSION = ("S", "00000000", "エラー")


def observation(active=False, existing=False):
    return Observation({BOT: body_for(BOT, reason="exit_code")} if active else {},
                       {BOT}, {BOT[:2]} if existing else set())


def kinds(rows):
    return [row["kind"] for row in rows]


class NotifyTest(unittest.TestCase):
    def test_lifecycle_and_24_hours_since_last_event(self):
        state = {}
        self.assertEqual(evaluate(state, observation(True), 0, 2), [])
        self.assertEqual(kinds(evaluate(state, observation(True), 600, 2)), ["発生"])
        self.assertEqual(evaluate(state, observation(True), 600 + 86400 - 1, 2), [])
        self.assertEqual(kinds(evaluate(state, observation(True), 600 + 86400, 2)), ["継続"])
        self.assertEqual(evaluate(state, observation(True), 600 + 86400 * 2 - 1, 2), [])
        self.assertEqual(evaluate(state, observation(), 600 + 86400 * 2, 2), [])
        recovery, = evaluate(state, observation(), 1200 + 86400 * 2, 2)
        self.assertEqual((recovery["kind"], recovery["action"]), ("回復", "不要"))
        self.assertEqual(evaluate(state, observation(), 1800 + 86400 * 2, 2), [])

    def test_flap_and_partial_failure_break_streaks(self):
        state = {}
        evaluate(state, observation(True), 0, 2)
        flap, = evaluate(state, observation(), 600, 2)
        self.assertEqual((flap["kind"], flap["suppression"]), ("抑止", FLAP))
        self.assertEqual(evaluate(state, observation(True), 1200, 2), [])
        self.assertEqual(kinds(evaluate(state, observation(True), 1800, 2)), ["発生"])
        self.assertEqual(evaluate(state, observation(), 2400, 2), [])
        self.assertEqual(kinds(evaluate(state, Observation(), 3000, 2)), ["判定不能"])
        self.assertEqual(evaluate(state, observation(), 3600, 2), [])
        self.assertEqual(kinds(evaluate(state, observation(), 4200, 2)), ["回復"])

    def test_existing_suppression_and_action(self):
        state = {}
        row, = evaluate(state, observation(True, True), 0, 1)
        self.assertEqual((row["kind"], row["suppression"], row["action"]), ("発生", EXISTING, "要る"))
        row, = evaluate(state, observation(False, True), 600, 1)
        self.assertEqual(row["suppression"], EXISTING)
        rows = parse_bots("## 定期 Bot\n| id | 通知先 |\n| --- | --- |\n"
                          "| remote | VM1 経由の slack |\n")
        self.assertEqual(rows[0]["notification"], "VM1 経由")

    def test_source_failure_change_is_not_recovery(self):
        state = {}
        for now, status, expected in (
            (0, "error", ["発生"]),
            (600, "stale", ["発生", "判定不能"]),
            (1200, "ok", ["回復", "回復"]),
        ):
            seen = Observation()
            source_observation(seen, "Q1", status)
            self.assertEqual(kinds(evaluate(state, seen, now, 1)), expected)

    def test_live_uses_action_filters_and_keeps_unknown_bot_and_pm(self):
        def bot(ident, target, state="failed"):
            return dict(id=ident, name="/private/path", stage=None, location="pc", owner=None,
                        notification=target, origin="systemd", state=state,
                        reason="exception with TOKEN=value", history=[])
        bots = {"rows": [bot("crv-watch", "要確認"), bot("ma1-run-due", "slack:ma1"),
                         bot("remote", "VM1 経由"), bot("missing", None, "unavailable")],
                "history_status": "ok"}
        pm = {"rows": [dict(id="PM1", stopped=True, pending=None, observed_at=0, expires_at=None)]}
        def timeout():
            raise FetchError("COMMAND_TIMEOUT")
        collector = Collector([Source("BT", "bots", 60, 5, lambda: bots),
                               Source("PM", "PM", 60, 5, lambda: pm),
                               Source("Q1", "quota", 60, 5, timeout)], clock=lambda: START.timestamp())
        seen = live_observation(collector)
        self.assertNotIn(("PM", "PM1", "未回答の上申"), seen.known)
        self.assertNotIn(("BT", "missing", "failed"), seen.known)
        rows = {row["key"]: row for row in evaluate({}, seen, START.timestamp(), 1)}
        self.assertIsNone(rows[BOT]["suppression"])
        self.assertEqual(rows[("BT", "ma1-run-due", "failed")]["suppression"], EXISTING)
        self.assertEqual(rows[("BT", "remote", "failed")]["suppression"], EXISTING)
        self.assertEqual(rows[("PM", "PM1", "STOP")]["action"], "要る")
        self.assertEqual(rows[("source", "Q1", "failed")]["suppression"], EXISTING)
        self.assertEqual(rows[("source", "Q1", "failed")]["body"]["reason_code"], "COMMAND_TIMEOUT")
        self.assertEqual(set(rows[BOT]["body"]), {"id", "name", "state", "reason_code", "time", "url"})
        serialized = json.dumps(rows[BOT])
        for forbidden in ("/private/path", "exception", "TOKEN", "slack:ma1"):
            self.assertNotIn(forbidden, serialized)

    def test_output_modes_normal_and_exception_checkpoint(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "notify"
            clock = lambda: START.timestamp()
            run_live(path, 1, observation, clock)
            self.assertEqual(list(path.glob("dryrun-*")), [])
            run_live(path, 1, lambda: observation(True), clock)
            checkpoint = path / "last.json"
            previous = checkpoint.read_bytes()
            def failure():
                raise TimeoutError("secret exception")
            run_live(path, 1, failure, clock)
            self.assertEqual(checkpoint.read_bytes(), previous)
            report = path / "dryrun-202612.jsonl"
            self.assertEqual(kinds([json.loads(line) for line in report.read_text().splitlines()]),
                             ["発生", "判定不能"])
            self.assertNotIn("secret exception", report.read_text())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
            for file in path.iterdir():
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)

    def test_collection_exception_breaks_both_streaks(self):
        def failure():
            raise TimeoutError

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notify"
            checkpoint = path / "last.json"
            report = path / "dryrun-202612.jsonl"
            steps = [True, None, True, True, False, None, False, False]
            for index, active in enumerate(steps):
                now = START.timestamp() + index * 600
                run_live(path, 2, failure if active is None else lambda: observation(active),
                         lambda: now)
                if index == 1:
                    self.assertEqual(json.loads(checkpoint.read_text())["entries"], {})
                if index in (2, 5, 6):
                    rows = [json.loads(line) for line in report.read_text().splitlines()]
                    self.assertEqual(kinds(rows), ["判定不能"] if index == 2 else
                                     ["判定不能", "発生", "判定不能"])
                if index == 5:
                    entry, = json.loads(checkpoint.read_text())["entries"].values()
                    self.assertTrue(entry["confirmed"])
                    self.assertEqual(entry["streak"], 0)
                    self.assertEqual(entry["last"], START.timestamp() + 1800)
            self.assertEqual(kinds(map(json.loads, report.read_text().splitlines())),
                             ["判定不能", "発生", "判定不能", "回復"])

    def test_retry_after_append_and_checkpoint_failure(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notify"
            first = START.timestamp()
            run_live(path, 2, lambda: observation(True), lambda: first)

            def fail_final_save(file, content):
                if "pending_events" not in json.loads(content):
                    raise OSError
                notify_write(file, content)

            notify_write = notify.atomic_write
            with patch.object(notify, "atomic_write", side_effect=fail_final_save):
                with self.assertRaises(OSError):
                    run_live(path, 2, lambda: observation(True), lambda: first + 600)
            report = path / "dryrun-202612.jsonl"
            original = report.read_bytes()
            self.assertEqual(kinds(map(json.loads, original.splitlines())), ["発生"])
            self.assertIn("event_id", json.loads(original))
            run_live(path, 2, lambda: observation(True), lambda: first + 1200)
            self.assertEqual(report.read_bytes(), original)
            self.assertNotIn("pending_events", json.loads((path / "last.json").read_text()))

    def test_retry_completes_interrupted_log_line(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notify"
            now = START.timestamp()
            with patch.object(notify, "append_events", side_effect=OSError):
                with self.assertRaises(OSError):
                    run_live(path, 1, lambda: observation(True), lambda: now)
            row, = json.loads((path / "last.json").read_text())["pending_events"]
            report = path / "dryrun-202612.jsonl"
            report.touch(mode=0o600)
            report.write_bytes(notify.encode(row).encode()[:40])
            run_live(path, 1, lambda: observation(True), lambda: now + 600)
            self.assertEqual([json.loads(line) for line in report.read_bytes().splitlines()], [row])

    def test_live_cli_skips_codex_quota_fetches(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notify"
            prior = Observation()
            source_observation(prior, "Q1", "error")
            run_live(path, 1, lambda: prior, lambda: START.timestamp())
            with patch.object(notify, "make_sources") as make_sources:
                quota, board = Mock(), Mock(return_value={})
                make_sources.return_value = [
                    Source("Q1", "公式枠", 60, 5, quota),
                    Source("Q2", "委譲枠", 60, 5, quota),
                    Source("B", "ボード", 60, 5, board),
                ]
                self.assertEqual(notify.main(["--state-dir", str(path)]), 0)
                quota.assert_not_called()
                board.assert_called_once_with()
            self.assertEqual(json.loads((path / "last.json").read_text())["entries"], {})


def sample(minutes, kind, values, quality="ok"):
    return (START.timestamp() + 60 * minutes, kind, quality, values)


class ReplayTest(unittest.TestCase):
    def test_coverage_requires_all_previously_seen_sessions(self):
        samples = [
            sample(0, "claude_session", dict(key="0" * 16, event="stop_failure")),
            sample(10, "claude_session", {}, "unavailable"),
            sample(20, "claude_session", dict(key="1" * 16, event="gone")),
            sample(30, "claude_session", dict(sessions=0)),
        ]
        summary, _, _ = replay(samples, {}, 1)
        self.assertEqual(summary["coverage"], dict(complete=2, partial=1, unknown=1))
        self.assertEqual(summary["healthy"], dict(observations=1, unexpected_notifications=0))
        self.assertEqual(summary["recovery"]["correct"], 1)
        self.assertEqual(summary["recovery"]["on_unknown_or_fault"], 0)

    def test_recovery_and_healthy_metrics_check_against_input(self):
        samples = [
            sample(0, "claude_session", dict(key="0" * 16, event="stop_failure")),
            sample(10, "claude_session", dict(key="0" * 16, event="stop_failure")),
            sample(20, "claude_session", {}, "unavailable"),
            sample(30, "claude_session", dict(sessions=0)),
        ]
        projected_healthy = Observation(known={SESSION})
        with patch("dev_dashboard.notify_replay.ReplayObservations.observe",
                   return_value=projected_healthy), patch("dev_dashboard.notify_replay.evaluate",
                   side_effect=[[], [event(samples[1][0], "回復", SESSION)],
                                [event(samples[2][0], "回復", SESSION)],
                                [event(samples[3][0], "回復", SESSION),
                                 event(samples[3][0], "発生", SESSION)]]):
            summary, _, _ = replay(samples, {}, 1)
        self.assertEqual(summary["recovery"]["correct"], 1)
        self.assertEqual(summary["recovery"]["on_unknown_or_fault"], 2)
        self.assertEqual(summary["healthy"], dict(observations=1, unexpected_notifications=1))

    def test_replay_checks_temporary_parent_before_any_creation(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            ledger, live = root / "ledger", root / "live"
            ledger.mkdir()
            live.mkdir()
            alias = root / "alias"
            alias.symlink_to(ledger, target_is_directory=True)
            for forbidden in (ledger, live, alias):
                with (
                    self.subTest(path=forbidden),
                    patch.dict(os.environ, TMPDIR=str(forbidden)),
                    patch.object(tempfile, "tempdir", None),
                    patch.object(tempfile, "mkdtemp", wraps=tempfile.mkdtemp) as create,
                ):
                    with self.assertRaisesRegex(ValueError, "REPLAY_OUTPUT_DIRECTORY"):
                        run_replay(ledger, None, live, root / "bots.md", 2)
                    create.assert_not_called()
            self.assertEqual(list(ledger.iterdir()), [])
            self.assertEqual(list(live.iterdir()), [])

    def test_replay_rejects_operational_output_paths_with_another_ledger(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            ledger = root / "other-ledger"
            ledger.mkdir()
            state_home = root / ".local/state"
            for name in ("ops-ledger", "ops-notify"):
                protected = state_home / name
                child = protected / "child"
                child.mkdir(parents=True)
                alias = root / f"{name}-alias"
                alias.symlink_to(protected, target_is_directory=True)
                for destination in (protected, child, alias):
                    for temporary in (False, True):
                        with (
                            self.subTest(name=name, path=destination, temporary=temporary),
                            patch.object(Path, "home", return_value=root),
                            patch.dict(os.environ, TMPDIR=str(destination)),
                            patch.object(tempfile, "tempdir", None),
                            patch.object(tempfile, "mkdtemp") as create_temp,
                            patch("dev_dashboard.notify_replay.output_directory") as create_output,
                        ):
                            output = None if temporary else destination
                            with self.assertRaisesRegex(ValueError, "REPLAY_OUTPUT_DIRECTORY"):
                                run_replay(ledger, output, root / "other-live", root / "bots.md", 2)
                            create_temp.assert_not_called()
                            create_output.assert_not_called()
                self.assertEqual(list(protected.iterdir()), [child])
                self.assertEqual(list(child.iterdir()), [])

    def test_evaluation_and_unknown_recovery(self):
        metadata = {
            "crv_watch": dict(id="crv-watch", name=None, interval=600, notification="要確認"),
            "ma1_run_due": dict(id="ma1-run-due", name=None, interval=None, notification="slack:ma1"),
        }
        key = "0" * 16
        samples = [
            sample(0, "bot_run", dict(bot="crv_watch", result="failed", ended_at=START.timestamp())),
            sample(0, "bot_run", dict(bot="ma1_run_due", result="failed")),
            sample(0, "claude_session", dict(key=key, event="stop_failure")),
            sample(0, "codex_quota", {}, "unavailable"),
            sample(10, "claude_session", {}, "unavailable"),
            sample(10, "bot_run", dict(bot="crv_watch", result="succeeded", ended_at=START.timestamp() + 600)),
            sample(30, "bot_run", dict(bot="ma1_run_due"), "unavailable"),
            sample(40, "bot_run", dict(bot="ma1_run_due", result="succeeded")),
            sample(50, "codex_quota", dict(five_hour_used=12)),
            sample(70, "bot_run", dict(bot="crv_watch", result="succeeded", ended_at=START.timestamp() + 4200)),
            sample(80, "claude_session", dict(sessions=0)),
        ]
        summary, events, _ = replay(samples, metadata, 2)
        self.assertEqual(summary["duplicates"], dict(repeated_onset=0, early_reminders=0,
                                                      existing_overlap_suppressed=4))
        self.assertEqual(summary["false_positive_candidates"]["cleared_before_confirmation"], 1)
        self.assertEqual(summary["false_positive_candidates"]["stale_before_resumption"], 1)
        self.assertEqual(summary["recovery"]["on_unknown_or_fault"], 0)
        self.assertGreater(summary["recovery"]["unknown_observations"], 0)
        self.assertEqual(summary["recovery"]["sent"], 1)
        self.assertEqual(summary["healthy"]["unexpected_notifications"], 0)
        self.assertEqual(summary["actions"], {"要る": 0, "確認だけ": 1, "不要": 1})
        self.assertIn("⑤", markdown(summary))
        self.assertIn("判定不能", kinds(events))

    def test_file_order_and_scratch_outputs(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            ledger = root / "ledger"
            ledger.mkdir()
            out = root / "scratch"
            bots = root / "bots.md"
            bots.write_text("# Bot 台帳\n\n## 定期 Bot\n\n| id | 名前・役割 |\n| --- | --- |\n"
                            "| crv-watch | CRV、テスト |\n", encoding="utf-8")
            source = ledger / "claude_quota-202612.jsonl"
            data = ""
            for minutes in (20, 0):
                data += json.dumps(dict(schema="ops-sample/1", kind="claude_quota", quality="ok",
                                        values={"five_hour_used": 1},
                                        observed_at=(START + timedelta(minutes=minutes)).isoformat())) + "\n"
            source.write_text(data)
            self.assertEqual([row[0] for row in read_samples(ledger)],
                             [START.timestamp(), START.timestamp() + 1200])
            with self.assertRaises(ValueError):
                run_replay(ledger, ledger / "invalid", root / "live", bots, 2)
            self.assertFalse((ledger / "invalid").exists())
            with patch("builtins.print"):
                run_replay(ledger, out, root / "live", bots, 2)
            self.assertEqual(source.read_text(), data)
            self.assertFalse((root / "live").exists())
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
            self.assertEqual({file.name for file in out.iterdir()},
                             {"replay-last.json", "replay-events.jsonl", "replay-summary.json", "replay-summary.md"})
            self.assertTrue(all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in out.iterdir()))
