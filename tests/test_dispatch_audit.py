"""Tests that pin the audit-emission contract at the dispatcher boundary.

``_safe_call_authorized`` is the single site every tool handler goes
through. These tests prove that:

1. Every allowed dispatch produces exactly one ``tool_invoked`` event
   with ``decision=allow``.
2. Every denied dispatch produces exactly one event with
   ``decision=deny`` and the authorizer's reason — denied calls are
   still billable attempts.
3. Audit-sink failure must NOT break the tool response. The dispatcher
   logs-and-swallows; the LLM still gets a formatted result.
4. The upstream coroutine is still never awaited on deny (regression
   guard for the existing contract).
"""

from __future__ import annotations

import pytest

from ecnl.adapters.inbound.tools._base import _safe_call_authorized, set_audit_sink
from ecnl.audit import AuditEvent, NullSink
from ecnl.ports.inbound import AuthorizationRequest, Decision


class _CapturingSink:
    """Records every emitted event for assertion."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class _FailingSink:
    """Raises on every emit — exercises the log-and-swallow path."""

    async def emit(self, event: AuditEvent) -> None:  # noqa: ARG002
        raise RuntimeError("simulated audit transport failure")


class _AllowAll:
    async def authorize(self, req: AuthorizationRequest) -> Decision:  # noqa: ARG002
        return Decision.allow()


class _DenyWithReason:
    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def authorize(self, req: AuthorizationRequest) -> Decision:  # noqa: ARG002
        return Decision.deny(self._reason)


@pytest.fixture
def capturing_sink():
    """Install a CapturingSink for the test; restore NullSink after."""
    sink = _CapturingSink()
    set_audit_sink(sink)
    yield sink
    set_audit_sink(NullSink())


@pytest.mark.asyncio
async def test_allowed_dispatch_emits_one_allow_event(capturing_sink):
    async def upstream() -> int:
        return 42

    result = await _safe_call_authorized(_AllowAll(), "get_standings", upstream(), lambda v: f"value={v}")

    assert result == "value=42"
    assert len(capturing_sink.events) == 1
    event = capturing_sink.events[0]
    assert event.event_type == "tool_invoked"
    assert event.resource_id == "get_standings"
    assert event.decision == "allow"
    assert event.reason == ""


@pytest.mark.asyncio
async def test_denied_dispatch_emits_one_deny_event_with_reason(capturing_sink):
    called = False

    async def upstream() -> int:
        nonlocal called
        called = True
        return 42

    result = await _safe_call_authorized(_DenyWithReason("policy:x"), "get_news", upstream(), str)

    assert result.startswith("Forbidden:")
    assert called is False, "upstream must not run on deny"
    assert len(capturing_sink.events) == 1
    event = capturing_sink.events[0]
    assert event.event_type == "tool_invoked"
    assert event.resource_id == "get_news"
    assert event.decision == "deny"
    assert event.reason == "Forbidden: policy:x"


@pytest.mark.asyncio
async def test_audit_failure_does_not_break_tool_response():
    """A failed emit MUST be logged and swallowed — the tool response
    is never blocked on audit delivery per ADR-0019's at-least-once
    semantics (the metering shim's poll loop dedupes next tick)."""
    set_audit_sink(_FailingSink())
    try:

        async def upstream() -> int:
            return 42

        result = await _safe_call_authorized(_AllowAll(), "get_standings", upstream(), lambda v: f"value={v}")
        assert result == "value=42"
    finally:
        set_audit_sink(NullSink())


def test_set_audit_sink_rejects_none():
    """Nil sink would silently disable emission; NullSink is the
    explicit disabler."""
    with pytest.raises(ValueError, match="sink is required"):
        set_audit_sink(None)
