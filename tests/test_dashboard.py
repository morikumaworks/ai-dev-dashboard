import contextlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dev_dashboard.__main__ import main
from dev_dashboard.claude import MISSING_NOTE, USAGE_MISSING
from dev_dashboard.collector import Collector
from dev_dashboard.rules import GROUPS, SECTIONS, build_status, omit_response_urls, project_group, redact
from dev_dashboard.server import FILES, HEADERS, STATIC, Handler, Server, StatusResponse, encode_status
from dev_dashboard.sources import (
    BOARD_LIMIT, UPDATE_TAIL_LIMIT, JST, Board, FetchError, Runs, Source, fetch_updates, make_sources, parse_board,
    parse_quota, parse_usage, tail_lines,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = datetime(2026, 12, 2, 12).timestamp()
TODAY = "20261202"
WARNINGS = "codex-status: token usage unknown (example)\nother diagnostic\n"
TOKEN = "gh" + "p_" + "a" * 36


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def run_command(args, **kwargs):
    if args[1] == "--quota":
        return subprocess.CompletedProcess(args, 0, fixture("quota.json"), "")
    if args[1] == "--usage":
        return subprocess.CompletedProcess(args, 0, fixture("usage.txt"), WARNINGS)
    if args[1:3] == ["api", "graphql"]:
        raise subprocess.CalledProcessError(1, args)
    raise AssertionError("unexpected command")


def set_mtime(path, seconds):
    os.utime(path, (seconds, seconds))


def make_collector():
    return Collector(make_sources(FIXTURES / "board.md", FIXTURES / "updates", FIXTURES,
                                  FIXTURES / "missing-state", gh=FIXTURES / "missing-gh"),
                     clock=lambda: NOW)


class SourcesTest(unittest.TestCase):
    def test_board_sections_and_partial_failures(self):
        content = fixture("board.md")
        board = parse_board(content, NOW)
        self.assertEqual(board["errors"], {})
        self.assertEqual(board["tasks"][0]["title"], "例題 TOKEN_MARKER")
        self.assertEqual(board["waiting"][0], {"id": "FX1", "text": "開始を判断"})
        self.assertEqual([row["number"] for row in board["priorities"]], ["1", "3"])
        self.assertTrue(board["last_updated"].startswith("2026-12-02"))
        self.assertEqual(board["mtime"], int(NOW))
        changes = (
            ("1", "| ID |", "| 不明 |", "waiting"),
            ("2", "- FX1：開始を判断", "- 書式違反", "tasks"),
            ("5", "| # | 候補 | 扱い |", "| 不明 |", "tasks"),
        )
        for section, old, new, intact in changes:
            with self.subTest(section=section):
                broken = parse_board(content.replace(old, new), NOW)
                self.assertEqual(broken["errors"], {section: "PARSE_FAILED"})
                self.assertEqual(broken[intact], board[intact])
        broken = parse_board(content.replace("| FX1 |", "FX1 |"), NOW)
        self.assertEqual(broken["errors"], {"1": "PARSE_FAILED"})
        self.assertEqual(len(broken["tasks"]), len(board["tasks"]) - 1)

    def test_board_accepts_all_observed_id_shapes(self):
        ids = ("移行（T01〜T26）", "BT1/BT2", "CUM-provider", "環境整理", "FX1/FX2", "INFU")
        content = fixture("board.md")
        header, rest = content.split("| FX1 |", 1)
        _, suffix = rest.split("\n\n## 2.", 1)
        rows = "".join(f"| {ident} | 合成 | 未着手 | — | — |\n" for ident in ids)
        board = parse_board(header + rows + "\n## 2." + suffix, NOW)
        self.assertEqual(board["errors"], {})
        self.assertEqual(tuple(row["id"] for row in board["tasks"]), ids)

    def test_input_limits_and_previous_value(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as root:
            board_path = Path(root) / "board.md"
            board_input = fixture("board.md").encode()
            board_path.write_bytes(board_input.ljust(BOARD_LIMIT, b" "))
            board = Board(board_path)
            clock = Mock(return_value=0)
            collector = Collector([Source("B", "例", 30, 5, board.fetch)], monotonic=clock)
            collector.collect()
            original = collector.snapshot()[1][0][1].value
            self.assertTrue(original["tasks"])
            with board_path.open("ab") as stream:
                stream.write(b" ")
            clock.return_value = 5
            collector.collect(manual=True)
            state = collector.snapshot()[1][0][1]
            self.assertEqual((state.status, state.reason), ("stale", "INPUT_TOO_LARGE"))
            self.assertIs(state.value, original)

            update = Path(root) / "FX1.md"
            update.write_bytes(b"x" * UPDATE_TAIL_LIMIT)
            self.assertEqual(len(tail_lines(update, 20)[0]), UPDATE_TAIL_LIMIT)
            with update.open("ab") as stream:
                stream.write(b"y")
            with self.assertRaisesRegex(FetchError, "^INPUT_TOO_LARGE$"):
                tail_lines(update, 20)
            with update.open("ab") as stream:
                stream.write(b"\n" + b"complete\n" * 20)
            self.assertEqual(tail_lines(update, 20), ["complete"] * 20)

    def test_two_codex_homes_share_normalized_run_and_command_paths(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as root:
            for ident in ("EXAMPLE1", "EXAMPLE2"):
                home = Path(root) / ident
                (home / "lib").mkdir(parents=True)
                (home / "lib/status.py").write_text(
                    "def state(meta): return 'interrupted'\n", encoding="utf-8")
                (home / "runs" / ident).mkdir(parents=True)
                (home / "runs" / ident / "meta.txt").write_text(f"task={ident}\n", encoding="utf-8")
                sources = {source.code: source for source in make_sources(
                    FIXTURES / "board.md", FIXTURES / "updates", home / "lib/..")}
                self.assertEqual(sources["X"].fetch()["records"][0]["task"], ident)
                with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command) as run:
                    sources["Q1"].fetch()
                    sources["Q2"].fetch()
                for call in run.call_args_list:
                    self.assertEqual(call.kwargs["env"]["CODEX_RUN_HOME"], str(home))
                    self.assertEqual(Path(call.args[0][0]).parent.parent, home)

    def test_board_cache_uses_stat(self):
        source = Board(FIXTURES / "board.md")
        with patch("dev_dashboard.sources.parse_board", wraps=parse_board) as parse:
            self.assertIs(source.fetch(), source.fetch())
            self.assertEqual(parse.call_count, 1)

    def test_updates_use_whole_seconds_and_read_only_newer_tails(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as root:
            directory = Path(root)
            board = directory / "board.md"
            shutil.copyfile(FIXTURES / "board.md", board)
            updates = directory / "updates"
            shutil.copytree(FIXTURES / "updates", updates)
            newer, equal = updates / "FX1.md", updates / "CRV1.md"
            newer.write_text("状態：古すぎる\n" + "空行扱いの本文\n" * 20
                             + fixture("updates/FX1.md"), encoding="utf-8")
            set_mtime(board, NOW + 0.1)
            set_mtime(equal, NOW + 0.9)
            set_mtime(newer, NOW + 1)
            with patch("dev_dashboard.sources.tail_lines",
                       wraps=tail_lines) as tail:
                data = fetch_updates(updates, board)
            tail.assert_called_once_with(newer, 20)
            self.assertEqual(data["FX1"], dict(mtime=int(NOW + 1), newer=True, status="状態：最後の記録"))
            self.assertEqual(data["CRV1"], dict(mtime=int(NOW), newer=False, status=None))

    def test_quota_and_usage_filters(self):
        quota = parse_quota(fixture("quota.json"))
        self.assertEqual(set(quota), {
            "fetchedAt", "primary", "secondary", "rateLimitReachedTypePresent",
            "spendControlReached", "ordinaryUsageAllowed", "planType",
        })
        self.assertEqual(set(quota["primary"]), {"usedPercent", "windowDurationMins", "resetsAt"})
        self.assertEqual(quota["primary"]["resetsAt"], "1970-01-01T10:00:00+09:00")
        self.assertNotIn("private-example", json.dumps(quota))
        usage = parse_usage(fixture("usage.txt"), WARNINGS)
        self.assertEqual(usage["total_runs"], 6)
        self.assertEqual(usage["frames"][1]["expired"], 1)
        self.assertEqual(usage["unknown_token_warnings"], 1)
        self.assertNotIn("private-example", json.dumps(usage))

    def test_subprocess_allowlist_and_claude_not_recorded(self):
        collector = make_collector()
        with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command) as run:
            collector.collect()
            collector.collect()
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args_list[-1].args[0][:4],
                         [str(FIXTURES / "missing-gh"), "api", "graphql", "-f"])
        for call, option in zip(run.call_args_list, ("--quota", "--usage")):
            self.assertEqual(call.args, ([str(FIXTURES / "bin/codex-status"), option],))
            self.assertFalse(call.kwargs["shell"])
            self.assertEqual(call.kwargs["timeout"], 45 if option == "--usage" else 20)
            self.assertEqual(call.kwargs["env"].keys(), {"PATH", "HOME", "LANG", "CODEX_RUN_HOME"})
            self.assertEqual(call.kwargs["env"]["CODEX_RUN_HOME"], str(FIXTURES))
        status = build_status(collector, "summary")
        for row in status["sources"][-2:]:
            self.assertEqual(row["status"], "unavailable")
            self.assertEqual(row["reason"], "NOT_RECORDED")
            self.assertIsNotNone(row["next_at"])
            self.assertEqual(row["note"], USAGE_MISSING if row["code"] == "C" else MISSING_NOTE)

    def test_runs_selection_classification_and_exposure(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as root:
            home = Path(root)
            runs_dir = home / "runs"
            runs_dir.mkdir()
            (home / "lib").mkdir()
            (home / "lib/status.py").touch()

            def add_run(ident, date, state, age, started=3600, exit_code=None, rank=0):
                run = runs_dir / f"{ident}-{date}-120000-ABCDEFGH"
                run.mkdir()
                meta = fixture("meta.txt") + (
                    f"\ntask={ident}\nresult={state}\nframe={TOKEN}\n"
                    f"start={datetime.fromtimestamp(NOW - started).isoformat()}\n"
                )
                if exit_code is not None:
                    meta += f"exit={exit_code}\n"
                (run / "meta.txt").write_text(meta, encoding="utf-8")
                # 禁止ファイルはディレクトリにして、開けば例外になるようにする。
                for name in ("last.md", "prompt.md", "stderr.log"):
                    (run / name).mkdir()
                (run / "events.jsonl").touch()
                set_mtime(run / "events.jsonl", NOW - age)
                set_mtime(run, NOW + rank)

            add_run("ACTIVE", TODAY, "running", 1800)
            add_run("LONG", TODAY, "running", 1, 7201)
            add_run("STUCK", TODAY, "running", 1801)
            add_run("EXACT2H", TODAY, "running", 1, 7200)
            add_run("BROKEN", TODAY, "completed", 80, exit_code="bad")
            add_run("PASTBROKEN", "20261201", "completed", 80, exit_code="bad")
            add_run("FAILED", TODAY, "completed", 80, exit_code=3)
            add_run("RECENT", "20261201", "interrupted", 20, rank=5)
            add_run("TOOOLD", "20261130", "interrupted", 20, rank=-90)
            add_run("OLDTODAY", TODAY, "completed", 50, exit_code=0, rank=-100)
            for index in range(50):
                add_run(f"OLDER{index}", "20261201", "completed", 50, exit_code=0, rank=1)

            board_fixture = parse_board(fixture("board.md").replace(
                "TOKEN_MARKER", TOKEN + " /synthetic/runs/example/last.md "
                "aaaaaaaaaabbbbbbbbbbccccccccccdddddddddd " + "長" * 200
            ), NOW)

            fake_module = SimpleNamespace(state=lambda meta: meta["result"],
                                          __file__=str(home / "lib/status.py"))
            open_path = Path.open

            def checked_open(path, *args, **kwargs):
                if path.name in ("last.md", "prompt.md", "stderr.log", "events.jsonl"):
                    raise AssertionError("unexpected content access")
                return open_path(path, *args, **kwargs)

            with patch.object(Path, "open", checked_open), \
                    patch("dev_dashboard.sources.datetime", wraps=datetime) as time_mock:
                time_mock.now.return_value = datetime.fromtimestamp(NOW)
                with patch("dev_dashboard.sources.importlib.import_module", return_value=fake_module) as load:
                    run_data = Runs(home).fetch()
            records = run_data["records"]
            load.assert_called_once_with("status")
            self.assertIn("TOOOLD", {record["task"] for record in records})
            self.assertEqual(run_data["parse_failures"], 2)
            self.assertNotIn("PASTBROKEN", {record["task"] for record in records})
            self.assertIn("OLDTODAY", {record["task"] for record in records})
            self.assertEqual({row["task"] for row in records if row["selection_date"] == TODAY},
                             {"ACTIVE", "LONG", "STUCK", "EXACT2H", "FAILED", "OLDTODAY"})
            sources = [
                Source("B", "例", 30, 5, lambda: board_fixture) if source.code == "B" else
                Source("X", "実行", 30, 5, lambda: run_data) if source.code == "X" else source
                for source in make_collector().sources
            ]
            collector = Collector(sources, clock=lambda: NOW)
            with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command):
                collector.collect()
            status = build_status(collector, "detail")
            running = {entry["task"]: entry["category"] for entry in status["sections"]["running"]
                       if entry["source"] == "X"}
            self.assertEqual(running, {
                "ACTIVE": "停滞の疑い", "EXACT2H": "実行中", "LONG": "長時間実行", "STUCK": "停滞の疑い",
                "RECENT": "中断", "TOOOLD": "中断", "FAILED": "異常終了",
            })
            encoded = json.dumps(status, ensure_ascii=False)
            for private in (TOKEN, "aaaaaaaaaabbbbbbbbbbccccccccccdddddddddd",
                            "/synthetic", "last_message_path", "head_before", "private-example",
                            "ABCDEFGH", '"pid"', '"birth"', '"repo"', '"branch"'):
                self.assertNotIn(private, encoded)
            self.assertIn("[伏せ字]", encoded)
            title = status["sections"]["next"][0]["title"]
            self.assertEqual(len(title), 120)
            self.assertIn("…", title)
            self.assertTrue(any(row.get("parse_failures") == 2 for row in status["sections"]["freshness"]))

    def test_status_import_failure_is_fixed_code(self):
        with self.assertRaisesRegex(FetchError, "^IMPORT_FAILED$"):
            Runs(FIXTURES).fetch()


class CollectorTest(unittest.TestCase):
    def status_with(self, **values):
        if "X" in values:
            values["X"] = {"records": values["X"]}
        sources = [
            Source(source.code, source.name, 30, 5, lambda code=source.code: values[code])
            if source.code in values else source
            for source in make_collector().sources
        ]
        collector = Collector(sources, clock=lambda: NOW)
        with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command):
            collector.collect()
        return build_status(collector, "detail")

    def test_codex_action_items_also_appear_in_stalls(self):
        records = [
            dict(task=state, frame=None, **{"class": None}, state=state, start=None, end=None,
                 exit=None, result=None, log_mtime=NOW - age, selection_date=None)
            for state, age in (("interrupted", 0), ("error", 0), ("running", 1801))
        ]
        sections = self.status_with(X=records)["sections"]
        categories = {"中断", "異常終了", "停滞の疑い"}
        for key in ("action", "stalls"):
            self.assertEqual({row["category"] for row in sections[key] if row["source"] == "X"},
                             categories)

    def test_safety_warnings_are_distinct_dated_and_allowlisted(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as root:
            home = Path(root)
            (home / "runs").mkdir()

            def add_run(task, date, finish, result, exit_code, extra=""):
                run = home / "runs" / f"{task}-{date}"
                run.mkdir()
                (run / "meta.txt").write_text(
                    f"task={task}\nframe=demo\nend={finish}\nresult={result}\nexit={exit_code}\n" + extra,
                    encoding="utf-8")

            add_run("POLICY", TODAY, "2026-12-02T11:00:00+09:00", "policy_violation", 0,
                    "undeclared_changes=15\nverification_failed=1\ngithub_request=rejected\n")
            add_run("COMPLETED", TODAY, "2026-12-02T10:00:00+09:00", "completed", 0,
                    "secret_pattern_hits=1\nsecret_pattern_text=private-sample\n"
                    "secret_pattern_path=private-location\npid=12345\ncommit_oid=private-oid\n")
            add_run("FAILED", TODAY, "2026-12-02T09:00:00+09:00", "error", 1)
            for index in reversed(range(21)):
                add_run(f"PAST{index}", "20261201", f"2026-12-01T{index:02}:00:00+09:00",
                        "completed" if index == 19 else "policy_violation", 0,
                        "secret_pattern_hits=2\n" if index == 19 else "commit_request=rejected\n")

            def state(meta):
                self.assertFalse({"secret_pattern_text", "secret_pattern_path", "commit_oid"} & meta.keys())
                return meta["result"]

            runs = Runs(home)
            runs.status = SimpleNamespace(state=state)
            with patch("dev_dashboard.sources.datetime", wraps=datetime) as time_mock:
                time_mock.now.return_value = datetime.fromtimestamp(NOW)
                records = runs.fetch()["records"]
            status = self.status_with(X=records)
            sections = status["sections"]
            warnings = sections["safety_warnings"]
            self.assertEqual(warnings["total"], 23)
            self.assertEqual(len(warnings["rows"]), 23)
            policy, completed, past = warnings["rows"][:3]
            self.assertEqual([row["task"] for row in warnings["rows"]],
                             ["POLICY", "COMPLETED"] + [f"PAST{i}" for i in range(20, -1, -1)])
            self.assertEqual(policy["reasons"], ["宣言外の変更 15件", "検証の失敗", "要求の拒否"])
            self.assertEqual(completed["reasons"], ["秘密らしい文字列 1件"])
            self.assertEqual(past["reasons"], ["要求の拒否"])
            self.assertEqual(warnings["rows"][3]["reasons"], ["秘密らしい文字列 2件"])
            self.assertEqual(set(policy), {"source", "certainty", "category", "reasons",
                                           "task", "frame", "start", "end"})
            action = [row for row in sections["action"] if row["source"] == "X"]
            self.assertCountEqual([(row["task"], row["category"]) for row in action],
                                  [("POLICY", "安全上の警告"), ("COMPLETED", "安全上の警告"),
                                   ("FAILED", "異常終了")])
            self.assertEqual([row["task"] for row in sections["stalls"] if row["source"] == "X"], ["FAILED"])
            encoded = json.dumps(status, ensure_ascii=False)
            for private in ("private-sample", "private-location", "private-oid", '"pid"', str(home)):
                self.assertNotIn(private, encoded)

    def test_safety_history_keeps_newest_100_of_500_and_measures_response(self):
        records = [
            dict(task=f"SW{index:03}", frame="demo", state="completed",
                 start=None, end=None, exit=0, log_mtime=None, selection_date=None,
                 meta_mtime=NOW - 86400 + index, policy_violation=True,
                 undeclared_changes=3, secret_pattern_hits=2 if index % 2 else 0)
            for index in range(500)
        ]
        status = self.status_with(X=records)
        body = encode_status(status)
        warnings = json.loads(body)["sections"]["safety_warnings"]
        self.assertEqual(warnings["total"], 500)
        self.assertEqual(warnings["counts"], {"宣言外の変更": 500, "秘密らしい文字列": 250})
        self.assertEqual([row["task"] for row in warnings["rows"]],
                         [f"SW{index:03}" for index in range(499, 399, -1)])
        self.assertNotIn(b"SW399", body)
        baseline = encode_status(dict(status, sections=dict(status["sections"], safety_warnings={
            **warnings,
            "rows": [
                dict(warnings["rows"][1 - index % 2], task=f"SW{index:03}")
                for index in range(499, -1, -1)
            ],
        })))
        self.assertLess(len(body), len(baseline) / 3)
        print(f"警告500件の詳細API応答: {len(body):,} bytes（全500行を含む場合 {len(baseline):,} bytes）")

    def test_safety_warning_uses_finish_date_across_midnight(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as directory:
            home = Path(directory)
            run = home / "runs" / "OVERNIGHT-20261201"
            run.mkdir(parents=True)
            (run / "meta.txt").write_text(
                "task=OVERNIGHT\nframe=demo\nstart=2026-12-01T23:59:00+09:00\n"
                "end=2026-12-02T00:01:00+09:00\nresult=policy_violation\nexit=0\n")
            runs = Runs(home)
            runs.status = SimpleNamespace(state=lambda meta: meta["result"])
            with patch("dev_dashboard.sources.datetime", wraps=datetime) as time_mock:
                time_mock.now.return_value = datetime.fromtimestamp(NOW)
                records = runs.fetch()["records"]
            sections = self.status_with(X=records)["sections"]
            self.assertEqual([row["task"] for row in sections["action"] if row["source"] == "X"],
                             ["OVERNIGHT"])
            self.assertFalse(any(row["source"] == "X" for row in sections["today"]))

    def test_project_group_uses_longest_matching_prefix(self):
        self.assertEqual(project_group("INFU"), "インフラ・基盤")
        with patch.dict(GROUPS, {"例": ("INFU",)}):
            self.assertEqual(project_group("INFUX"), "例")

    def test_next_excludes_completed_tasks_with_next_steps(self):
        board = parse_board(fixture("board.md"), NOW)
        board["tasks"] = [
            dict(id=f"FX{index}", title="例", status=status, next_step="確認")
            for index, status in enumerate(("完了", "終了済み", "確定", "作業中"))
        ]
        rows = self.status_with(B=board, X=[])["sections"]["next"]
        self.assertEqual([row["id"] for row in rows if "id" in row], ["FX3"])
        self.assertEqual([row["title"] for row in rows if "treatment" in row], ["例題A", "例題C"])

    def test_priority_candidates_use_adopted_board_status(self):
        content = fixture("board.md").replace(
            "| FX1 |", "| VR4 |"
        ).replace(
            "| 1 | 例題A | **優先**。補足あり |",
            "| 1 | 注記VR4の対応 | **優先** |\n"
            "| 4 | MR1 の対応 | **優先** |\n"
            "| 5 | RD1 の対応 | **優先** |\n"
            "| 6 | OP1 の対応 | **優先** |\n"
            "| 7 | VR40 の対応 | **優先** |\n"
            "| 8 | 対応 | **優先**。VR4 |\n"
            "| 9 | CRV1 の対応 | **優先** |"
        )
        board = parse_board(content, NOW - 1)
        updates = {"VR4": dict(mtime=NOW, status="状態：確定")}
        rows = self.status_with(B=board, U=updates, X=[])["sections"]["next"]
        self.assertEqual([row["title"] for row in rows if "treatment" in row],
                         ["VR40 の対応", "CRV1 の対応", "例題C"])

    def test_display_times_are_jst_and_nanoseconds_are_not_redacted(self):
        stamp = "2026-12-02T11:35:45,123456789+09:00"
        record = dict(task="FX1", frame=None, **{"class": None}, state="running",
                      start=stamp, end="2026-12-02T02:35:45Z", exit=None, result=None,
                      log_mtime=NOW, selection_date=None)
        status = self.status_with(X=[record])
        run = status["sections"]["running"][0]
        self.assertEqual((run["start"], run["end"]), ("12-02 11:35", "12-02 11:35"))
        self.assertEqual(status["generated_at"], datetime.fromtimestamp(NOW, JST).strftime("%m-%d %H:%M"))
        self.assertEqual(status["sources"][0]["last_success"], status["generated_at"])
        self.assertEqual(status["sections"]["usage"][0]["data"]["primary"]["resetsAt"], "01-01 10:00")

    def test_failure_cache_age_and_manual_refresh(self):
        clock = Mock(return_value=100)
        fetch = Mock(side_effect=[{"test": True}, OSError("raw")])
        source = Source("B", "Board", 30, 5, fetch)
        collector = Collector([source], clock=clock, monotonic=clock)
        collector.collect()
        self.assertEqual(collector.snapshot()[1][0][1].status, "ok")
        clock.return_value = 104.2
        result = collector.collect(manual=True)["B"]
        self.assertEqual(result["retry_after_seconds"], 1)
        self.assertEqual(fetch.call_count, 1)
        clock.return_value = 105
        self.assertEqual(collector.collect(manual=True)["B"]["status"], "executed")
        state = collector.snapshot()[1][0][1]
        self.assertEqual((state.status, state.reason, state.value, state.next_at),
                         ("stale", "READ_FAILED", {"test": True}, 135))
        self.assertEqual((state.attempted, state.succeeded), (105, 100))
        self.assertIn("古い", state.describe(source, 105)["note"])

        empty = Collector([source], clock=clock, monotonic=clock)
        fetch.side_effect = ValueError("raw")
        empty.collect()
        state = empty.snapshot()[1][0][1]
        self.assertEqual((state.status, state.reason, state.value), ("error", "PARSE_FAILED", None))

        fetch.side_effect = None
        fresh = Collector([source], clock=clock, monotonic=clock)
        fresh.collect()
        state = fresh.snapshot()[1][0][1]
        self.assertEqual(state.describe(source, 195)["status"], "ok")
        self.assertEqual(state.describe(source, 195.1)["reason"], "STALE_AGE")

    def test_manual_refresh_returns_cache_during_fetch_and_uses_request_time(self):
        wall = Mock(return_value=100)
        monotonic = Mock(return_value=0)
        entered, release = threading.Event(), threading.Event()
        old = {"old": True}

        def slow():
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            return {"new": True}

        first = Mock(return_value=old)
        second = Mock(return_value={})

        collector = Collector([Source("A", "例", 30, 1, first),
                               Source("B", "例", 30, 5, second)], wall, monotonic)
        collector.collect()
        first.side_effect = slow
        monotonic.return_value = 2
        result = {}
        worker = threading.Thread(target=lambda: result.update(collector.collect(manual=True)))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            monotonic.return_value = 10
            self.assertEqual(collector.collect(manual=True)["A"]["status"], "in_progress")
            self.assertIs(collector.snapshot()[1][0][1].value, old)
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result["B"]["status"], "skipped")
        self.assertEqual((first.call_count, second.call_count), (2, 1))

    def test_wall_clock_corrections_and_command_timeout(self):
        wall = Mock(return_value=100)
        monotonic = Mock(return_value=50)
        quota = next(source for source in make_collector().sources if source.code == "Q1")
        collector = Collector([quota], wall, monotonic)
        timeout = subprocess.TimeoutExpired("synthetic-command", 20)
        with patch("dev_dashboard.sources.subprocess.run", side_effect=[run_command(
                ["example", "--quota"]), timeout]) as run:
            collector.collect()
            wall.return_value += 36000
            monotonic.return_value += 119
            collector.collect()
            self.assertEqual(collector.collect(manual=True)["Q1"]["retry_after_seconds"], 1)
            self.assertEqual(run.call_count, 1)
            wall.return_value -= 72000
            monotonic.return_value += 1
            self.assertEqual(collector.collect(manual=True)["Q1"]["status"], "executed")
        state = collector.snapshot()[1][0][1]
        self.assertEqual((state.status, state.reason), ("stale", "COMMAND_TIMEOUT"))
        self.assertIsNotNone(state.value)

    def test_adopted_state_and_three_day_boundary(self):
        board = parse_board(fixture("board.md"), NOW - 6 * 86400)
        entries = {
            "TEST1": "未着手", "TEST2": "承認待ち", "TEST3": "進行中",
            "TEST4": "進行中", "TEST5": "進行中", "TEST6": "未着手（明示指示待ち）",
            "TEST7": "進行中",
        }
        board["tasks"] = [dict(id=ident, title="例", status=status, next_step="確認")
                          for ident, status in entries.items()]
        board["waiting"] = [dict(id="TEST2", text="開始の相談"), dict(id="TEST2", text="重複"),
                            dict(id="TEST8", text="完了（例）"), dict(id="TEST9", text="確定（例）")]
        updates = {
            "TEST1": dict(mtime=NOW, status="状態：完了"),
            "TEST2": dict(mtime=board["mtime"] + 0.9, status="状態：完了"),
            "TEST3": dict(mtime=NOW - 3 * 86400, status="状態：進行中"),
            "TEST4": dict(mtime=NOW - 3 * 86400 + 1, status="状態：進行中"),
            "TEST5": dict(mtime=NOW - 3 * 86400, status="状態：進行中"),
            "TEST7": dict(mtime=NOW, status="状態：承認待ち"),
        }
        record = dict(task="TEST5-W1", frame=None, **{"class": None}, state="running",
                      start=None, end=None, exit=None, result=None, log_mtime=NOW, selection_date=None)
        sections = self.status_with(B=board, U=updates, X=[record])["sections"]
        self.assertEqual([(row["id"], row["category"]) for row in sections["action"]],
                         [("TEST2", "判断待ち（開始）"), ("TEST7", "判断待ち"), ("TEST3", "停滞の疑い")])
        self.assertEqual([row["id"] for row in sections["stalls"]], ["TEST3"])
        self.assertEqual([row["id"] for row in sections["next"] if "id" in row],
                         ["TEST2", "TEST3", "TEST4", "TEST5", "TEST7"])
        self.assertEqual(sections["today"][0]["id"], "TEST1")
        projects = {row["id"]: row for row in sections["projects"]}
        self.assertEqual(projects["TEST1"]["category"], "完了")
        self.assertEqual(projects["TEST2"]["category"], "待ち")
        self.assertEqual(projects["TEST6"]["category"], "意図的な保留")
        self.assertTrue(all(len(row["mtime"].rsplit(" ", 1)[-1]) == 8
                            for row in sections["freshness"] if "mtime" in row))

    def test_board_and_update_prose_are_sanitized_and_bounded(self):
        text = ("pid=43210 account=example@example.invalid key=mockvalue "
                "https://example.invalid?name=[synthetic]&abc=yes "
                "plans/example.md abcdef1234567 12:30:45.123456789 ")
        board = parse_board(fixture("board.md").replace("（試験用）", text)
                            .replace("TOKEN_MARKER", text + "長" * 200)
                            .replace("確認する", text + "長" * 200)
                            .replace("開始を判断", "開始を判断 " + text + "長" * 200), NOW - 1)
        updates = {"FX1": dict(mtime=NOW, status="状態：進行中 " + text + "長" * 200)}
        sections = self.status_with(B=board, U=updates, X=[])["sections"]
        row = sections["next"][0]
        self.assertEqual(tuple(len(row[key]) for key in ("title", "status", "next_step")), (120, 120, 160))
        self.assertEqual(len(sections["action"][0]["text"]), 160)
        encoded = json.dumps(sections, ensure_ascii=False)
        for value in ("43210", "example@example.invalid", "mockvalue", "synthetic", "abc=yes",
                      "example.md", "abcdef1234567", "123456789"):
            self.assertNotIn(value, encoded)
        self.assertIn("plans/…", encoded)
        self.assertIn("（URL省略）", encoded)
        self.assertNotIn("example.invalid", encoded)
        self.assertIn("12:30:45…", encoded)
        self.assertEqual(next(row["last_updated"] for row in sections["freshness"]
                              if "last_updated" in row), "2026-12-02 12:00:00")

    def test_secret_assignments_adjacent_to_japanese_are_redacted(self):
        board = parse_board(fixture("board.md").replace(
            "TOKEN_MARKER", "注記token=demo-token 値：password: demo-password"
        ), NOW)
        title = self.status_with(B=board, X=[])["sections"]["next"][0]["title"]
        self.assertEqual(title, "例題 注記[伏せ字] 値：[伏せ字]")

    def test_urls_are_omitted_at_ascii_boundaries(self):
        omitted = "（URL省略）"
        for source, expected in (
            ("https://ex.invalid/runs/DEMO/last.md?check=1#frag", omitted),
            ("https://ex.invalid/a'b/runs/x?token=1", omitted),
            ('"https://ex.invalid/p"', '"' + omitted),
            ("'https://ex.invalid/p'", "'" + omitted),
            ("(https://ex.invalid/p)", "(" + omitted),
            # 空白のない全角の閉じ括弧・日本語も URL と一緒に省く。
            ("（https://ex.invalid/p）", "（" + omitted),
            ("<https://ex.invalid/p>", "<" + omitted),
            ("[x](https://ex.invalid/p)", "[x](" + omitted),
            ("https://ex.invalid/%E3%81%82/runs/a", omitted),
            ("https://user:pass@ex.invalid:8443/p", omitted),
            ("http://[::1]/runs/(demo)/last.md#private", omitted),
            ("www.ex.invalid/runs/a", omitted),
            ("参照https://ex.invalid/pです。", "参照" + omitted),
            ("、https://ex.invalid/p。", "、" + omitted),
            ("HTTP://EX.INVALID/P　ftp:// file:///home/x/runs/a",
             f"{omitted}　{omitted} {omitted}"),
        ):
            with self.subTest(source=source):
                self.assertEqual(redact(source), expected)

    def test_urls_with_unicode_and_bare_domain_paths_are_omitted_to_whitespace(self):
        for url in (
            "https://ex.invalid/p?a=日本&b=SEC",
            "https://例え.jp/p",
            "https://ex/日本/runs/a?token=x",
            "ｈｔｔｐｓ：／／ex.invalid/p?x=SEC",
            "ex.invalid/runs/a/last.md?x=SEC",
        ):
            with self.subTest(url=url):
                for omit in (redact, omit_response_urls):
                    self.assertEqual(omit(url), "（URL省略）")
                    self.assertEqual(omit(f"{url}　次の文"), "（URL省略）　次の文")

    def test_schemeless_idn_and_relative_path_url_boundaries(self):
        for omit in (redact, omit_response_urls):
            self.assertEqual(omit("例え.jp/p、a=DEMO 次"), "（URL省略） 次")
        for suffix in ("md", "py", "txt", "json", "sh"):
            path = f"../docs/report.{suffix}/child"
            self.assertEqual(omit_response_urls(path), path)
            self.assertEqual(redact(path), "…")
            self.assertEqual(omit_response_urls(f"report.{suffix}/child"), f"report.{suffix}/child")

    def test_www_urls_are_omitted_in_text_and_response(self):
        for url, prefix in (
            ("www.example.com?a=DEMO", ""),
            ("www.example.com:8443/p?a=DEMO", ""),
            ("WWW.EX.INVALID/runs/a", ""),
            ("(www.ex.invalid/p)", "("),
        ):
            with self.subTest(url=url):
                for omit in (redact, omit_response_urls):
                    self.assertEqual(omit(f"{url} 次の文"), f"{prefix}（URL省略） 次の文")

    def test_url_omission_preserves_non_url_display_text(self):
        value = "確認 12:34 a:b PR #29 §2 plans/… FX1 2026-12-02。 v1.2 例.txt 日本語の文。"
        self.assertEqual(redact(value), value)
        self.assertEqual(omit_response_urls(value), value)

    def test_board_and_update_emphasis_markers_are_removed(self):
        board = parse_board(fixture("board.md").replace("TOKEN_MARKER", "前**後"), NOW - 1)
        updates = {"FX1": dict(mtime=NOW, status="**状態：** **実施中** 前**後")}
        sections = self.status_with(B=board, U=updates, X=[])["sections"]
        row = sections["next"][0]
        self.assertEqual(row["title"], "例題 前後")
        self.assertEqual(row["status"], "実施中 前後")
        self.assertIn({"id": "FX1", "category": "進行中", "group": project_group("FX1")},
                      sections["projects"])

    def test_status_omits_fields_unused_by_the_dashboard(self):
        board = parse_board(fixture("board.md"), NOW)
        record = dict(task="FX1", frame=None, **{"class": "private-example"}, state="running",
                      start=datetime.fromtimestamp(NOW - 42, timezone.utc).isoformat(),
                      end=None, exit=None, result="private-example", log_mtime=NOW, selection_date=None,
                      pid=12345, path="/private/example", oid="aabbccddeeff0011")
        status = self.status_with(B=board, X=[record])
        self.assertEqual(set(status), {"generated_at", "sources", "sections"})
        self.assertTrue(all("note" not in row for row in status["sources"]
                            if row["reason"] != "NOT_RECORDED"))
        sections = status["sections"]
        self.assertEqual(set(sections["running"][0]),
                         {"source", "certainty", "task", "frame", "state", "start", "end",
                          "category", "log_age_seconds", "elapsed_seconds"})
        self.assertEqual(sections["running"][0]["elapsed_seconds"], 42)
        encoded = json.dumps(status)
        for private in ('"pid"', "/private/example", "aabbccddeeff0011"):
            self.assertNotIn(private, encoded)
        self.assertEqual(set(sections["usage"][0]["data"]), {"primary", "secondary"})
        self.assertNotIn("runs", sections["usage"][1]["data"]["frames"][0])
        self.assertEqual(set(sections["projects"][1]), {"id", "category", "group"})
        self.assertEqual(sections["freshness"][0]["error_count"], 0)
        self.assertNotIn("errors", sections["freshness"][0])

    def test_modes_board_rules_and_today(self):
        sources = [
            source if source.code not in ("U", "X", "Q2") else {
                "U": Source("U", "更新", 60, 5, lambda: {
                    "FX1": dict(mtime=NOW - 3 * 86400, newer=False, status=None)}),
                "X": Source("X", "実行", 30, 5, dict),
                "Q2": Source("Q2", "委譲枠", 300, 60, lambda: dict(
                    parse_usage(fixture("usage.txt"), WARNINGS), date="2026-12-02")),
            }[source.code] for source in make_collector().sources
        ]
        collector = Collector(sources, clock=lambda: NOW)
        with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command):
            collector.collect()
        detail = build_status(collector, "detail")["sections"]
        self.assertEqual(tuple(detail), SECTIONS)
        self.assertEqual([row["category"] for row in detail["action"]], ["判断待ち（開始）", "判断待ち", "判断待ち", "判断待ち"])
        self.assertEqual([row["id"] for row in detail["projects"] if row["category"] == "補足"],
                         ["MR1"])
        self.assertEqual([row["id"] for row in detail["next"] if "id" in row],
                         ["FX1", "CRV1", "HB1", "BT1"])
        self.assertEqual(detail["deps"][0]["certainty"], "unavailable")
        self.assertEqual(detail["stalls"][0]["category"], "停滞の疑い")
        self.assertEqual(detail["today"][0]["id"], "MR1")
        self.assertEqual(detail["today"][-1]["total_runs"], 6)
        self.assertEqual(detail["today"][-1]["frames"][1]["runs"], 2)
        summary = build_status(collector, "summary")["sections"]
        self.assertEqual(tuple(summary), ("action", "running", "usage", "next", "freshness"))
        self.assertEqual(len(summary["next"]), 3)
        self.assertEqual(tuple(build_status(collector, "action")["sections"]), ("action",))

    def test_startup_and_snapshot_leave_copied_tree_unchanged(self):
        with tempfile.TemporaryDirectory(dir=FIXTURES) as root:
            directory = Path(root)
            for name in ("dev_dashboard", "recorders", "static"):
                shutil.copytree(STATIC.parent / name, directory / name,
                                ignore=shutil.ignore_patterns("__pycache__"))
            inputs = directory / "inputs"
            shutil.copytree(FIXTURES / "updates", inputs / "updates")
            (inputs / "runs").mkdir()
            (inputs / "lib").mkdir()
            shutil.copyfile(FIXTURES / "board.md", inputs / "board.md")
            (inputs / "lib/status.py").write_text(
                "def read_meta(run): return {}\ndef state(meta): return ''\n", encoding="utf-8")

            def tree():
                return {path.relative_to(directory): path.read_bytes() if path.is_file() else None
                        for path in directory.rglob("*")}

            args = ["--gh", "inputs/missing-gh", "--board", "inputs/board.md", "--updates", "inputs/updates",
                    "--codex-home", "inputs", "--state", "inputs/missing-state"]
            before = tree()
            # サーバーの起動経路を通し、通信はメモリ内の代役で置き換える。
            launch = (
                "import runpy, sys; from unittest.mock import patch; "
                "sys.argv[1:1] = ['serve']; "
                "patch('dev_dashboard.server.Server').start(); "
                "runpy.run_module('dev_dashboard', run_name='__main__')"
            )
            for command in (["-c", launch], ["-m", "dev_dashboard", "snapshot"]):
                reply = subprocess.run([sys.executable, "-B", *command, *args],
                                       cwd=directory, capture_output=True, timeout=10)
                self.assertEqual(reply.returncode, 0)
                self.assertEqual(tree(), before)

    def test_snapshot_cli(self):
        out = SimpleNamespace(buffer=io.BytesIO())
        with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command):
            with patch("sys.stdout", out):
                code = main(["snapshot", "--mode", "action", "--board", str(FIXTURES / "board.md"),
                             "--updates", str(FIXTURES / "updates"), "--codex-home", str(FIXTURES),
                             "--state", str(FIXTURES / "missing-state")])
        self.assertEqual(code, 0)
        status = json.loads(out.buffer.getvalue())
        self.assertEqual(tuple(status["sections"]), ("action",))


class HTTPTest(unittest.TestCase):
    def test_response_omits_urls_when_status_builder_is_bypassed(self):
        collector = Collector(make_collector().sources, clock=lambda: NOW)
        response = StatusResponse(collector)
        injected = {"rows": [{"https://ex.invalid/key": (
            "参照https://ex.invalid/a'b/runs/x?token=1#fragです。",
            "www.ex.invalid/p", "参照://ex.invalid/p。",
            "確認 12:34 a:b PR #29 §2 plans/…",
        )}]}
        with patch("dev_dashboard.server.build_status", return_value=injected):
            body = response.encode("summary", {"message": "file:///home/x/runs/a"})
        self.assertEqual(json.loads(body), {
            "rows": [{"（URL省略）": [
                # 空白のない日本語と句点も URL と一緒に省く。
                "参照（URL省略）", "（URL省略）", "参照（URL省略）",
                "確認 12:34 a:b PR #29 §2 plans/…",
            ]}],
            "refresh_result": {"message": "（URL省略）"},
        })
        self.assertNotIn(b"://", body)
        self.assertNotIn(b"www.", body)

    def test_connection_timeout_and_response_reuse(self):
        connection = Mock()
        handler = Handler.__new__(Handler)
        handler.request = connection
        handler.setup()
        connection.settimeout.assert_called_once_with(10)
        wall = Mock(return_value=NOW)
        collector = Collector(make_collector().sources, clock=wall)
        response = StatusResponse(collector)
        with patch("dev_dashboard.server.build_status", wraps=build_status) as build:
            self.assertIs(response.encode("summary", None), response.encode("summary", None))
            self.assertIn("refresh_result", json.loads(response.encode("summary", {"B": {}})))
            response.encode("action", None)
            self.assertEqual(build.call_count, 2)
            wall.return_value += 1
            response.encode("summary", None)
            self.assertEqual(build.call_count, 2)
            wall.return_value -= 2
            response.encode("summary", None)
            self.assertEqual(build.call_count, 3)

    def test_cached_response_expires_at_log_boundary_and_generation_change(self):
        wall = Mock(return_value=NOW)
        monotonic = Mock(return_value=0)
        record = dict(task="FX1", frame=None, **{"class": None}, state="running",
                      start=None, end=None, exit=None, result=None, log_mtime=NOW - 1799,
                      selection_date=None)
        sources = [Source("X", "実行", 30, 5, lambda: {"records": [record]})
                   if source.code == "X" else source for source in make_collector().sources]
        collector = Collector(sources, wall, monotonic)
        with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command):
            collector.collect()
        response = StatusResponse(collector)

        def category():
            return json.loads(response.encode("summary", None))["sections"]["running"][0]["category"]

        self.assertEqual(category(), "実行中")
        wall.return_value += 1
        self.assertEqual(category(), "停滞の疑い")
        record = dict(record, log_mtime=wall.return_value)
        monotonic.return_value += 5
        with patch("dev_dashboard.sources.subprocess.run", side_effect=run_command):
            collector.collect(manual=True)
        self.assertEqual(category(), "実行中")

    def check_requests(self, send, port):
        requests = [
            ("GET", "/", f"localhost:{port}", 200),
            ("GET", "/?mode=detail", f"localhost:{port}", 200),
            ("GET", "/?mode=bad", f"localhost:{port}", 400),
            ("GET", "/?mode=summary&mode=summary", f"localhost:{port}", 400),
            ("GET", "/static/index.html?mode=", f"localhost:{port}", 400),
            ("GET", "/static/index.html?mode=detail&mode=action", f"localhost:{port}", 400),
            ("GET", "/static/index.html?mode=action", f"localhost:{port}", 200),
            ("GET", "/static/app.css", f"localhost:{port}", 200),
            ("GET", "/static/app.js", f"localhost:{port}", 200),
            ("GET", "/static/status.js", f"localhost:{port}", 404),
            ("GET", "/?mode=action&tab=safety", f"localhost:{port}", 200),
            ("GET", "/?mode=summary&tab=bots", f"localhost:{port}", 200),
            ("GET", "/?tab=next&tab=today", f"localhost:{port}", 400),
            ("GET", "/?tab=unknown", f"localhost:{port}", 400),
            ("GET", "/static/app.js?tab=next", f"localhost:{port}", 400),
            ("GET", "/api/status?tab=next", f"localhost:{port}", 400),
            ("GET", "/static/app.js?mode=detail", f"localhost:{port}", 400),
            ("GET", "/static/missing.js", f"localhost:{port}", 404),
            ("GET", "/static/../index.html", f"localhost:{port}", 404),
            ("GET", "/static/%69ndex.html", f"localhost:{port}", 404),
            ("GET", "//api/status", f"localhost:{port}", 404),
            ("GET", "/missing", f"localhost:{port}", 404),
            ("POST", "/api/status", f"localhost:{port}", 405),
            ("HEAD", "/", f"localhost:{port}", 405),
            ("UNKNOWN", "/", f"localhost:{port}", 405),
            ("GET", "/api/status", "example.test", 403),
            ("GET", "/api/status", f"LOCALHOST:{port}", 403),
            ("GET", "/api/status", "localhost", 403),
            ("GET", "/api/status", f"[::1]:{port}", 403),
            ("GET", "/api/status", f"localhost:{port},localhost:{port}", 403),
            ("GET", "/api/status?mode=bad", f"localhost:{port}", 400),
            ("GET", "/api/status?mode=detail&mode=action", f"localhost:{port}", 400),
            ("GET", "/api/status?refresh=2", f"localhost:{port}", 400),
            ("GET", "/api/status?another=private-example", f"localhost:{port}", 400),
            ("GET", "/api/status?mode=detail&refresh=1", f"127.0.0.1:{port}", 200),
        ]
        for method, path, host, expected in requests:
            with self.subTest(method=method, path=path, host=host):
                code, headers, body = send(method, path, host)
                self.assertEqual(code, expected)
                for header, value in HEADERS.items():
                    self.assertEqual(headers[header], value)
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                if "refresh=1" in path:
                    self.assertEqual(json.loads(body)["refresh_result"]["B"]["status"], "skipped")
                filename = path.partition("?")[0].removeprefix("/static/")
                if expected == 200 and filename in ("index.html", "app.css", "app.js"):
                    self.assertEqual(body, (STATIC / filename).read_bytes())

    def collector_and_log(self):
        collector = make_collector()
        collector.collect()
        return collector, io.StringIO()

    @patch("dev_dashboard.sources.subprocess.run", side_effect=run_command)
    def test_http_handler_direct(self, _mock):
        collector, log = self.collector_and_log()
        server = SimpleNamespace(server_port=8780, collector=collector,
                                 status_response=StatusResponse(collector))

        class DirectHandler(Handler):
            def setup(self):
                self.rfile = io.BytesIO(self.request)
                self.wfile = io.BytesIO()

            def finish(self):
                pass

        def send(method, path, host):
            request = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n\r\n"
            handler = DirectHandler(request.encode("ascii"), ("127.0.0.1", 0), server)
            head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
            status, *rest = head.decode("ascii").split("\r\n")
            return int(status.split()[1]), dict(line.split(": ", 1) for line in rest), body

        with contextlib.redirect_stderr(log):
            self.check_requests(send, server.server_port)
            self.assertEqual(send("GET", "/", "localhost:8780\r\nHost: localhost:8780")[0], 403)
        self.assertIn("GET /api/status 400", log.getvalue())
        self.assertNotIn("private-example", log.getvalue())
        self.assertNotIn("?", log.getvalue())

    @unittest.skipIf(os.environ.get("DEV_DASHBOARD_TEST_OFFLINE") == "1", "オフライン試験")
    @patch("dev_dashboard.sources.subprocess.run", side_effect=run_command)
    def test_http_loopback(self, _mock):
        collector, log = self.collector_and_log()
        try:
            server = Server(0, collector)
        except PermissionError as error:
            self.skipTest(f"サンドボックスのループバック待ち受け制限（errno={error.errno}）")

        def send(method, path, host):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                connection.request(method, path, headers={"Host": host})
                reply = connection.getresponse()
                return reply.status, dict(reply.getheaders()), reply.read()
            finally:
                connection.close()

        with server, contextlib.redirect_stderr(log):
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                self.check_requests(send, server.server_port)
            finally:
                server.shutdown()
                worker.join()


class StaticSafetyTest(unittest.TestCase):
    def test_static_allowlist_matches_dashboard_assets(self):
        self.assertEqual(set(FILES), {"/", "/detail", "/static/map.js", "/static/map.css",
                                      "/static/index.html", "/static/app.css", "/static/app.js"})
        self.assertEqual({path.name for path in STATIC.iterdir()}, {value[0] for value in FILES.values()})

    def test_index_has_no_inline_code(self):
        class CheckHTML(HTMLParser):
            def handle_starttag(self, tag, attrs):
                self_test.assertNotEqual(tag, "style")
                if tag == "script":
                    self_test.assertTrue(dict(attrs).get("src"))
                self.in_script = tag == "script"
                for attr, _ in attrs:
                    self_test.assertNotEqual(attr, "style")
                    self_test.assertFalse(attr.startswith("on"))

            def handle_endtag(self, tag):
                if tag == "script":
                    self.in_script = False

            def handle_data(self, data):
                if self.in_script:
                    self_test.assertEqual(data.strip(), "")

        self_test = self
        parser = CheckHTML()
        parser.in_script = False
        parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
        parser.close()

    def test_app_does_not_use_html_injection_apis(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertNotRegex(app, r"\b(?:innerHTML|insertAdjacentHTML|eval)\b|\bdocument\s*\.\s*write\b")
