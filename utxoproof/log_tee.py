"""Tee stdout/stderr into a timestamped log file.

``utxoproof run --log-file run.log`` keeps the console output unchanged while
writing every line (progress included) to ``run.log`` with a timestamp. Both
streams are flushed immediately, so ``tail -f`` shows what a long sync or
report build is doing instead of waiting for Python's block buffer.
"""

from __future__ import annotations

import contextlib
import datetime
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import TextIO


class _LogStream:
    """Write to the console stream and a shared timestamped log."""

    def __init__(self, stream: TextIO, log: TextIO, lock: threading.Lock) -> None:
        self._stream = stream
        self._log = log
        self._lock = lock
        self._pending = ""

    def write(self, text: str) -> int:
        self._stream.write(text)
        self._stream.flush()
        with self._lock:
            self._pending += text
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                stamp = (
                    datetime.datetime.now(datetime.UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                )
                self._log.write(f"{stamp} {line}\n")
            self._log.flush()
        return len(text)

    def flush(self) -> None:
        self._stream.flush()
        with self._lock:
            if self._pending:
                stamp = (
                    datetime.datetime.now(datetime.UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                )
                self._log.write(f"{stamp} {self._pending}\n")
                self._pending = ""
            self._log.flush()

    def isatty(self) -> bool:
        return bool(getattr(self._stream, "isatty", lambda: False)())

    @property
    def encoding(self) -> str:
        return str(getattr(self._stream, "encoding", "utf-8"))

    @property
    def errors(self) -> str:
        return str(getattr(self._stream, "errors", "replace"))


@contextlib.contextmanager
def tee_output(path: str | Path | None) -> Iterator[Path | None]:
    """Mirror stdout/stderr into ``path`` (append) while the block runs."""
    if not path:
        yield None
        return
    log_path = Path(path).expanduser()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as log:
        lock = threading.Lock()
        out = _LogStream(sys.stdout, log, lock)
        err = _LogStream(sys.stderr, log, lock)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                yield log_path
            finally:
                out.flush()
                err.flush()
