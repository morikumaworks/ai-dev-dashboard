"""GitHub Issue の取得と図の集計。"""

import json
import os
import re
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

from .rules import EMAIL_RE, FIELD_RE, SECRET_RE, SECRET_SUFFIX_RE, redact
from .sources import FetchError, JST

MAP_ISSUE = 48
GH = Path("~/.local/bin/gh")
REPOS = ("hub", "csv-check", "note-content", "japanese-pdf-extractor")


def require(value, kind):
    if type(value) is not kind:
        raise FetchError("FETCH_FAILED")
    return value


def query_page(gh, pending, number):
    fields = []
    for alias, (repo, cursor) in pending.items():
        body = f"issue(number:{number}){{body}}" if repo == "hub" and cursor is None else ""
        fields.append(f'''{alias}:repository(owner:"morikumaworks",name:"{repo}"){{
          {body} issues(first:100,after:{json.dumps(cursor)}){{
            nodes{{number title body comments(last:1){{nodes{{body}}}} state stateReason closedAt labels(first:100){{nodes{{name}} pageInfo{{hasNextPage}}}}}}
            pageInfo{{hasNextPage endCursor}}
          }}
        }}''')
    env = dict(PATH=os.environ.get("PATH", os.defpath), HOME=str(Path.home()),
               LANG=os.environ.get("LANG", "C.UTF-8"))
    try:
        result = subprocess.run(
            [str(Path(gh).expanduser()), "api", "graphql", "-f", "query={" + " ".join(fields) + "}"],
            shell=False, timeout=30, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, encoding="utf-8")
    except subprocess.TimeoutExpired:
        raise FetchError("COMMAND_TIMEOUT") from None
    except (OSError, subprocess.CalledProcessError):
        raise FetchError("COMMAND_FAILED") from None
    response = require(json.loads(result.stdout), dict)
    if require(response.get("errors", []), list):
        raise FetchError("FETCH_FAILED")
    return response["data"]


def fetch_issues(gh=GH, number=MAP_ISSUE):
    pending = {f"r{i}": (repo, None) for i, repo in enumerate(REPOS)}
    rows = {}
    try:
        for _ in range(5):
            data = query_page(gh, pending, require(number, int))
            following = {}
            for alias, (repo, cursor) in pending.items():
                entry = data[alias]
                if repo == "hub" and cursor is None:
                    body = require(entry["issue"]["body"], str)
                issues = entry["issues"]
                for row in require(issues["nodes"], list):
                    ref = f'{repo}#{require(row["number"], int)}'
                    if ref in rows or row["state"] not in ("OPEN", "CLOSED"):
                        raise ValueError
                    require(row["title"], str)
                    require(row["body"], str)
                    for comment in require(row["comments"]["nodes"], list):
                        require(comment["body"], str)
                    for key in ("stateReason", "closedAt"):
                        if row[key] is not None:
                            require(row[key], str)
                    if require(row["labels"]["pageInfo"]["hasNextPage"], bool):
                        raise FetchError("INPUT_TOO_LARGE")
                    labels = require(row["labels"]["nodes"], list)
                    rows[ref] = dict(row, labels=[require(label["name"], str) for label in labels])
                info = issues["pageInfo"]
                end = info["endCursor"]
                if end is not None:
                    require(end, str)
                if require(info["hasNextPage"], bool):
                    if not end:
                        raise ValueError
                    following[alias] = repo, end
            if not following:
                return classify(body, rows)
            pending = following
    except (KeyError, TypeError, ValueError, RecursionError):
        raise FetchError("FETCH_FAILED") from None
    raise FetchError("INPUT_TOO_LARGE")


def lines(body):
    fence = None
    comment = False
    for line in body.splitlines():
        # コメントの終わりは字下げされていても読む。
        if not comment and re.match(r" {4}| {0,3}\t", line):
            continue
        line = line.strip()
        if fence:
            if re.fullmatch(re.escape(fence[0]) + "{%d,}" % len(fence), line):
                fence = None
            continue
        if not comment and (match := re.match(r"`{3,}|~{3,}", line)):
            fence = match[0]
            continue
        visible = []
        start = 0
        while start < len(line):
            marker = "-->" if comment else "<!--"
            end = line.find(marker, start)
            if not comment:
                visible.append(line[start:] if end < 0 else line[start:end])
            if end < 0:
                break
            comment = not comment
            start = end + len(marker)
        yield "".join(visible).strip()


def excerpt(body):
    remaining = 1000
    parts = []
    for line in lines(require(body, str)):
        if not line or "|" in line or re.match(r"^#{1,6}(?:\s|$)", line):
            continue
        if re.fullmatch(r"(?:[-*_=]\s*){3,}", line):
            continue
        if len(line) > remaining:
            # 読み切れない ASCII の語は先頭側も残さない。
            if line[remaining].isascii() and not line[remaining].isspace():
                while remaining and "!" <= line[remaining-1] <= "~":
                    remaining -= 1
            parts.append(line[:remaining])
            break
        parts.append(line)
        remaining -= len(line) + 1
        if remaining <= 0:
            break

    text = "\n".join(parts)
    for pattern in (EMAIL_RE, SECRET_SUFFIX_RE, SECRET_RE):
        text = pattern.sub("[伏せ字]", text)
    parts = []
    for line in text.splitlines():
        line = re.sub(r"^(?:>\s*|(?:[-+*]|\d+[.)])\s+|\[[ xX]\]\s*)+", "", line)
        if not parts:
            line = re.sub(r"^(?:\[(?!伏せ字\])[^\[\]]{1,16}\](?!\()\s*|@[\w-]+\s*)+", "", line)
        line = re.sub(r"!?\[([^\[\]]*)\]\([^()]*\)", r"\1", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        if line.strip():
            parts.append(line)
    text = " ".join(" ".join(parts).split())
    # 全角コロンは項目の照合時だけ半角として扱う。
    if "：" in text:
        for match in reversed(list(FIELD_RE.finditer(text.replace("：", ":")))):
            text = text[:match.start()] + "[伏せ字]" + text[match.end():]
    text = redact(text, limit=None)
    return text[:80] + ("…" if len(text) > 80 else "")


def dates(raw):
    parts = [part.strip() for part in raw.split("〜")]
    if len(parts) > 2 or any(date.fromisoformat(p).isoformat() != p for p in parts):
        raise ValueError
    if parts[0] > parts[-1]:
        raise ValueError
    return parts[0], parts[-1]


def classify(body, rows):
    groups = {}
    listed = {}
    waits = {}
    asks = {}
    problems = 0
    group = None
    for line in lines(body):
        if line.startswith("## "):
            group = line[3:].strip()
            groups.setdefault(group, [])
        elif line.startswith("- ") and re.search(r"#\s*\d", line):
            left, sep, raw = line.partition("|")
            match = re.fullmatch(r"-\s+([\w.-]+)?#([0-9]+)(?:\s+(.*))?", left.rstrip())
            if not group or not match:
                problems += 1
                continue
            ref = (match[1] or "hub") + "#" + match[2]
            if ref not in rows:
                problems += 1
                continue
            if skipped(rows[ref]):
                continue
            if ref in listed:
                problems += 1
                continue
            start = end = None
            raw, *fields = raw.split("|")
            if sep and (raw.strip() or not fields):
                try:
                    start, end = dates(raw)
                except ValueError:
                    problems += 1
            listed[ref] = group, match[3], start, end

            waits[ref] = []
            for field in fields:
                parts = field.split(maxsplit=1)
                if len(parts) != 2:
                    problems += 1
                elif parts[0] == "返事" and ref not in asks:
                    asks[ref] = redact(parts[1].strip(), limit=40)
                elif parts[0] == "待ち":
                    for token in parts[1].split():
                        target = "hub" + token if token.startswith("#") else token
                        if target not in rows or target == ref:
                            problems += 1
                        elif rows[target]["state"] != "CLOSED" and target not in waits[ref]:
                            waits[ref].append(target)
                else:
                    problems += 1

    # 元のグラフで戻り道がある辺だけを一括で外す。
    def reaches(source, goal):
        pending = [source]
        seen = set()
        while pending:
            node = pending.pop()
            if node == goal:
                return True
            if node not in seen:
                seen.add(node)
                pending.extend(waits.get(node, ()))
        return False

    cycles = [(ref, target) for ref, targets in waits.items()
              for target in targets if reaches(target, ref)]
    for ref, target in cycles:
        waits[ref].remove(target)
    problems += len(cycles)

    others = groups.pop("そのほか", [])
    active = {}
    for ref in dict.fromkeys([*listed, *rows]):
        row = rows[ref]
        if skipped(row):
            continue
        labels = row["labels"]
        owner = next((s[3:].strip() for s in labels if s.startswith("担当:")), None)
        group, name, start, end = listed.get(ref, (None,) * 4)
        done = row["state"] == "CLOSED"
        you = not done and "本人待ち" in labels
        if not you and (group == "出さない" or (not group and owner is None)):
            continue
        state = ("done" if done else "you" if you else
                 "now" if "doing" in labels or "review" in labels else "next")
        name = redact(name or re.sub(r"^\[[^\]]*\]\s*", "", row["title"]))
        owner = redact(owner or "—")
        if not done and "doing" in labels:
            active.setdefault(owner, []).append(name)
        target = groups[group] if group and group not in ("出さない", "そのほか") else others
        target.append(dict(ref=ref, name=name, state=state, owner=owner, start=start, end=end,
                           after=waits.get(ref, []), ask=asks.get(ref, ""),
                           goal=excerpt(row["body"]),
                           latest=excerpt(row["comments"]["nodes"][-1]["body"])
                           if row["comments"]["nodes"] else "",
                           closed=row["closedAt"] or ""))
    result = []
    for group, items in [*groups.items(), ("そのほか", others)]:
        if items:
            # 完了は古い順。
            items.sort(key=lambda item: (item["state"] == "done", item["closed"]))
            for item in items:
                del item["closed"]
            result.append(dict(name=redact(group), items=items, total=len(items),
                               done=sum(i["state"] == "done" for i in items)))
    return dict(groups=result, problems=problems,
                active=[dict(owner=k, works=v[:2], more=max(0, len(v)-2)) for k, v in active.items()])


def skipped(row):
    return row["state"] == "CLOSED" and row["stateReason"] in ("NOT_PLANNED", "DUPLICATE")


def build_map(collector):
    now, snapshot = collector.snapshot()
    today = datetime.fromtimestamp(now, JST).date()
    plan = [dict(date=str(today + timedelta(days=i)), items=[]) for i in range(7)]
    result = dict(today=str(today), waiting=None, groups=[], plan=plan, active=[],
                  codex_running=None, problems=0, source=None)
    for source, state in snapshot:
        value = state.value
        if source.code == "X" and value is not None:
            result["codex_running"] = sum(r["state"] == "running" for r in value["records"])
        if source.code != "G":
            continue
        result["source"] = state.describe(source, now)
        if value is None:
            continue
        result.update(waiting=0, active=value["active"], problems=value["problems"])
        for group in value["groups"]:
            for item in group["items"]:
                you = item["state"] == "you"
                start = item["start"]
                result["waiting"] += you
                if start and item["state"] != "done":
                    for day in plan:
                        if start <= day["date"] <= item["end"]:
                            day["items"].append(dict(ref=item["ref"], name=item["name"], group=group["name"], you=you))
            result["groups"].append(group)
    return result
