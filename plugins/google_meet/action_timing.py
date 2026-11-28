"""Correlate Google Meet wake, browser, and speech timings without logging content."""

import json
import sys
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar


turn_id = ContextVar("meet_turn_id", default=None)
action_id = ContextVar("meet_action_id", default=None)


def mark(stage: str, *, at_ns: int | None = None, trace_id: str | None = None, **fields) -> None:
    turn = trace_id or turn_id.get()
    if turn is None:
        return
    record = {"turn_id": turn, "stage": stage, "at_ns": at_ns if at_ns is not None else time.time_ns(), **fields}
    if action := action_id.get():
        record["action_id"] = action
    with suppress(OSError, ValueError):
        print("MEET_ACTION_TIMING " + json.dumps(record), file=sys.stderr, flush=True)


@contextmanager
def measure(stage: str, **fields):
    if turn_id.get() is None:
        yield
        return
    started = time.perf_counter_ns()
    ok = False
    try:
        yield
        ok = True
    finally:
        mark(stage, duration_ms=round((time.perf_counter_ns() - started) / 1e6, 3), ok=ok, **fields)
