"""Audit emitter factory for the composition root.

Reads the ECNL_AUDIT_* env envelope and returns either a
:class:`PostgresAuditEmitter` (when configured) or a
:class:`NoopAuditEmitter` (when not). Exposes the pool handle on
the configured path so :func:`ecnl.server.main` can close it on
shutdown — asyncpg's pool holds background tasks that need explicit
teardown.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import asyncpg

from .emitter import AuditEmitter, NoopAuditEmitter
from .postgres import DEFAULT_TABLE, PostgresAuditEmitter

logger = logging.getLogger(__name__)

# Service name stamped on every emitted event's ``service`` field.
# Matches the Fly app name so operators grepping jk-metering logs by
# service land on the right rows. Overridable via ECNL_AUDIT_SERVICE
# for staging deploys that run under a non-default app name.
DEFAULT_SERVICE_NAME = "jk-mcp-ecnl"


@dataclass(slots=True)
class AuditWiring:
    """Bundle of the emitter + the pool that backs it.

    ``pool`` is ``None`` when the emitter is the NoopEmitter — the
    caller skips the shutdown close call in that case. Keeps the
    server.main shutdown path single-branched rather than re-probing
    the config.
    """

    emitter: AuditEmitter
    service: str
    pool: asyncpg.Pool | None


async def build_audit_wiring() -> AuditWiring:
    """Construct the audit emitter from env vars.

    Env vars:
        ECNL_AUDIT_DSN: Postgres DSN for the shared audit_events
            table. Empty disables emission — the Noop emitter ships.
        ECNL_AUDIT_TABLE: Override the table name. Default
            ``audit_events`` (matches go-platform/audit/durable).
        ECNL_AUDIT_SERVICE: Override the service field on emitted
            events. Default ``jk-mcp-ecnl``.

    Returns:
        An :class:`AuditWiring` carrying the emitter plus the
        asyncpg pool (or ``None`` when audit is disabled).
    """
    dsn = os.environ.get("ECNL_AUDIT_DSN", "")
    service = os.environ.get("ECNL_AUDIT_SERVICE", DEFAULT_SERVICE_NAME)
    if not dsn:
        logger.info("audit: ECNL_AUDIT_DSN unset; using NoopAuditEmitter")
        return AuditWiring(emitter=NoopAuditEmitter(), service=service, pool=None)
    table = os.environ.get("ECNL_AUDIT_TABLE", DEFAULT_TABLE)
    # The pool's ``min_size=1`` guarantees one connection is warm
    # before the first tool dispatch — avoids a cold-start spike on
    # the critical path. ``max_size=5`` caps the back-pressure the
    # emitter can put on Postgres; audit INSERTs are per-request, so
    # even five concurrent connections handle thousands of events per
    # second.
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=5)
    emitter = PostgresAuditEmitter(pool, table=table)
    logger.info("audit: PostgresAuditEmitter wired; table=%s", table)
    return AuditWiring(emitter=emitter, service=service, pool=pool)
