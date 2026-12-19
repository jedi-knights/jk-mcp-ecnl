"""Tests for the ADR-0018 audit emission module.

Covers the three surfaces of ``ecnl.audit``:

- :class:`AuditEvent` / :func:`new_tool_invoked_event` — wire-shape
  invariants against the ``go-platform/audit.Event`` contract.
- :class:`NullSink` — no-op guarantee.
- :func:`build_sink` — env-driven dispatch.
- :class:`PostgresSink` — construction-time validation. The live
  INSERT path is integration-tested when ``AUDIT_DSN_TEST`` is set;
  otherwise skipped.

The emission-site integration (``_safe_call_authorized``) is covered
in ``test_dispatch_audit.py``.
"""

from __future__ import annotations

import json
import os
import re

import pytest

from ecnl.audit import (
    NullSink,
    PostgresSink,
    build_sink,
    new_tool_invoked_event,
)
from ecnl.audit.events import SCHEMA_VERSION, new_ulid


def test_new_ulid_shape_and_sort_order():
    """A ULID is 26 chars of Crockford base32 and is time-ordered.

    The sleep guarantees the two IDs land in different wall-clock
    milliseconds; without it two IDs minted in the same millisecond
    sort by their random tail, which is non-monotonic by design.
    """
    import time as _time

    a = new_ulid()
    _time.sleep(0.002)
    b = new_ulid()
    assert len(a) == 26
    assert re.match(r"^[0-9A-HJKMNP-TV-Z]{26}$", a), f"not Crockford base32: {a}"
    assert b > a, "ULIDs minted >=1ms apart must be lexicographically ordered"


def test_new_tool_invoked_event_populates_taxonomy_fields():
    """Every ADR-0019 resource-taxonomy field is populated so Lago
    filters can discriminate without parsing resource strings."""
    event = new_tool_invoked_event(
        tool_name="get_standings",
        actor_type="agent",
        actor_id="agent-123",
        client_id="client-xyz",
        subject_id="user-42",
        decision="allow",
    )
    assert event.event_type == "tool_invoked"
    assert event.resource == "tool:get_standings"
    assert event.resource_kind == "tool"
    assert event.resource_id == "get_standings"
    assert event.resource_parent == "jk-mcp-ecnl"
    assert event.resource_path == "jk-mcp-ecnl/tool/get_standings"
    assert event.action == "invoke"
    assert event.decision == "allow"


def test_audit_event_to_json_payload_matches_go_contract():
    """Serialised payload keys are lower_snake_case and omit empty
    optional fields — matches the go-platform/audit.Event omitempty
    tags byte-for-byte. The metering shim's JSON parser depends on
    this shape regardless of which service emitted the event."""
    event = new_tool_invoked_event(
        tool_name="get_standings",
        actor_type="agent",
        actor_id="agent-123",
        client_id="client-xyz",
        subject_id="user-42",
        decision="allow",
    )
    payload = event.to_json_payload()
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["event_type"] == "tool_invoked"
    assert payload["service"] == "jk-mcp-ecnl"
    assert payload["actor_type"] == "agent"
    assert payload["actor_id"] == "agent-123"
    assert payload["client_id"] == "client-xyz"
    assert payload["subject_id"] == "user-42"
    assert payload["resource"] == "tool:get_standings"
    assert payload["resource_kind"] == "tool"
    assert payload["resource_id"] == "get_standings"
    assert payload["resource_parent"] == "jk-mcp-ecnl"
    assert payload["resource_path"] == "jk-mcp-ecnl/tool/get_standings"
    assert payload["action"] == "invoke"
    assert payload["decision"] == "allow"
    # Optional empties MUST NOT appear — matches Go omitempty.
    assert "reason" not in payload
    assert "trace_id" not in payload
    assert "correlation_id" not in payload
    # Timestamp is ISO-8601 with a trailing Z (not +00:00).
    assert payload["timestamp"].endswith("Z"), payload["timestamp"]
    # Round-trips through JSON (no weird types snuck in).
    assert json.loads(json.dumps(payload))


def test_audit_event_payload_omits_empty_attrs():
    """Empty attrs dict is not present on the wire — matches Go
    omitempty on map[string]any."""
    event = new_tool_invoked_event(
        tool_name="get_standings",
        actor_type="service",
        actor_id="svc-1",
        client_id="",
        subject_id="",
        decision="allow",
    )
    assert "attrs" not in event.to_json_payload()


def test_audit_event_payload_includes_reason_on_deny():
    """Deny path must carry a stable reason downstream filters can
    aggregate on."""
    event = new_tool_invoked_event(
        tool_name="get_standings",
        actor_type="agent",
        actor_id="agent-123",
        client_id="client-xyz",
        subject_id="user-42",
        decision="deny",
        reason="policy:scope_insufficient",
    )
    payload = event.to_json_payload()
    assert payload["decision"] == "deny"
    assert payload["reason"] == "policy:scope_insufficient"


@pytest.mark.asyncio
async def test_null_sink_emit_is_no_op():
    """NullSink must never raise, never I/O. The default when AUDIT_DSN
    is unset — unconfigured deployments pay zero runtime cost."""
    sink = NullSink()
    event = new_tool_invoked_event(
        tool_name="noop",
        actor_type="",
        actor_id="",
        client_id="",
        subject_id="",
        decision="allow",
    )
    await sink.emit(event)  # no-op; returns None


def test_build_sink_returns_null_when_dsn_unset(monkeypatch):
    """The unconfigured default path."""
    monkeypatch.delenv("AUDIT_DSN", raising=False)
    sink = build_sink()
    assert isinstance(sink, NullSink)


def test_build_sink_returns_postgres_when_dsn_set(monkeypatch):
    """Env-driven dispatch."""
    monkeypatch.setenv("AUDIT_DSN", "postgres://localhost/test")
    sink = build_sink()
    assert isinstance(sink, PostgresSink)


def test_postgres_sink_rejects_empty_dsn():
    """Load-bearing: nil DSN would silently connect to the default
    PGUSER/PGHOST pair. Explicit rejection fails loudly instead."""
    with pytest.raises(ValueError, match="dsn is required"):
        PostgresSink("")


def test_postgres_sink_rejects_invalid_table_name():
    """Table name is interpolated into the INSERT; must match the
    strict identifier regex matching the Go sink's defense."""
    with pytest.raises(ValueError, match="invalid table name"):
        PostgresSink("postgres://localhost/test", table="audit; DROP TABLE events")


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("AUDIT_DSN_TEST"),
    reason="set AUDIT_DSN_TEST to a reachable Postgres DSN to exercise the live insert path",
)
async def test_postgres_sink_inserts_and_dedupes():
    """Integration test: INSERT + ON CONFLICT DO NOTHING.

    Requires a live Postgres and the ``audit_events`` table (run
    go-platform/audit/durable.Migrate once, or point AUDIT_DSN_TEST
    at a DB where jk-metering already provisioned the schema).
    """
    sink = PostgresSink(os.environ["AUDIT_DSN_TEST"])
    event = new_tool_invoked_event(
        tool_name="integration_test",
        actor_type="service",
        actor_id="pytest",
        client_id="",
        subject_id="",
        decision="allow",
    )
    try:
        await sink.emit(event)
        # Replay must silently dedupe on event_id (ULID collision is
        # impossible but ON CONFLICT path is still the correctness
        # guarantee for retries).
        await sink.emit(event)
    finally:
        await sink.close()
