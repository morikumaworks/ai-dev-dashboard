import threading
import io
import json
import subprocess
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dev_dashboard.collector import Collector
from dev_dashboard.issues import build_map, classify, fetch_issues, excerpt
from dev_dashboard.rules import build_status
from dev_dashboard.server import Handler, STATIC
from dev_dashboard.sources import FetchError, JST, Source


def row(*labels, reason=None):
    return dict(body="", comments=dict(nodes=[]), title="[分類] 作業", state="CLOSED" if reason else "OPEN",
                stateReason=reason, closedAt=None, labels=list(labels))


def page(more=False, number=1):
    data = {}
    for i in range(4):
        nodes = [dict(row(), number=number, labels=dict(pageInfo=dict(hasNextPage=False), nodes=[dict(name="本人待ち")]))]
        info = dict(hasNextPage=more and not i, endCursor="next")
        data[f"r{i}"] = dict(issues=dict(nodes=nodes, pageInfo=info))
    data["r0"]["issue"] = dict(body="## 確認\n- #1")
    return dict(data=data)


def response(data):
    return SimpleNamespace(stdout=json.dumps(data))


class IssuesTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 1, 23, 59, 59, tzinfo=JST).timestamp()
        self.fetch = Mock(return_value=classify(
            "## 分類\n- #1 固有の名前 | 2027-01-02〜2027-01-03", {"hub#1": row("本人待ち")}))
        self.runs = Mock(return_value=dict(records=[dict(state="running", task="a")]))
        self.collector = Collector([Source("G", "GitHub Issue", 300, 60, self.fetch),
                                    Source("X", "X", 30, 5, self.runs)],
                                   clock=lambda: self.now, monotonic=lambda: self.now)

    def test_excerpt_masking(self):
        prefix = "s" + "k-"
        for mark in ("__", "**", "`"):
            value = prefix + "z"*10 + mark + "z"*10
            self.assertTrue(excerpt("文 " + value) == "文 [伏せ字]")
        self.assertTrue(excerpt(prefix + "z"*9 + "__" + "z"*9) == "[伏せ字]")
        address = "名前" + "@" + "example.org/path"
        self.assertTrue(excerpt(address).startswith("[伏せ字]"))
        for value in (prefix + "z"*24, "person" + "@" + "example.org"):
            self.assertTrue(excerpt("文"*74 + " " + value) == "文"*74 + " [伏せ字]")
            self.assertTrue(excerpt("文 " + "**"*494 + value) == "文")

    def test_excerpt_markdown_fields(self):
        for template in ("**password:** {}", "__password__: {}", "`password`: `{}`",
                         "password: **{}**", "password: [{}](先)", "- **password**：{}",
                         "password=前__{}", "password:\n{}"):
            with self.subTest(template=template):
                self.assertEqual(excerpt(template.format("値")), "[伏せ字]")

    def test_excerpt_limits(self):
        self.assertEqual(excerpt("[アイリ] [文](先)"), "文")
        self.assertEqual(excerpt("# " + "題"*5000 + "\n" + "文"*65000), "文"*80 + "…")

    def test_excerpt(self):
        self.assertEqual(excerpt("# 題\n~~~\n例\n~~~\n<!--隠す-->\n|表|\n---\n"
                                 "> - [x] [Claude] @abc **目的** [文](https://example.org)\n`次`"),
                         "目的 文 次")
        self.assertEqual(excerpt("あ"*74 + " token=example"), "あ"*74 + " [伏せ字]")
        self.assertEqual(excerpt("文 "*500000), "文 "*40 + "…")
        self.assertEqual(excerpt("["*1000000), "")
        with self.assertRaises(FetchError):
            excerpt(None)

    @patch("dev_dashboard.issues.subprocess.run")
    def test_details(self, run):
        data = page()
        issue = data["data"]["r0"]["issues"]["nodes"][0]
        comment = dict(body="最新")
        issue.update(body="目的", comments=dict(nodes=[comment]))
        run.return_value = response(data)
        item = fetch_issues()["groups"][0]["items"][0]
        self.assertEqual((item["goal"], item["latest"]), ("目的", "最新"))
        run.assert_called_once()
        self.assertIn("body comments(last:1){nodes{body}}", run.call_args.args[0][-1])
        for obj in (comment, issue):
            old = obj["body"]
            obj["body"] = None
            run.return_value = response(data)
            with self.assertRaises(FetchError):
                fetch_issues()
            obj["body"] = old

    def test_classify(self):
        rows = {"hub#1": row("review"), "hub#2": row("本人待ち", "doing"),
                "hub#3": row("担当:a"), "hub#4": row(reason="DUPLICATE"),
                "hub#5": row(reason="NOT_PLANNED"), "hub#6": row(),
                "hub#7": row("担当:a"), "note-content#3": row(reason="COMPLETED")}
        result = classify("""## 空
~~~
- #99
~~~
<!--
- #1
-->
## 甲
- #1
- #1
- #4
- #5
- #100
- #3bad
## 乙
- note-content#3 名前 | 2027-02-30
## 出さない
- #2 | 2027-01-03〜2027-01-02
- #3""", rows)
        self.assertEqual(result["problems"], 5)
        self.assertEqual([g["name"] for g in result["groups"]], ["甲", "乙", "そのほか"])
        self.assertEqual([(i["name"], i["state"]) for g in result["groups"] for i in g["items"]],
                         [("作業", "now"), ("名前", "done"), ("作業", "you"), ("作業", "next")])

    def test_redaction_and_active(self):
        rows = {f"hub#{i}": dict(row("担当:a", "doing"), title="a@example.org") for i in range(3)}
        value = classify("## a@example.org\n- #1 a@example.org", rows)
        self.assertNotIn("example.org", str(value))
        self.assertEqual(value["active"][0]["more"], 1)
        self.assertEqual(len(value["active"][0]["works"]), 2)

    @patch("dev_dashboard.issues.subprocess.run")
    def test_pages(self, run):
        run.side_effect = [response(page(True)), response(page(number=2))]
        result = fetch_issues("fake", 49)
        self.assertEqual(sum(g["total"] for g in result["groups"]), 5)
        first, second = run.call_args_list
        self.assertEqual(first.args[0][:4], ["fake", "api", "graphql", "-f"])
        self.assertIn("issue(number:49)", first.args[0][-1])
        self.assertEqual(second.args[0][-1].count("repository("), 1)
        self.assertIn('after:"next"', second.args[0][-1])
        self.assertEqual(set(first.kwargs["env"]), {"PATH", "HOME", "LANG"})
        self.assertEqual(first.kwargs["stderr"], subprocess.DEVNULL)
        self.assertFalse(first.kwargs["shell"])
        self.assertEqual(first.kwargs["timeout"], 30)

    @patch("dev_dashboard.issues.subprocess.run")
    def test_limit(self, run):
        run.side_effect = [response(page(True, i+1)) for i in range(5)]
        with self.assertRaisesRegex(FetchError, "INPUT_TOO_LARGE"):
            fetch_issues()
        self.assertEqual(run.call_count, 5)

    @patch("dev_dashboard.issues.subprocess.run")
    def test_partial(self, run):
        for key, value in [("r1", None), ("r0", dict(issue=None)), ("r2", dict(issues=None))]:
            data = page()
            data["data"][key] = value
            run.return_value = response(data)
            with self.assertRaises(FetchError):
                fetch_issues()
        run.side_effect = [response(page(True)), response(dict(page(number=2), errors=[{}]))]
        with self.assertRaises(FetchError):
            fetch_issues()

    @patch("dev_dashboard.issues.subprocess.run")
    def test_command(self, run):
        for error, code in [(OSError(), "FAILED"), (subprocess.TimeoutExpired("fake", 30), "TIMEOUT")]:
            run.side_effect = error
            with self.assertRaisesRegex(FetchError, "^COMMAND_" + code + "$"):
                fetch_issues()

    def test_waiting_regardless_of_date(self):
        rows = {f"hub#{i}": row("本人待ち") for i in range(1, 7)}
        rows["hub#7"] = row("本人待ち", reason="COMPLETED")
        rows["hub#8"] = row()
        self.fetch.return_value = classify("""## 分類
- #1 明日 | 2027-01-02
- #2 先 | 2027-01-10
- #3 今日 | 2027-01-01
- #4 過去 | 2026-12-31
- #5 未定
- #6 期間 | 2027-01-03〜2027-01-04
- #7 完了 | 2027-01-05
- #8 別件 | 2027-01-07
""", rows)
        self.collector.collect()
        data = build_map(self.collector)
        self.assertEqual(data["waiting"], 6)
        items = data["groups"][0]["items"]
        self.assertCountEqual(
            [(item["name"], item["state"]) for item in items],
            [(name, "you") for name in ("明日", "先", "今日", "過去", "未定", "期間")]
            + [("完了", "done"), ("別件", "next")],
        )
        for item in items:
            self.assertNotIn("due", item)
        self.assertEqual([[(i["name"], i["you"]) for i in day["items"]] for day in data["plan"]],
                         [[("今日", True)], [("明日", True)], [("期間", True)], [("期間", True)],
                          [], [], [("別件", False)]])

    def test_midnight(self):
        self.assertIsNone(build_map(self.collector)["waiting"])
        self.collector.collect()
        data = build_map(self.collector)
        self.assertEqual(data["waiting"], 1)
        self.assertEqual(data["codex_running"], 1)
        self.assertEqual(data["plan"][1]["items"][0]["ref"], "hub#1")
        self.assertEqual([len(d["items"]) for d in data["plan"]], [0, 1, 1, 0, 0, 0, 0])
        self.now += 1
        self.assertEqual(build_map(self.collector)["waiting"], 1)
        self.fetch.assert_called_once()

    def get(self, path):
        class Direct(Handler):
            def setup(self):
                self.rfile = io.BytesIO(self.request)
                self.wfile = io.BytesIO()

            def finish(self):
                pass

            def log_request(self, *args):
                pass

        server = SimpleNamespace(server_port=8780, collector=self.collector)
        req = f"GET {path} HTTP/1.1\r\nHost: localhost:8780\r\n\r\n"
        handler = Direct(req.encode(), ("127.0.0.1", 0), server)
        header, body = handler.wfile.getvalue().split(b"\r\n\r\n")
        return int(header.split()[1]), body

    def test_routes(self):
        for path in ("/detail", "/?tab=next", "/?mode=detail", "/detail?mode=action&tab=bots"):
            self.assertEqual(self.get(path), (200, (STATIC / "index.html").read_bytes()))
        self.assertEqual(self.get("/"), (200, (STATIC / "map.html").read_bytes()))
        for suffix in ("js", "css"):
            self.assertEqual(self.get("/static/map." + suffix)[0], 200)
        for query in ("mode=summary", "refresh=0", "refresh=1&refresh=1"):
            self.assertEqual(self.get("/api/map?" + query)[0], 400)

    def test_refresh(self):
        def read():
            return json.loads(self.get("/api/map?refresh=1")[1])

        self.assertEqual(read()["refresh_result"]["G"]["status"], "executed")
        self.assertNotIn("固有の名前", str(build_status(self.collector, "detail")))
        self.assertEqual(json.loads(self.get("/api/map")[1])["waiting"], 1)
        self.now += 59
        self.assertEqual(read()["refresh_result"]["G"]["status"], "skipped")
        self.fetch.assert_called_once()
        self.now += 1
        self.fetch.side_effect = FetchError("COMMAND_FAILED")
        data = read()
        self.assertEqual(data["source"]["status"], "stale")
        self.assertEqual(data["waiting"], 1)
        self.runs.assert_not_called()
        self.collector.collect()
        self.runs.assert_called_once()

    @patch("dev_dashboard.issues.subprocess.run")
    def test_labels(self, run):
        data = page()
        labels = data["data"]["r0"]["issues"]["nodes"][0]["labels"]
        labels["nodes"][:0] = [dict(name=str(i)) for i in range(20)]
        run.return_value = response(data)
        result = fetch_issues("fake", 48)
        self.assertIn("labels(first:100)", run.call_args.args[0][-1])
        self.assertEqual(result["groups"][0]["items"][0]["state"], "you")
        labels["pageInfo"]["hasNextPage"] = True
        run.return_value = response(data)
        with self.assertRaises(FetchError):
            fetch_issues("fake", 48)

    def test_indent_and_groups(self):
        data = classify("""## A
    - #1 例 | 2099-01-01
\t- #2 例 | 2099-01-01
   - #1
## そのほか
- #3
## A
- #2""", {f"hub#{i}": row("本人待ち") for i in range(1, 5)})
        self.assertEqual(data["problems"], 0)
        self.assertEqual([(g["name"], g["total"]) for g in data["groups"]], [("A", 2), ("そのほか", 2)])
        self.assertTrue(all(i["start"] is None for i in data["groups"][0]["items"]))

    def test_indented_comment_end(self):
        for close in ("    -->", "\t-->", "    説明 -->"):
            for hidden in ("", "    - #2 例\n"):
                data = classify(f"## A\n<!--\n{hidden}{close}\n- #1 | 2099-01-01",
                                {f"hub#{i}": row("本人待ち") for i in (1, 2)})
                item = data["groups"][0]["items"][0]
                self.assertEqual((item["ref"], item["start"]), ("hub#1", "2099-01-01"))
                self.assertEqual(data["groups"][1]["name"], "そのほか")

    def test_slow_github(self):
        started, release = threading.Event(), threading.Event()
        def slow():
            started.set()
            release.wait(5)
            return classify("", {})
        sources = [Source("G", "G", 300, 60, slow)]
        for code in "SB":
            sources.append(Source(code, code, 30, 0, Mock(return_value={"rows": []})))
        self.collector = Collector(sources)
        worker = threading.Thread(target=self.collector.collect, kwargs={"only": "G"})
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            self.collector.collect()
            for source in sources[1:]:
                source.fetch.assert_called_once()
            self.assertIsNone(json.loads(self.get("/api/map")[1])["waiting"])
            result = self.collector.collect(manual=True)
            self.assertEqual(result["G"]["status"], "in_progress")
            for code in "SB":
                self.assertEqual(result[code]["status"], "executed")
        finally:
            release.set()
            worker.join()


class WaitTest(unittest.TestCase):
    def test_waits(self):
        rows = {f"hub#{n}": row() for n in range(1, 10)}
        rows.update({"note-content#2": row(), "hub#8": row(reason="COMPLETED"),
                     "hub#9": row(reason="NOT_PLANNED")})
        result = classify("""## 図
- #1 | | 待ち #2
- #2 | | 待ち #1
- #3 | | 待ち #4
- #4 | | 待ち #5
- #5 | | 待ち #3
- #6 名前 | 2027-01-01 | 返事 決める | 待ち #1 note-content#2 #7 #8 #9 #6 #99 | 不明
## 出さない
- #7""", rows)
        self.assertEqual(result["problems"], 8)
        items = result["groups"][0]["items"]
        self.assertEqual([i["after"] for i in items[:5]], [[]]*5)
        self.assertEqual(items[5]["after"], ["hub#1", "note-content#2", "hub#7"])
        self.assertEqual((items[5]["name"], items[5]["start"], items[5]["ask"]),
                         ("名前", "2027-01-01", "決める"))

    def test_legacy_and_blank(self):
        rows = {f"hub#{n}": row() for n in range(1, 4)}
        value = classify("## 図\n- #1\n- #2 | 2027-01-02\n- #3 | | 待ち #2 | 返事 " + "あ"*60, rows)
        self.assertEqual(value["problems"], 0)
        a, b, c = value["groups"][0]["items"]
        self.assertEqual((a["ask"], b["start"], c["start"], c["ask"]), ("", "2027-01-02", None, "あ"*40))
