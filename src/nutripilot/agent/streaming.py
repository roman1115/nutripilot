"""LangGraph custom stream emitters, delta batching, and partial-output tracking."""

from __future__ import annotations

import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from langgraph.config import get_stream_writer


class StreamTracker:
    """Tracks the latest active generation's already-emitted text for cancellation handling."""

    def __init__(self) -> None:
        self._generation_id: str | None = None
        self._chunks: list[str] = []

    def record(self, generation_id: str, delta: str) -> None:
        if not delta:
            return
        if self._generation_id != generation_id:
            self._generation_id = generation_id
            self._chunks.clear()
        self._chunks.append(delta)

    def clear(self, generation_id: str | None = None) -> None:
        self._generation_id = generation_id
        self._chunks.clear()

    def text(self) -> str:
        return "".join(self._chunks)


current_stream_tracker: ContextVar[StreamTracker | None] = ContextVar(
    "current_stream_tracker", default=None
)


@contextmanager
def stream_tracking() -> Any:
    existing = current_stream_tracker.get()
    if existing is not None:
        yield existing
        return
    tracker = StreamTracker()
    handle = current_stream_tracker.set(tracker)
    try:
        yield tracker
    finally:
        current_stream_tracker.reset(handle)


def emit_stream_event(event_type: str, payload: dict[str, Any]) -> None:
    """Emit a LangGraph custom stream event; silently no-op outside a streaming run."""
    try:
        writer = get_stream_writer()
    except RuntimeError:
        return
    if callable(writer):
        writer((event_type, payload))


def emit_tool_event(
    event_type: str,
    *,
    state: Mapping[str, Any],
    tool_name: str,
    call_id: str,
    status: str,
    duration_ms: float | None = None,
) -> None:
    """Emit sanitized tool execution status without leaking raw arguments or private results."""
    payload: dict[str, Any] = {
        "tool_name": tool_name,
        "call_id": call_id,
        "status": status,
        "thread_id": state["thread_id"],
        "turn_id": state["turn_id"],
        "trace_id": state["trace_id"],
    }
    if duration_ms is not None:
        payload["duration_ms"] = round(duration_ms, 1)
    emit_stream_event(event_type, payload)


async def execute_tool_with_events(
    executor: Any,
    call: Any,
    context: Any,
    execution_state: Any,
    *,
    state: Mapping[str, Any],
) -> Any:
    """Execute a tool while emitting sanitized start/end stream events."""
    emit_tool_event(
        "tool_start",
        state=state,
        tool_name=call.name,
        call_id=call.call_id,
        status="running",
    )
    started = time.monotonic()
    try:
        result = await executor.execute(call, context, execution_state)
    except Exception:
        emit_tool_event(
            "tool_end",
            state=state,
            tool_name=call.name,
            call_id=call.call_id,
            status="error",
            duration_ms=(time.monotonic() - started) * 1000,
        )
        raise
    emit_tool_event(
        "tool_end",
        state=state,
        tool_name=call.name,
        call_id=call.call_id,
        status="success" if getattr(result, "ok", False) else "error",
        duration_ms=(time.monotonic() - started) * 1000,
    )
    return result


@dataclass
class DeltaBatcher:
    """Coalesce tiny model tokens into bounded persistent SSE delta events."""

    thread_id: str
    turn_id: str
    trace_id: str
    min_chars: int = 24
    flush_interval_seconds: float = 0.08
    generation_id: str = field(init=False)
    offset: int = field(default=0, init=False)
    _buffer: list[str] = field(default_factory=list, init=False)
    _buffered_chars: int = field(default=0, init=False)
    _last_flush_at: float = field(default_factory=time.monotonic, init=False)

    def __post_init__(self) -> None:
        self.generation_id = self._new_generation_id()

    def _new_generation_id(self) -> str:
        return f"{self.turn_id}:{uuid4().hex[:8]}"

    def push(self, text: str) -> None:
        if not text:
            return
        self._buffer.append(text)
        self._buffered_chars += len(text)
        now = time.monotonic()
        if (
            self._buffered_chars >= self.min_chars
            or "\n" in text
            or (now - self._last_flush_at) >= self.flush_interval_seconds
        ):
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        chunk = "".join(self._buffer)
        self._buffer.clear()
        self._buffered_chars = 0
        self._last_flush_at = time.monotonic()
        if not chunk:
            return
        tracker = current_stream_tracker.get()
        if tracker is not None:
            tracker.record(self.generation_id, chunk)
        emit_stream_event(
            "delta",
            {
                "delta": chunk,
                "generation_id": self.generation_id,
                "offset": self.offset,
                "thread_id": self.thread_id,
                "turn_id": self.turn_id,
                "trace_id": self.trace_id,
            },
        )
        self.offset += len(chunk)

    def reset(self, reason: str) -> None:
        self._buffer.clear()
        self._buffered_chars = 0
        self._last_flush_at = time.monotonic()
        self.generation_id = self._new_generation_id()
        self.offset = 0
        tracker = current_stream_tracker.get()
        if tracker is not None:
            tracker.clear(self.generation_id)
        emit_stream_event(
            "stream_reset",
            {
                "reason": reason,
                "generation_id": self.generation_id,
                "thread_id": self.thread_id,
                "turn_id": self.turn_id,
                "trace_id": self.trace_id,
            },
        )
