from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from typing import Awaitable, Callable, Dict, Optional, TypeVar

T = TypeVar("T")


class QueueTimeoutError(TimeoutError):
    """Raised when a queued request exceeds its deadline before starting execution."""


class DecodeQueue:
    """Bounded-concurrency queue prioritizing live-window requests over backfill jobs."""

    def __init__(self, max_concurrency: int = 1, live_first: bool = True) -> None:
        self.max_concurrency = max(1, max_concurrency)
        self.live_first = live_first
        self._active = 0
        self._heap: list[tuple[int, int, asyncio.Future[None]]] = []
        self._arrival = itertools.count()
        self._waiting: Dict[int, tuple[str, float]] = {}

    def _hand_over(self) -> None:
        while self._heap:
            _, _, fut = heapq.heappop(self._heap)
            if not fut.done():
                fut.set_result(None)
                return
        self._active = max(0, self._active - 1)

    async def run(
        self,
        lane: str,
        call: Callable[[], Awaitable[T]],
        *,
        queue_deadline: Optional[float] = None,
    ) -> T:
        task_key = id(asyncio.current_task())
        self._waiting[task_key] = (lane, time.monotonic())
        try:
            if self._active >= self.max_concurrency or self._heap:
                fut = asyncio.get_running_loop().create_future()
                rank = 0 if (self.live_first and lane == "live") else 1
                heapq.heappush(self._heap, (rank, next(self._arrival), fut))
                try:
                    if queue_deadline is not None:
                        remaining = queue_deadline - time.monotonic()
                        if remaining <= 0:
                            fut.cancel()
                            raise QueueTimeoutError("Queued transcription request expired")
                        await asyncio.wait_for(fut, timeout=remaining)
                    else:
                        await fut
                except asyncio.TimeoutError:
                    if fut.done() and not fut.cancelled():
                        self._hand_over()
                    else:
                        fut.cancel()
                    raise QueueTimeoutError("Queued transcription request expired") from None
                except asyncio.CancelledError:
                    if fut.done() and not fut.cancelled():
                        self._hand_over()
                    else:
                        fut.cancel()
                    raise
            else:
                self._active += 1

            self._waiting.pop(task_key, None)
            try:
                return await call()
            finally:
                self._hand_over()
        finally:
            self._waiting.pop(task_key, None)

    def snapshot(self) -> Dict[str, float | int]:
        now = time.monotonic()
        out: Dict[str, float | int] = {}
        for lane in ("live", "backfill"):
            starts = [t for ln, t in self._waiting.values() if ln == lane]
            out[f"{lane}_pending_requests"] = len(starts)
            out[f"{lane}_oldest_pending_seconds"] = round(now - min(starts), 3) if starts else 0.0
        out["pending_requests"] = int(out["live_pending_requests"]) + int(out["backfill_pending_requests"])
        return out
