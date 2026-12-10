import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class DomainEvent(BaseModel):
    event_id: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    event_type: str
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    correlation_id: str | None = None
    payload: dict[str, Any]


EventHandler = Callable[[DomainEvent], Coroutine[Any, Any, None]]


class AsyncEventBus:
    """In-memory and distributed asynchronous event bus for domain events and audit logs."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[EventHandler]] = {}
        self._history: list[DomainEvent] = []

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        if event_type not in self._subscribers:
            self._subscribers[event_type] = []
        self._subscribers[event_type].append(handler)

    async def publish(self, event: DomainEvent) -> None:
        self._history.append(event)
        handlers = self._subscribers.get(event.event_type, [])
        # Also notify wildcard subscribers
        wildcards = self._subscribers.get("*", [])
        all_handlers = handlers + wildcards

        if all_handlers:
            await asyncio.gather(*(handler(event) for handler in all_handlers), return_exceptions=True)

    def get_history(self) -> list[DomainEvent]:
        return list(self._history)

    def clear(self) -> None:
        self._history.clear()


# Global default event bus instance
global_event_bus = AsyncEventBus()
