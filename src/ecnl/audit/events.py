"""ADR-0018 audit envelope.

Mirrors ``go-platform/audit.Event`` byte-for-byte on the wire. JSON keys
are ``lower_snake_case`` so the metering shim (``jk-metering``) can
deserialize events into Lago properties regardless of which service
emitted them.

The dataclass is intentionally plain — no validation at construction,
no Pydantic — because the hot-path cost per invocation matters. A
one-shot :meth:`AuditEvent.to_json_payload` is the only serialization
surface; it produces the dict the ``audit_events.payload JSONB`` column
expects.

ULID generation is stdlib-only (no new dependency). The implementation
is standard Crockford base32 + 48-bit millisecond timestamp + 80-bit
random — the same shape ``oklog/ulid`` produces, which is what Go's
``audit.Event.EventID`` carries today, so IDs round-trip between the
Go and Python services identically.
"""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# Current contract version. Must match
# ``github.com/jedi-knights/go-platform/audit.SchemaVersion`` — a mismatch
# means one side has evolved the envelope without the other.
SCHEMA_VERSION = "1.0"

# Crockford base32 alphabet, used by ULID per the spec.
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_ulid() -> str:
    """Return a 26-char Crockford-base32 ULID.

    The first 10 characters encode the current millisecond wall-clock
    time; the remaining 16 encode 80 random bits. Two ULIDs minted in
    the same millisecond sort by their random suffix — safe for
    ``audit_events.event_id`` being a primary key because a collision
    would require both the same millisecond AND the same 80-bit random
    tail (practically impossible in a single-process emitter).
    """
    now_ms = int(time.time() * 1000)
    rand = secrets.token_bytes(10)
    # 48-bit timestamp + 80-bit random = 128 bits = 26 base32 chars.
    raw = now_ms.to_bytes(6, "big") + rand
    out: list[str] = []
    bits = 0
    buf = 0
    for byte in raw:
        buf = (buf << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            out.append(_CROCKFORD[(buf >> bits) & 0x1F])
    if bits > 0:
        out.append(_CROCKFORD[(buf << (5 - bits)) & 0x1F])
    return "".join(out)[:26]


@dataclass
class AuditEvent:
    """ADR-0018 envelope. Field names mirror the Go struct; see
    ``go-platform/audit/audit.go`` for the authoritative definition.

    Optional fields default to empty strings or ``None`` — the JSON
    payload emits only populated values (matching the ``omitempty``
    tags on the Go side) so downstream parsers see the same shape
    whichever service emitted.
    """

    event_id: str
    event_type: str
    timestamp: datetime
    service: str
    actor_type: str
    actor_id: str
    resource: str
    action: str
    decision: str
    resource_kind: str = ""
    resource_id: str = ""
    resource_parent: str = ""
    resource_path: str = ""
    subject_id: str = ""
    client_id: str = ""
    trace_id: str = ""
    correlation_id: str = ""
    reason: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)

    def to_json_payload(self) -> dict[str, Any]:
        """Return the dict the ``audit_events.payload`` JSONB column expects.

        Populated fields only (omitempty semantics). ``timestamp`` is
        serialized as an ISO-8601 string with millisecond precision in UTC
        to match the Go ``time.Time`` default encoding.
        """
        ts = self.timestamp.astimezone(UTC)
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "timestamp": ts.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "service": self.service,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "resource": self.resource,
            "action": self.action,
            "decision": self.decision,
        }
        # Optional fields — only emit when non-empty, matching the Go
        # `omitempty` tags on the sibling struct. Keeps the JSONB
        # payload shape identical across emitters.
        _add_if_set(payload, "resource_kind", self.resource_kind)
        _add_if_set(payload, "resource_id", self.resource_id)
        _add_if_set(payload, "resource_parent", self.resource_parent)
        _add_if_set(payload, "resource_path", self.resource_path)
        _add_if_set(payload, "subject_id", self.subject_id)
        _add_if_set(payload, "client_id", self.client_id)
        _add_if_set(payload, "trace_id", self.trace_id)
        _add_if_set(payload, "correlation_id", self.correlation_id)
        _add_if_set(payload, "reason", self.reason)
        if self.attrs:
            payload["attrs"] = self.attrs
        return payload


def _add_if_set(payload: dict[str, Any], key: str, value: str) -> None:
    """Add key only when value is a non-empty string — matches Go omitempty."""
    if value:
        payload[key] = value


# Default service name baked onto every AuditEvent emitted from this
# process. Overridable via the AUDIT_SERVICE env var so a renamed
# deployment (e.g. jk-mcp-ecnl-prod vs jk-mcp-ecnl-stage) tags events
# correctly without a code change.
DEFAULT_SERVICE = os.environ.get("AUDIT_SERVICE", "jk-mcp-ecnl")


def new_tool_invoked_event(
    *,
    tool_name: str,
    actor_type: str,
    actor_id: str,
    client_id: str,
    subject_id: str,
    decision: str,
    reason: str = "",
    service: str = DEFAULT_SERVICE,
    attrs: dict[str, Any] | None = None,
) -> AuditEvent:
    """Build an ADR-0018-compliant ``tool_invoked`` event.

    Populates the resource-taxonomy fields (``resource``,
    ``resource_kind``, ``resource_id``, ``resource_parent``,
    ``resource_path``) consistently with the identity-platform-go
    services so Lago billable-metric filters on ``resource_parent`` or
    ``resource_kind`` match across the fleet without per-service
    adjustments.
    """
    return AuditEvent(
        event_id=new_ulid(),
        event_type="tool_invoked",
        timestamp=datetime.now(UTC),
        service=service,
        actor_type=actor_type,
        actor_id=actor_id,
        subject_id=subject_id,
        client_id=client_id,
        resource=f"tool:{tool_name}",
        resource_kind="tool",
        resource_id=tool_name,
        resource_parent=service,
        resource_path=f"{service}/tool/{tool_name}",
        action="invoke",
        decision=decision,
        reason=reason,
        attrs=attrs or {},
    )
