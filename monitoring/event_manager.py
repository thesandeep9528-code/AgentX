"""Structured, asynchronous events for future consumers."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class EventManager:
    def __init__(self):
        self._subscribers = set()
        self._sequence = 0

    def emit(self, event_type: str, task_id: str, **data) -> dict:
        self._sequence += 1
        event = {"type": event_type, "task_id": task_id, "timestamp": utc_now(),
                 "sequence": self._sequence, "data": data}
        for queue in self._subscribers:
            # Slow consumers can detect gaps using the sequence number.
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)
        return event

    @asynccontextmanager
    async def subscribe(self, capacity: int = 256):
        if capacity < 1:
            raise ValueError("Event capacity must be positive.")
        queue = asyncio.Queue(maxsize=capacity)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)
