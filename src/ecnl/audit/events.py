"""ADR-0018 audit envelope + ULID event_id helper.

Field names mirror ``go-platform/audit.Event`` byte-for-byte so the
JSON payload this module writes into ``audit_events`` is
interchangeable with events minted by the Go services. ``jk-metering``
reads the payload as a JSON blob; the only thing it filters on is
the shape defined here.

This module intentionally has no outbound dependency on ``nwsl.ports``
or ``nwsl.adapters`` — audit is a leaf capability that MCP tool
dispatch depends on, not the other way around.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime

from ulid import ULID

# ADR-0018 contract version. Field additions are non-breaking; a
# rename or removal requires a bump. Matches go-platform/audit's
# SchemaVersion constant so the two emitters stay in lockstep.
SCHEMA_VERSION = "1.0"

# Known event types this package emits. ADR-0018 keeps the enum open;
# ``tool_invoked`` is the initial MCP vocabulary entry.
EVENT_TYPE_TOOL_INVOKED = "tool_invoked"

# ActorType values. Mirror go-platform/audit's set so the JSON
# matches field-for-field; no new value is defined here.
ACTOR_TYPE_AGENT = "agent"
ACTOR_TYPE_USER = "user"
ACTOR_TYPE_SERVICE = "service"

# ResourceKind. Tool-level MCP events are kind "tool" per ADR-0019 §SKU.
RESOURCE_KIND_TOOL = "tool"

# Decision values.
DECISION_ALLOW = "allow"
DECISION_DENY = "deny"


def new_event_id() -> str:
    """Mint a fresh ULID for ``event_id``.

    Returns:
        A 26-character ULID string, globally unique and lexicographically
        time-ordered. ``jk-metering`` uses this value as Lago's
        ``transaction_id`` for exactly-once reconciliation.
    """
    return str(ULID())


@dataclass(slots=True)
class AuditEvent:
    """Structured ADR-0018 envelope.

    Every string field defaults to the empty string so a caller that
    forgets an optional claim does not blow up at validation time —
    the postgres sink's ``json.dumps`` writes the empty strings through,
    and jk-metering treats empty strings and missing fields
    identically. Required fields (``event_id``, ``event_type``,
    ``service``, ``actor_type``, ``actor_id``, ``resource``, ``action``,
    ``decision``, ``timestamp``) are checked by
    :meth:`AuditEvent.validate` before emission.
    """

    event_type: str
    service: str
    actor_type: str
    actor_id: str
    resource: str
    action: str
    decision: str
    schema_version: str = SCHEMA_VERSION
    event_id: str = field(default_factory=new_event_id)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    subject_id: str = ""
    client_id: str = ""
    resource_kind: str = ""
    resource_id: str = ""
    resource_parent: str = ""
    resource_path: str = ""
    reason: str = ""
    attrs: dict[str, object] = field(default_factory=dict)

    def validate(self) -> None:
        """Raise :class:`ValueError` on the first ADR-0018 contract violation.

        Checked before the sink INSERT so an operator-reported bad
        event surfaces near the tool-dispatch site rather than deep in
        asyncpg's error path.
        """
        for name, value in (
            ("event_id", self.event_id),
            ("event_type", self.event_type),
            ("service", self.service),
            ("actor_type", self.actor_type),
            ("actor_id", self.actor_id),
            ("resource", self.resource),
            ("action", self.action),
            ("decision", self.decision),
        ):
            if not value:
                raise ValueError(f"audit: {name} is required")
        if self.timestamp is None:
            raise ValueError("audit: timestamp is required")

    def to_payload(self) -> dict[str, object]:
        """Return the JSON-serialisable payload the sink writes.

        Field names match go-platform/audit's JSON tags one-to-one. The
        timestamp is serialised as an RFC 3339 string in UTC; jk-metering
        treats the ``audit_events.created_at`` column (set by Postgres)
        as the canonical ordering key, so the payload timestamp is
        informational only.
        """
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "timestamp": self.timestamp.isoformat(),
            "service": self.service,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "resource": self.resource,
            "action": self.action,
            "decision": self.decision,
        }
        _put_if_set(payload, "subject_id", self.subject_id)
        _put_if_set(payload, "client_id", self.client_id)
        _put_if_set(payload, "resource_kind", self.resource_kind)
        _put_if_set(payload, "resource_id", self.resource_id)
        _put_if_set(payload, "resource_parent", self.resource_parent)
        _put_if_set(payload, "resource_path", self.resource_path)
        _put_if_set(payload, "reason", self.reason)
        if self.attrs:
            payload["attrs"] = dict(self.attrs)
        return payload


def _put_if_set(target: dict[str, object], key: str, value: str) -> None:
    """Add ``key`` → ``value`` to ``target`` only when ``value`` is truthy.

    Mirrors go-platform/audit's ``omitempty`` JSON tag so the two
    emitters write byte-identical payloads for the same input.
    """
    if value:
        target[key] = value
