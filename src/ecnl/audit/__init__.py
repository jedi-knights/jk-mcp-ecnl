"""ADR-0018 audit emission for the ECNL MCP server.

Emits one event per tool-invocation authorization decision (allow +
deny) at the boundary of :func:`nwsl.adapters.inbound.tools._base._authorize_tool`.
Events land in the shared ``audit_events`` Postgres table that
``jk-metering`` polls — same schema go-platform/audit/durable writes
to, so the metering pipeline consumes rows minted here without a
schema change or a code change on the metering side.

The emitter interface is intentionally small (one async method). A
nil-safe NoopEmitter is the default, so stdio deployments and
operator installs without ``ECNL_AUDIT_DSN`` degrade to "no audit"
rather than failing dispatch. The Postgres sink is opt-in and sits
on asyncpg.
"""

from .emitter import AuditEmitter, NoopAuditEmitter
from .events import AuditEvent, new_event_id

__all__ = ["AuditEmitter", "AuditEvent", "NoopAuditEmitter", "new_event_id"]
