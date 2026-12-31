"""取得の直列化と、情報源ごとのメモリ上の状態。"""

import math
import threading
import time
from dataclasses import dataclass

from .claude import MISSING_NOTE, USAGE_MISSING, NotRecorded
from .sources import CLAUDE_NOTE, FetchError, display_time


@dataclass(frozen=True)
class State:
    attempted: float | None = None
    succeeded: float | None = None
    status: str = "unavailable"
    reason: str | None = "NOT_FETCHED"
    value: object = None
    next_at: float | None = None

    def describe(self, source, now):
        age = None if self.succeeded is None else max(0, now - self.succeeded)
        note = None
        status = self.status
        reason = self.reason
        if source.interval is None:
            note = CLAUDE_NOTE
        elif reason == "NOT_RECORDED":
            note = USAGE_MISSING if source.code == "C" else MISSING_NOTE
        elif age is not None and age > source.interval * 3 and status == "ok":
            status, reason = "stale", "STALE_AGE"
        if status == "stale":
            stamp = display_time(self.succeeded)[6:]
            if source.code in ("S", "C") and reason == "NOT_RECORDED":
                note = f"{stamp} 時点の値（今回は記録が見つかりません）"
            else:
                note = f"古い（{stamp} 時点）"
        return dict(
            code=source.code, name=source.name, status=status, reason=reason, note=note,
            last_attempt=display_time(self.attempted), last_success=display_time(self.succeeded),
            age_seconds=None if age is None else int(age), next_at=display_time(self.next_at),
        )


class Collector:
    def __init__(self, sources, clock=time.time, monotonic=time.monotonic):
        self.sources = tuple(sources)
        self.clock = clock
        self.monotonic = monotonic
        self._attempts = {}
        self._due = {}
        self._generation = 0
        self._collect_lock = threading.Lock()
        self._github_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._states = {
            source.code: State(reason="NOT_IMPLEMENTED_STAGE2") if source.interval is None
            else State(next_at=clock())
            for source in self.sources
        }

    def _publish(self, code, state):
        with self._state_lock:
            self._states[code] = state
            self._generation += 1

    def snapshot(self):
        return self.versioned_snapshot()[1:]

    def versioned_snapshot(self):
        with self._state_lock:
            return self._generation, self.clock(), [
                (source, self._states[source.code]) for source in self.sources
            ]

    def _fetch(self, source, previous):
        now = self.clock()
        self._attempts[source.code] = self.monotonic()
        self._publish(source.code, State(now, previous.succeeded, previous.status,
                                        previous.reason, previous.value, previous.next_at))
        try:
            value = source.fetch()
            # 前回取得したセッションが全て消えたときは、前回値を保持する。
            if (source.code == "S" and previous.value and previous.value["rows"] and
                    not (value["rows"] or value["corrupt"] or value["skipped"])):
                raise NotRecorded
        except NotRecorded:
            reason = "NOT_RECORDED"
        except FetchError as error:
            code = error.args[0] if error.args else None
            reason = code if code in ("IMPORT_FAILED", "COMMAND_TIMEOUT", "COMMAND_FAILED",
                                      "INPUT_TOO_LARGE") else "FETCH_FAILED"
        except (ValueError, OverflowError):
            reason = "PARSE_FAILED"
        except OSError:
            reason = "READ_FAILED"
        except Exception:
            reason = "FETCH_FAILED"
        else:
            self._due[source.code] = self.monotonic() + source.interval
            finished = self.clock()
            self._publish(source.code, State(now, finished, "ok", None, value,
                                            finished + source.interval))
            return
        self._due[source.code] = self.monotonic() + source.interval
        status = "stale" if previous.succeeded is not None else (
            "unavailable" if reason == "NOT_RECORDED" else "error")
        self._publish(source.code, State(now, previous.succeeded, status, reason, previous.value,
                                        self.clock() + source.interval))

    def collect(self, manual=False, only=None):
        result = {}
        if only != "G":
            result.update(self._collect(manual, only, False))
        if only in (None, "G"):
            result.update(self._collect(manual, "G", True))
        return result

    def _collect(self, manual, only, github):
        lock = self._github_lock if github else self._collect_lock
        requested = self.monotonic()
        result = {}
        if not lock.acquire(blocking=False):
            if manual:
                return {
                    source.code: dict(status="in_progress", note="取得中")
                    if source.interval is not None else dict(status="unavailable", note=CLAUDE_NOTE)
                    for source in self.sources
                    if (source.code == "G") == github and (only is None or source.code == only)
                }
            return result
        try:
            for source, state in self.snapshot()[1]:
                if (source.code == "G") != github or (only is not None and source.code != only):
                    continue
                if source.interval is None:
                    if manual:
                        result[source.code] = dict(status="unavailable", note=CLAUDE_NOTE)
                    continue
                if manual:
                    attempted = self._attempts.get(source.code)
                    remaining = (0 if attempted is None else
                                 math.ceil(source.minimum - (requested - attempted)))
                    if remaining > 0:
                        result[source.code] = dict(status="skipped", retry_after_seconds=remaining,
                                                   note=f"間隔内のため省略（あと {remaining} 秒）")
                        continue
                    result[source.code] = dict(status="executed", note="実行")
                elif self.monotonic() < self._due.get(source.code, requested):
                    continue
                self._fetch(source, state)
        finally:
            lock.release()
        return result

    def poll(self, stop):
        threading.Thread(target=self._poll, args=(stop, True), daemon=True).start()
        self._poll(stop, False)

    def _poll(self, stop, github):
        while not stop.is_set():
            self._collect(False, None, github)
            stop.wait(5)
