"""python3 -B -m dev_dashboard {serve|snapshot}"""

import sys

sys.dont_write_bytecode = True

import argparse
import threading
from pathlib import Path

from .collector import Collector
from .issues import GH, MAP_ISSUE
from .rules import MODES, build_status
from .server import Server, encode_status
from .sources import make_sources


def main(argv=None):
    parser = argparse.ArgumentParser(description="開発状況の読み取り専用ダッシュボード")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("serve", "snapshot"):
        sub = commands.add_parser(command)
        sub.add_argument("--board", type=Path, default=Path("~/develop/work/management/board.md"))
        sub.add_argument("--updates", type=Path, default=Path("~/develop/work/management/updates"))
        sub.add_argument("--codex-home", type=Path, default=Path("~/develop/work/codex-delegation"))
        sub.add_argument("--state", type=Path)
        sub.add_argument("--gh", type=Path, default=GH)
        sub.add_argument("--map-issue", type=int, default=MAP_ISSUE)
        if command == "serve":
            sub.add_argument("--port", type=int, default=8780)
        else:
            sub.add_argument("--mode", choices=MODES, default="detail")
    args = parser.parse_args(argv)
    collector = Collector(make_sources(args.board.expanduser().absolute(),
                                       args.updates.expanduser().absolute(),
                                       args.codex_home, args.state, args.gh, args.map_issue))
    if args.command == "snapshot":
        collector.collect()
        sys.stdout.buffer.write(encode_status(build_status(collector, args.mode)))
        return 0

    if not 0 <= args.port <= 65535:
        parser.error("--port は 0〜65535 を指定してください")
    try:
        server = Server(args.port, collector)
    except OSError:
        print("HTTP_BIND_FAILED", file=sys.stderr)
        return 1
    stop = threading.Event()
    worker = threading.Thread(target=collector.poll, args=(stop,), daemon=True)
    with server:
        worker.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
