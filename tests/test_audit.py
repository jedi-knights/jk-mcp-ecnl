"""Tests for the ADR-0018 audit package.

Exercises three surfaces:
  - AuditEvent envelope: required fields, JSON shape, omitempty.
  - Emitter protocol: Noop + spy for test isolation.
  - Tool-dispatch integration: _safe_call_authorized emits one event
    per decision (allow + deny) with the right actor + decision fields.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ecnl.adapters.inbound.tools._base import (
    _safe_call_authorized,
    set_audit_emitter,
)
from ecnl.audit import AuditEmitter, AuditEvent, NoopAuditEmitter, new_event_id
from ecnl.audit.events import (
    ACTOR_TYPE_AGENT,
    DECISION_ALLOW,
    DECISION_DENY,
    EVENT_TYPE_TOOL_INVOKED,
    RESOURCE_KIND_TOOL,
)
from ecnl.ports.inbound import AuthorizationRequest, Decision

# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


def _valid_event() -> AuditEvent:
    return AuditEvent(
        event_type=EVENT_TYPE_TOOL_INVOKED,
        service="jk-mcp-ecnl",
        actor_type=ACTOR_TYPE_AGENT,
        actor_id="agent-1",
        resource="tool:get_standings",
        action="invoke",
        decision=DECISION_ALLOW,
    )


def test_new_event_id_is_a_ulid() -> None:
    a, b = new_event_id(), new_event_id()
    assert a != b
    assert len(a) == 26


def test_audit_event_validates_required_fields() -> None:
    bad = _valid_event()
    bad.actor_id = ""
    with pytest.raises(ValueError, match="actor_id is required"):
        bad.validate()


def test_audit_event_to_payload_matches_adr_0018_field_names() -> None:
    ev = _valid_event()
    ev.subject_id = "sub-1"
    ev.client_id = "client-1"
    ev.resource_kind = RESOURCE_KIND_TOOL
    ev.resource_parent = "jk-mcp-ecnl"
    ev.resource_path = "jk-mcp-ecnl/tool/get_standings"
    payload = ev.to_payload()
    for key in [
        "schema_version",
        "event_id",
        "event_type",
        "timestamp",
        "service",
        "actor_type",
        "actor_id",
        "subject_id",
        "client_id",
        "resource",
        "resource_kind",
        "resource_parent",
        "resource_path",
        "action",
        "decision",
    ]:
        assert key in payload, f"payload missing {key}"


def test_audit_event_to_payload_omits_empty_optional_fields() -> None:
    ev = _valid_event()
    payload = ev.to_payload()
    for key in [
        "subject_id",
        "client_id",
        "resource_kind",
        "resource_id",
        "resource_parent",
        "resource_path",
        "reason",
    ]:
        assert key not in payload, f"empty optional {key} must be omitted"


# ---------------------------------------------------------------------------
# Emitter
# ---------------------------------------------------------------------------


class _SpyEmitter:
    """AuditEmitter that captures every event for assertion."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


@pytest.mark.asyncio
async def test_noop_emitter_returns_none_for_any_event() -> None:
    em: AuditEmitter = NoopAuditEmitter()
    # The Noop MUST not raise even on an invalid envelope.
    bad = AuditEvent(
        event_type="",
        service="",
        actor_type="",
        actor_id="",
        resource="",
        action="",
        decision="",
    )
    assert await em.emit(bad) is None


# ---------------------------------------------------------------------------
# _authorize_tool integration via _safe_call_authorized
# ---------------------------------------------------------------------------


class _AllowAll:
    async def authorize(self, req: AuthorizationRequest) -> Decision:  # noqa: ARG002
        return Decision.allow()


class _DenyAll:
    async def authorize(self, req: AuthorizationRequest) -> Decision:  # noqa: ARG002
        return Decision.deny("computer says no")


@pytest.fixture
def spy_emitter():
    spy = _SpyEmitter()
    set_audit_emitter(spy, "jk-mcp-ecnl")
    yield spy
    set_audit_emitter(NoopAuditEmitter(), "jk-mcp-ecnl")


@pytest.mark.asyncio
async def test_allow_emits_tool_invoked_with_allow_decision(spy_emitter: _SpyEmitter) -> None:
    async def upstream() -> int:
        return 42

    await _safe_call_authorized(_AllowAll(), "get_standings", upstream(), str)

    assert len(spy_emitter.events) == 1
    ev = spy_emitter.events[0]
    assert ev.event_type == EVENT_TYPE_TOOL_INVOKED
    assert ev.decision == DECISION_ALLOW
    assert ev.resource == "tool:get_standings"
    assert ev.resource_kind == RESOURCE_KIND_TOOL
    assert ev.resource_id == "get_standings"
    assert ev.resource_parent == "jk-mcp-ecnl"
    assert ev.resource_path == "jk-mcp-ecnl/tool/get_standings"
    assert ev.action == "invoke"
    assert ev.service == "jk-mcp-ecnl"
    assert ev.timestamp.tzinfo is UTC or ev.timestamp.utcoffset() == datetime.now(UTC).utcoffset()


@pytest.mark.asyncio
async def test_deny_emits_tool_invoked_with_deny_decision_and_reason(spy_emitter: _SpyEmitter) -> None:
    async def upstream() -> int:
        return 42

    await _safe_call_authorized(_DenyAll(), "get_standings", upstream(), str)

    assert len(spy_emitter.events) == 1
    ev = spy_emitter.events[0]
    assert ev.decision == DECISION_DENY
    assert ev.reason == "computer says no"


@pytest.mark.asyncio
async def test_anonymous_dispatch_falls_back_to_agent_actor(spy_emitter: _SpyEmitter) -> None:
    # stdio / unauthenticated transport leaves token-derived fields
    # empty; the emitter must still fire with actor_type="agent" and
    # actor_id="anonymous" so the audit stream carries a valid envelope.
    async def upstream() -> int:
        return 42

    await _safe_call_authorized(_AllowAll(), "get_standings", upstream(), str)

    ev = spy_emitter.events[0]
    assert ev.actor_type == ACTOR_TYPE_AGENT
    assert ev.actor_id == "anonymous"
