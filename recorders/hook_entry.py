#!/usr/bin/env python3
"""Claude から呼び出す、失敗時に出力を返さない入口。"""

import os
import sys


def main():
    output = None
    try:
        statusline = sys.argv[1:] == ["statusline"]
        with open(os.devnull, "wb") as sink:
            if statusline:
                output = os.dup(1)
            for fd in (1, 2):
                os.dup2(sink.fileno(), fd)
        if statusline:
            from claude_statusline import display

            result = display()
            if result:
                os.write(output, (result + "\n").encode())
        elif sys.argv[1:] == ["usage"]:
            from claude_usage_tool import main as record

            record()
        else:
            from claude_hook import main as record

            record()
    except BaseException:
        pass
    finally:
        if output is not None:
            os.close(output)


if __name__ == "__main__":
    main()
