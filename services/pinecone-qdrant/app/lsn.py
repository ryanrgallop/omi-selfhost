from __future__ import annotations

import threading
import time


class LsnClock:
    """Monotonic microsecond LSN generator surviving restarts via wall clock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = 0

    def next(self) -> int:
        with self._lock:
            self._last = max(self._last + 1, time.time_ns() // 1000)
            return self._last

    def current(self) -> int:
        with self._lock:
            self._last = max(self._last, time.time_ns() // 1000)
            return self._last
