"""Optionally dump Python stacks while a long command runs.

``utxoproof run --debug-stack 30`` prints every thread's current stack every
30 seconds. It is a diagnostic for a run that appears to hang: the last dump
names the function or C-level call that is waiting. Off by default; the thread
is a daemon and stops when the context exits.
"""

from __future__ import annotations

import contextlib
import datetime
import sys
import threading
import traceback
from collections.abc import Iterator


@contextlib.contextmanager
def stack_watchdog(seconds: float | None) -> Iterator[None]:
    if not seconds or seconds <= 0:
        yield
        return
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(seconds):
            stamp = datetime.datetime.now(datetime.UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            print(f"--- stack dump {stamp} (still running) ---", flush=True)
            for thread_id, frame in sys._current_frames().items():
                print(f"thread {thread_id}:", flush=True)
                print("".join(traceback.format_stack(frame)), flush=True)

    worker = threading.Thread(target=loop, name="utxoproof-stack-watchdog", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1.0)
