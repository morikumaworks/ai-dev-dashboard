import json
import math
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from unittest.mock import call, patch

from dev_dashboard.collector import Collector
from dev_dashboard.rules import build_status, redact, status_valid_until
from dev_dashboard.server import StatusResponse
from dev_dashboard.sources import (BOT_PROPERTIES, JST, Source, bot_cells, bot_unit, fetch_bots,
                                   fetch_pm, make_sources, markdown_value, parse_bots, system_bot)
from recorders.ops_ledger import UNITS

NOW = datetime(2026, 12, 9, 12, tzinfo=JST).timestamp()
STAMP = "2026-12-09T12:00:00+09:00"
TIMER = "ma1-due-pc.timer"
SERVICE = "ma1-run-due.service"
FIXTURE = Path(__file__).parent / "fixtures/bots/bots.md"


def units(unit):
    if unit == TIMER:
        return dict(UnitFileState="enabled", NextElapseUSecRealtime="Wed 2026-12-09 03:15:00 UTC")
    return dict(ActiveState="inactive", Result="success", ConditionResult="yes",
                ExecMainExitTimestamp="Wed 2026-12-09 03:00:00 UTC")


class CurrentBotLedgerTest(unittest.TestCase):
    def test_current_bots_have_expected_ids_and_names_from_ledger(self):
        ledger = Path("/home/sample/develop/work/management/bots.md")
        if not ledger.is_file():
            self.skipTest("ローカルの Bot 台帳がありません")
        content = ledger.read_text(encoding="utf-8")
        rows = parse_bots(content)
        self.assert_names_match_ledger(content, rows)

    def test_ledger_names_with_trailing_whitespace_in_heading(self):
        content = """## 定期 Bot\x20\x20
| id | 名前・役割 | 場所 |
| --- | --- | --- |
| sample | 表示名：役割 | pc |
"""
        rows = parse_bots(content)
        self.assertEqual([row["id"] for row in rows], ["sample"])
        self.assert_names_match_ledger(content, rows)

    def assert_names_match_ledger(self, content, rows):
        lines = iter(content.splitlines())
        for line in lines:
            if re.fullmatch(r"#{1,6}\s+定期 Bot\s*#*\s*", line):
                break
        else:
            self.fail("定期 Bot の見出しが台帳にありません")

        table = []
        for line in lines:
            line = line.lstrip()
            if re.match(r"#{1,6}\s", line):
                break
            if line.startswith("|"):
                table.append(bot_cells(line))
        self.assertTrue(len(table) > 2, "台帳にデータ行がない")
        self.assertTrue(len(table) == len(rows) + 2, "台帳と行数が一致しない")
        header, _, *ledger_rows = table
        id_column = header.index("id")
        name_column = header.index("名前・役割")
        seen = set()
        for index, (row, cells) in enumerate(zip(rows, ledger_rows), 1):
            with self.subTest(index=index):
                ident = re.sub(r"\s*（[^（）]+）$", "", markdown_value(cells[id_column]))
                expected_name = None
                if not re.fullmatch(r"[a-z0-9-]{1,40}", ident):
                    expected_id = "ID 不正"
                elif ident in seen:
                    expected_id = "ID 重複"
                else:
                    seen.add(ident)
                    expected_id = ident
                    value = markdown_value(cells[name_column])
                    name, *role = re.split(r"[、・：（(]", value, maxsplit=1)
                    name = name.strip()
                    if role and re.fullmatch(r"[\w ー＋+&＆-]{1,40}", name):
                        expected_name = name
                self.assertTrue(row["id"] == expected_id, "ID が台帳の行と一致しない")
                self.assertTrue(row["name"] == expected_name, "名前が台帳の行と一致しない")


class BotFenceTest(unittest.TestCase):
    def test_fenced_table_is_ignored(self):
        rows = parse_bots("""## 定期 Bot
| id | 名前・役割 | 場所 |
| --- | --- | --- |
| first | Bot、確認 | pc |
```md
| id | 名前・役割 | 場所 |
| --- | --- | --- |
| outside | Name、role | pc |
```
""")
        self.assertEqual([row["id"] for row in rows], ["first"])

    def test_fenced_heading_does_not_end_section(self):
        rows = parse_bots("""## 定期 Bot
```md
## Example
```
| id | 名前・役割 | 場所 |
| --- | --- | --- |
| sample | 表示名：役割 | pc |
""")
        self.assertEqual([(row["id"], row["name"]) for row in rows], [("sample", "表示名")])


class BotNameTest(unittest.TestCase):
    def test_nine_bot_fixture_names(self):
        rows = parse_bots(FIXTURE.with_name("nine-bots.md").read_text(encoding="utf-8"))
        self.assertEqual([(row["id"], row["name"]) for row in rows], [
            ("crv-watch", "巡回確認"),
            ("ma1-run-due", "期限確認"),
            ("quota-snapshot", "利用枠の記録"),
            ("board-digest", None),
            ("hub-report", None),
            ("hub-check", None),
            ("fx-hourly", None),
            ("vps-monitor", None),
            ("codex-usage-monitor", None),
        ])


class BotTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.management = self.root / "management"
        self.management.mkdir()
        shutil.copyfile(FIXTURE, self.management / "bots.md")
        self.home = self.root / "home"
        self.state = self.home / ".local/state"
        self.status = self.state / "bots/sample/status.json"
        self.run = self.enterContext(patch("dev_dashboard.sources.subprocess.run",
                                           side_effect=AssertionError("unexpected subprocess")))

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def fetch(self):
        return fetch_bots(self.management, self.home, clock=lambda: NOW)

    def test_ledger_columns_and_scope(self):
        rows = {row["id"]: row for row in parse_bots(FIXTURE.read_text())}
        self.assertEqual(set(rows), {"sample", "unknown-unit", "remote", "manual-bot", "pm-bot",
                                     "labels", "ID 不正"})
        self.assertEqual(rows["sample"]["stage"], "試験運用")
        self.assertEqual(rows["sample"]["interval"], 900)
        self.assertIsNone(rows["unknown-unit"]["owner"])
        self.assertIsNone(rows["labels"]["name"])
        self.assertIsNone(rows["labels"]["owner"])
        self.assertIsNone(rows["labels"]["notification"])
        with patch("dev_dashboard.sources.bot_unit", side_effect=units) as query:
            data = self.fetch()
        self.assertCountEqual(query.call_args_list, [call(TIMER), call(SERVICE)])
        rows = {row["id"]: row for row in data["rows"]}
        self.assertEqual(rows["unknown-unit"]["state"], "out_of_scope")
        self.assertEqual(rows["remote"]["state"], "ledger_only")
        self.assertEqual(rows["manual-bot"]["state"], "ledger_only")
        self.assertEqual(data["history_status"], "蓄積なし")
        self.assertEqual(rows["sample"]["history"], [])

    def test_nine_ledger_rows_and_safe_labels(self):
        fixture = FIXTURE.with_name("nine-bots.md").read_text()
        self.assertFalse(next(line for line in fixture.splitlines()
                              if "quota-snapshot" in line).endswith("|"))
        rows = parse_bots(fixture)
        self.assertEqual(len(rows), 9)
        self.assertEqual([row["id"] for row in rows[-2:]], ["vps-monitor", "codex-usage-monitor"])
        self.assertEqual([row["name"] for row in rows[:3]], ["巡回確認", "期限確認", "利用枠の記録"])
        self.assertEqual([row["owner"] for row in rows[:3]], ["CRV", "MA1", "AH"])
        self.assertEqual([rows[i]["notification"] for i in (0, 1, 6)], ["slack:demo", "なし", "VM1 経由"])
        self.assertNotIn("内部メモ", json.dumps(rows, ensure_ascii=False))
        extra = (
            "| vps-monitor（注記） | 重複行の原文 | pc | systemd-user:crv-watch.timer | CRV | slack:demo |\n"
            "| bad/id（注記） | 不正行の原文 | pc | systemd-user:ma1-due-pc.timer | CRV | slack:demo |\n"
            f"| long-label | {'長' * 41}（合成メモ） | pc | manual | CRVbad | slack:demo 内部メモ |\n"
        )
        (self.management / "bots.md").write_text(fixture + extra)
        with patch("dev_dashboard.sources.bot_unit", side_effect=units):
            data = self.fetch()
        self.assertEqual(len(data["rows"]), 12)
        self.assertEqual([row["id"] for row in data["rows"][9:11]], ["ID 重複", "ID 不正"])
        for row in data["rows"][9:]:
            self.assertEqual(row["origin"], "台帳のみ")
            self.assertTrue(all(row[key] is None for key in ("name", "owner", "notification")))
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)], clock=lambda: NOW)
        collector.collect()
        api = build_status(collector, "detail")["sections"]["bots"]["rows"]
        self.assertEqual([row["id"] for row in api[9:11]], ["ID 重複", "ID 不正"])
        self.assertNotIn("行の原文", json.dumps(api, ensure_ascii=False))

    def test_malformed_rows_keep_later_bots(self):
        rows = parse_bots(r"""## 定期 Bot
| id | 名前・役割 | 場所 |
| --- | --- | --- |
#bad | Name | pc
形式不正の原文
| only-id |
| escaped | 表示名（役割\|補足） | pc |
| free-text | 来週まで顧客への連絡を保留 | vps |
""")
        self.assertEqual([row["id"] for row in rows],
                         ["ID 不正", "ID 不正", "only-id", "escaped", "free-text"])
        self.assertTrue(all(rows[2][key] is None for key in
                            ("name", "stage", "location", "owner", "notification", "interval")))
        self.assertEqual((rows[3]["name"], rows[3]["location"]), ("表示名", "pc"))
        self.assertIsNone(rows[4]["name"])
        self.assertNotIn("来週まで顧客への連絡を保留", json.dumps(rows, ensure_ascii=False))

    def test_table_restarts_only_after_header_and_separator(self):
        for end in ("", "- note | details", "* note", "+ note", "1. note", "2) note",
                    ">quote", "```", "## 次の見出し | 補足"):
            with self.subTest(end=end):
                rows = parse_bots("\n".join([
                    "## 定期 Bot", "| id | 名前・役割 | 場所 |", "| --- | --- | --- |",
                    "| first | Bot、確認 | pc |", end, "| outside | Name | pc |",
                    "| id | 名前・役割 | 場所 |", "| still-outside | Name | pc |",
                    "| 名前・役割 | id | 場所 |", "| --- | --- | --- |",
                    "| 次のBot・確認 | second | vps |",
                ]))
                expected = ["first"] if end in ("```", "## 次の見出し | 補足") else ["first", "second"]
                self.assertEqual([row["id"] for row in rows], expected)

    def test_all_required_systemd_units_start_in_parallel_and_are_deduplicated(self):
        fixture = FIXTURE.with_name("nine-bots.md").read_text()
        (self.management / "bots.md").write_text(
            fixture + "| another | 巡回 | pc | systemd-user:crv-watch.timer | CRV | なし |\n")
        barrier = Barrier(len(UNITS), timeout=2)

        def query(unit):
            barrier.wait()
            return units(TIMER if unit.endswith(".timer") else SERVICE)

        with patch("dev_dashboard.sources.bot_unit", side_effect=query) as mock:
            rows = self.fetch()["rows"]
        self.assertCountEqual(mock.call_args_list, [call(unit) for unit in UNITS])
        self.assertEqual([rows[i]["state"] for i in (0, 1, 9)], ["idle"] * 3)

    def test_make_sources_registers_fixture_sources_at_60_seconds(self):
        self.write(self.status, dict(schema="bot-status/1", bot="sample", state="idle", observed_at=STAMP))
        (self.management / "pm").mkdir()
        sources = {source.code: source for source in make_sources(
            self.management / "board.md", self.management / "updates", self.root, self.root / "state")}
        with patch("dev_dashboard.sources.Path.home", return_value=self.home):
            for code in ("BT", "PM"):
                self.assertEqual(sources[code].interval, 60)
                self.assertIn("rows", sources[code].fetch())
        self.run.assert_not_called()

    def test_systemctl_fixed_args_and_missing_unit(self):
        self.assertIn("NextElapseUSecMonotonic", BOT_PROPERTIES)
        for unit in (TIMER, SERVICE):
            self.assertIn(unit, UNITS)
            self.run.side_effect = None
            self.run.return_value = subprocess.CompletedProcess([], 1, f"Id={unit}\nLoadState=not-found\n")
            self.assertIsNone(bot_unit(unit))
            args, kwargs = self.run.call_args
            self.assertEqual(args[0], ["systemctl", "--user", "show", unit, "-p", ",".join(BOT_PROPERTIES)])
            self.assertIs(kwargs["shell"], False)
            self.assertEqual(kwargs["timeout"], 10)
            self.assertEqual(kwargs["env"]["TZ"], "UTC")
        self.run.reset_mock()
        with self.assertRaises(ValueError):
            bot_unit("rogue.timer")
        self.run.assert_not_called()

    def test_systemd_precedence_and_condition_timestamp(self):
        timer, service = units(TIMER), units(SERVICE)
        service.update(ConditionResult="no", ConditionTimestamp="Wed 2026-12-09 03:01:00 UTC",
                       Result="exit-code")
        query = {TIMER: timer, SERVICE: service}.get
        result = system_bot(TIMER, SERVICE, query)
        self.assertEqual((result["state"], result["reason"], result["last_run"]),
                         ("paused", "condition", NOW + 60))
        self.assertEqual(result["next_run"], NOW + 900)
        service["ActiveState"] = "activating"
        self.assertEqual(system_bot(TIMER, SERVICE, query)["state"], "running")
        service.update(ActiveState="inactive", ConditionTimestamp="Wed 2026-12-09 02:59:00 UTC")
        self.assertEqual(system_bot(TIMER, SERVICE, query)["state"], "failed")
        service["Result"] = "success"
        timer["UnitFileState"] = "disabled"
        self.assertEqual(system_bot(TIMER, SERVICE, query)["state"], "disabled")
        self.assertEqual(system_bot(TIMER, SERVICE, {TIMER: timer}.get)["state"], "not_installed")

    def test_status_priority_invalid_file_and_symlink(self):
        good = dict(schema="bot-status/1", bot="sample", state="paused", observed_at=STAMP,
                    reason_code="STOP_FILE", next_run_at=None, last_job=dict(
                        started_at="2026-12-09T11:59:32+09:00", ended_at=STAMP, result="timeout",
                        exit_code=0, job_id="do not display"), unknown="do not display")
        self.write(self.status, good)
        data = self.fetch()
        row = data["rows"][0]
        self.assertEqual((row["origin"], row["state"], row["reason"], row["last_run"]),
                         ("status.json", "paused", "STOP_FILE", NOW))
        row["history"] = [dict(result="succeeded", at=NOW - 3600, exit_code=0)]
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)], clock=lambda: NOW)
        collector.collect()
        api = build_status(collector, "detail")["sections"]["bots"]["rows"][0]
        self.assertEqual(api["last_job"], dict(result="timeout", exit_code=0,
                                               started_at="2026-12-09T11:59:32+09:00", ended_at=STAMP))
        self.assertEqual(api["history"]["succeeded"], 1)
        cases = [dict(good, bot="another"), dict(good, observed_at="invalid"), dict(good, state=[]),
                 dict(good, last_job={"result": "bad"}), dict(good, unknown="x" * 8192),
                 dict(good, last_job=dict(result="timeout", exit_code=True)),
                 dict(good, last_job=dict(result="timeout", ended_at="bad"))]
        for value in cases:
            with self.subTest(fields=list(value)):
                self.write(self.status, value)
                self.assertEqual(self.fetch()["rows"][0]["state"], "unavailable")
        other = self.root / "other.json"
        self.write(other, good)
        self.status.unlink()
        self.status.symlink_to(other)
        self.assertEqual(self.fetch()["rows"][0]["state"], "unavailable")
        self.status.unlink()
        self.status.parent.rmdir()
        outside = self.root / "outside"
        self.write(outside / "status.json", good)
        self.status.parent.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.fetch()["rows"][0]["state"], "unavailable")
        self.run.assert_not_called()

    def test_monotonic_schedule_without_realtime_is_displayed_without_conversion(self):
        timer = units(TIMER)
        for realtime, monotonic, expected in (
            ("", "2h 15min", "—（単調時計）"),
            ("", "8123123", "—（単調時計）"),
            ("", "0", None), ("", "0us", None), ("", "infinity", None),
            ("", "18446744073709551615", None), ("", "bad 2h", None),
            (timer["NextElapseUSecRealtime"], "2h", "12-09 12:15"),
        ):
            with self.subTest(realtime=realtime, monotonic=monotonic):
                timer.update(NextElapseUSecRealtime=realtime, NextElapseUSecMonotonic=monotonic)
                with patch("dev_dashboard.sources.bot_unit", side_effect={TIMER: timer, SERVICE: units(SERVICE)}.get):
                    data = self.fetch()
                collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)], clock=lambda: NOW)
                collector.collect()
                row = build_status(collector, "detail")["sections"]["bots"]["rows"][0]
                self.assertEqual(row["next_run"], expected)
                self.assertEqual(row["next_run_at"], "2026-12-09T12:15:00+09:00" if realtime else None)
                self.assertEqual(row["last_run_at"], STAMP)
                self.assertEqual(row["interval"], 900)

    def test_agent_hub_uses_pm_only_for_task_ids(self):
        regular, heading, tools = FIXTURE.read_text().partition("## ツール")
        extra = "| 値 | hub-only | 確認 | 試験運用 | pc | agent-hub:hub-check |"
        (self.management / "bots.md").write_text(f"{regular.rstrip()}\n{extra}\n\n{heading}{tools}")
        with patch("dev_dashboard.sources.bot_unit", side_effect=units):
            bots = self.fetch()
        task = dict(id="DEMO-1", stopped=False, pending=None, observed_at=NOW, turns=None,
                    requests=None, max_turns=None, max_requests=None, expires_at=None)

        def fail_pm():
            raise OSError

        for pm, expected in (
            (lambda: dict(rows=[dict(task, stopped=True)]), "paused"),
            (lambda: dict(rows=[task]), "unknown"),
            (lambda: dict(rows=[dict(task, stopped=None)]), "unavailable"),
            (lambda: dict(rows=[]), "unavailable"),
            (fail_pm, "unavailable"),
        ):
            with self.subTest(expected=expected):
                collector = Collector([Source("BT", "Bot", 60, 5, lambda: bots),
                                       Source("PM", "PM", 60, 5, pm)], clock=lambda: NOW)
                collector.collect()
                rows = {row["id"]: row for row in build_status(collector, "detail")["sections"]["bots"]["rows"]}
                self.assertEqual((rows["hub-only"]["state"], rows["hub-only"]["origin"]),
                                 ("ledger_only", "台帳のみ"))
                self.assertEqual((rows["pm-bot"]["state"], rows["pm-bot"]["origin"]),
                                 (expected, "agent-hub"))

    def test_d0_merges_months_and_keeps_latest_ten(self):
        folder = self.state / "ops-ledger"
        folder.mkdir(parents=True)
        for month, indices in (("202611", range(8)), ("202612", range(8, 14)), ("202610", [30])):
            with (folder / f"bot_run-{month}.jsonl").open("w") as stream:
                for index in reversed(indices):
                    values = dict(bot="ma1_run_due", result=("succeeded", "failed", "skipped")[index % 3],
                                  ended_at=NOW - 86400 * (14 - index), exit_code=index)
                    stream.write(json.dumps(dict(schema="ops-sample/1", kind="bot_run", quality="ok",
                                                 observed_at=STAMP, values=values)) + "\n")
                stream.write(json.dumps(dict(schema="ops-sample/1", kind="bot_run", quality="ok",
                                             values=dict(bot="ma1_due_pc_timer", unit_file_state="enabled"))) + "\n")
        with patch("dev_dashboard.sources.bot_unit", side_effect=units):
            data = self.fetch()
        self.assertEqual(data["history_status"], "取得済み")
        runs = data["rows"][0]["history"]
        self.assertEqual([run["exit_code"] for run in runs], list(range(13, 3, -1)))
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)], clock=lambda: NOW)
        collector.collect()
        history = build_status(collector, "detail")["sections"]["bots"]["rows"][0]["history"]
        self.assertEqual(history, dict(succeeded=3, failed=4, skipped=3,
                                       last_failure="12-08 12:00"))

    def test_bot_api_serializes_at_most_ten_runs_in_descending_order(self):
        with patch("dev_dashboard.sources.bot_unit", side_effect=units):
            data = self.fetch()
        row = data["rows"][0]
        row["history"] = [
            dict(result="succeeded", at=NOW - 60 * minute, exit_code=minute)
            for minute in reversed(range(12))
        ]
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)], clock=lambda: NOW)
        collector.collect()
        status = build_status(collector, "detail")
        self.assertEqual(status["generated_at"], "12-09 12:00")
        self.assertEqual(status["sections"]["bots"]["generated_at_iso"], STAMP)
        api = status["sections"]["bots"]["rows"][0]
        self.assertEqual(api["runs"], [dict(result="succeeded", at=STAMP, exit_code=0)] + [
            dict(result="succeeded", at=f"2026-12-09T11:{60 - minute}:00+09:00", exit_code=minute)
            for minute in range(1, 10)
        ])
        self.assertEqual(api["last_run_at"], STAMP)
        self.assertEqual(api["next_run_at"], "2026-12-09T12:15:00+09:00")
        self.assertEqual(api["interval"], 900)

    def test_bot_last_success_survives_unrelated_collection_until_bt_is_refetched(self):
        now, monotonic = NOW, 0
        collector = Collector([
            Source("BT", "Bot", 60, 5, lambda: dict(rows=[], history_status="蓄積なし")),
            Source("PM", "PM", 5, 5, lambda: dict(rows=[])),
        ], clock=lambda: now, monotonic=lambda: monotonic)
        initial = build_status(collector, "detail")
        self.assertIsNone(initial["sections"]["bots"]["bt_updated_at"])
        collector.collect()
        now += 91
        monotonic += 5
        collector.collect()  # PM だけが次回取得に到達する。
        status = build_status(collector, "detail")
        self.assertEqual(status["sections"]["bots"]["generated_at_iso"], "2026-12-09T12:01:31+09:00")
        self.assertEqual(status["sections"]["bots"]["bt_updated_at"], STAMP)
        self.assertEqual({row["code"]: row["status"] for row in status["sources"]},
                         {"BT": "ok", "PM": "ok"})
        collector.collect(manual=True)
        recovered = build_status(collector, "detail")
        self.assertEqual(recovered["sections"]["bots"]["bt_updated_at"], "2026-12-09T12:01:31+09:00")
        self.assertEqual(next(row["status"] for row in recovered["sources"] if row["code"] == "BT"),
                         "ok")

    def test_bot_card_keys_distinguish_redacted_ids_across_ledger_changes(self):
        with patch("dev_dashboard.sources.bot_unit", side_effect=units):
            data = self.fetch()
        first, second = "abcdef123456", "abcdef654321"
        template = data["rows"][0]
        now = NOW
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)],
                              clock=lambda: now, monotonic=lambda: now)

        def cards(*ids):
            nonlocal now
            now += 60
            data["rows"] = [dict(template, id=ident) for ident in ids]
            collector.collect()
            return build_status(collector, "detail")["sections"]["bots"]["rows"]

        a, b = cards(first, second)
        self.assertEqual((a["id"], b["id"]), ("…", "…"))
        self.assertRegex(a["card_key"], r"^[0-9a-f]{12}$")
        self.assertRegex(b["card_key"], r"^[0-9a-f]{12}$")
        self.assertNotEqual(a["card_key"], b["card_key"])
        self.assertNotEqual(a["card_key"], sha256(first.encode("ascii")).hexdigest()[:12])
        self.assertEqual(cards(second), [b])
        self.assertEqual(cards(second, first), [b, a])

    def test_run_redaction_exception_only_preserves_allowed_results(self):
        fake_secret = "sk-" + "syntheticfixture" * 2
        for result, expected in (
            ("/fictional/run/result", "…"),
            (fake_secret, "[伏せ字]"),
            ("succeeded", "succeeded"),
        ):
            self.assertEqual(redact(dict(result=result, at="/fictional/run/date",
                                         exit_code=fake_secret)),
                             dict(result=expected, at="…", exit_code="[伏せ字]"))

    def test_pm_partial_data_and_unknown_fields(self):
        folder = self.management / "pm" / "DEMO-1"
        requests = folder / "escalations"
        requests.mkdir(parents=True)
        for name in ("open.md", "closed.md", "closed.reviewed"):
            (requests / name).touch()
        (folder / "STOP").touch()
        (self.management / "pm/invalid").mkdir()
        self.write(folder / "hub/counters.json", dict(date=datetime.fromtimestamp(NOW).date().isoformat(),
                                                      turns=0, requests=True, other="omit"))
        self.write(folder / "OWNER", dict(owner="do not display", expires_at=STAMP))
        config = self.root / "agent-hub/config/tasks/DEMO-1.conf"
        config.parent.mkdir(parents=True)
        config.write_text("max_daily_turns=5\nmax_daily_requests=unknown\nother=omit\n")
        pm = fetch_pm(self.management, clock=lambda: NOW)
        self.assertEqual(pm["rows"], [dict(id="DEMO-1", stopped=True, pending=1,
                                           observed_at=NOW, turns=0, requests=None, max_turns=5,
                                           max_requests=None, expires_at=NOW)])
        (folder / "OWNER").unlink()
        self.write(folder / "hub/counters.json", dict(date="2020-01-01", turns=1, requests=0))
        (self.management / "pm/OTHER").mkdir()
        rows = fetch_pm(self.management, clock=lambda: NOW)["rows"]
        self.assertIsNone(rows[0]["turns"])
        self.assertIsNone(rows[0]["expires_at"])
        self.assertIsNone(rows[1]["pending"])

    def test_stale_boundary_cache_actions_and_normal_count(self):
        with patch("dev_dashboard.sources.bot_unit", side_effect=units):
            bots = self.fetch()
        base = bots["rows"][0]
        for state in ("unavailable", "not_installed", "failed", "degraded", "disabled"):
            bots["rows"].append(dict(base, id="sample-" + state, state=state, interval=None))
        pm = dict(rows=[dict(id="DEMO-1", stopped=True, pending=3, observed_at=NOW,
                             turns=None, requests=None, max_turns=None, max_requests=None, expires_at=None)])
        now = NOW + 2100
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: bots),
                               Source("PM", "PM", 60, 5, lambda: pm)], clock=lambda: now)
        collector.collect()
        response = StatusResponse(collector)
        sections = json.loads(response.encode("detail", None))["sections"]
        self.assertEqual(sections["bots"]["normal"], 1)
        self.assertEqual(sections["bots"]["action_count"], 5)
        self.assertEqual({row["category"] for row in sections["action"]}, {"failed", "STOP", "未回答の上申"})
        self.assertEqual(next(row["state"] for row in sections["bots"]["rows"]
                              if row["id"] == "pm-bot"), "paused")
        deadline = math.nextafter(now, math.inf)
        self.assertEqual(status_valid_until(now, collector.snapshot()[1]), deadline)
        now = deadline
        sections = json.loads(response.encode("detail", None))["sections"]
        self.assertEqual(sections["bots"]["rows"][0]["state"], "stale")
        self.assertEqual(sections["bots"]["normal"], 0)
        self.assertEqual(sections["bots"]["action_count"], 6)
        self.assertNotIn("/private", json.dumps(sections))

    def test_status_observation_also_expires_without_a_last_job(self):
        self.write(self.status, dict(schema="bot-status/1", bot="sample", state="idle", observed_at=STAMP))
        data = self.fetch()
        now = NOW + 2100
        collector = Collector([Source("BT", "Bot", 60, 5, lambda: data)], clock=lambda: now)
        collector.collect()
        self.assertEqual(build_status(collector, "detail")["sections"]["bots"]["normal"], 1)
        now += 1
        bots = build_status(collector, "detail")["sections"]["bots"]
        self.assertEqual((bots["rows"][0]["state"], bots["normal"]), ("stale", 0))
        self.run.assert_not_called()

    def test_unavailable_systemd_does_not_hide_other_rows(self):
        for error in (subprocess.TimeoutExpired("systemctl", 10), ValueError()):
            with patch("dev_dashboard.sources.bot_unit", side_effect=error):
                rows = self.fetch()["rows"]
            self.assertEqual(rows[0]["state"], "unavailable")
            self.assertEqual(rows[1]["state"], "out_of_scope")
