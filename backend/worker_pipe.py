"""
Shared plumbing for the small helper programs Harvey iO runs as separate processes (piper_worker.py for speech,
av_worker.py for decoding browser audio). They are separate processes on purpose: the libraries they use are
GPL-licensed and Harvey iO (MIT) never imports them. See LICENSES/ on the Lantern drive.

A helper speaks a simple binary protocol over stdin/stdout: a text line, then (sometimes) raw bytes.
"""
import os
import select
import subprocess
import sys
import threading
import time
from typing import Optional, Sequence


class WorkerError(RuntimeError):
    """The helper program is not working (could not start, died, or stopped answering)."""


class RequestError(WorkerError):
    """The helper is fine but could not handle this one request."""


class PipeWorker:
    """One long-lived helper child process. Subclasses add the request methods and must hold self._lock."""

    START_TIMEOUT_S = 60.0     # e.g. loading a voice on a slow laptop
    REQUEST_TIMEOUT_S = 60.0

    def __init__(self, argv: Sequence[str]):
        self._argv = list(argv)
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.RLock()

    # -- reading with a deadline ----------------------------------------------------------------------
    def _read_exact(self, n: int, deadline: float) -> bytes:
        fd = self._proc.stdout.fileno()
        chunks, got = [], 0
        while got < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise WorkerError("timed out waiting for the helper program")
            ready, _, _ = select.select([fd], [], [], min(left, 1.0))
            if not ready:
                if self._proc.poll() is not None:
                    raise WorkerError("the helper program stopped unexpectedly")
                continue
            chunk = os.read(fd, min(1 << 20, n - got))
            if not chunk:
                raise WorkerError("the helper program stopped unexpectedly")
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def _read_line(self, deadline: float) -> str:
        out = bytearray()
        while True:
            b = self._read_exact(1, deadline)
            if b == b"\n":
                return out.decode("utf-8", "replace")
            out += b
            if len(out) > 4096:
                raise WorkerError("the helper program sent something unexpected")

    # -- lifecycle --------------------------------------------------------------------------------------
    def _spawn(self) -> str:
        """Start the process and return its first line (the READY line)."""
        self._stop()
        self._proc = subprocess.Popen(
            self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True,
        )
        try:
            return self._read_line(time.monotonic() + self.START_TIMEOUT_S)
        except WorkerError:
            self._stop()
            raise

    def _stop(self) -> None:
        p, self._proc = self._proc, None
        if p is None:
            return
        for step in (lambda: p.stdin.close(), lambda: p.wait(timeout=2)):
            try:
                step()
            except Exception:  # noqa: BLE001
                pass
        if p.poll() is None:
            p.kill()
            try:
                p.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        try:
            p.stdout.close()
        except Exception:  # noqa: BLE001
            pass

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def close(self) -> None:
        with self._lock:
            self._stop()

    @staticmethod
    def python() -> str:
        return sys.executable
