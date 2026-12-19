"""Postgres-backed :class:`AuditEmitter` using asyncpg.

Writes each event as one row in the shared ``audit_events`` table
(same schema go-platform/audit/durable creates: ``event_id TEXT PK,
payload JSONB, created_at TIMESTAMPTZ, consumed_at TIMESTAMPTZ``).
``jk-metering`` polls that table — the emitter does not need to know
about the consumer.

Idempotency is ADR-0018-level: a repeat emission with the same
ULID is a silent no-op via ``ON CONFLICT (event_id) DO NOTHING``.
Combined with the ULID minted at construction time, this gives
end-to-end exactly-once semantics from here through metering through
Lago.
"""

import json
import logging

import asyncpg

from .events import AuditEvent

logger = logging.getLogger(__name__)

# DefaultTable matches go-platform/audit/durable's constant. Overridable
# via the constructor for staging environments running an alternate
# table name.
DEFAULT_TABLE = "audit_events"


class PostgresAuditEmitter:
    """Writes :class:`AuditEvent` instances into ``audit_events``.

    The pool is owned by the caller (composition root) — the emitter
    does not open or close it. One asyncpg pool per process is the
    documented pattern, so the composition root creates one and
    threads it through here.
    """

    def __init__(self, pool: asyncpg.Pool, table: str = DEFAULT_TABLE) -> None:
        """Bind the emitter to ``pool``.

        Args:
            pool: An already-connected asyncpg Pool. Panics via
                :class:`ValueError` on ``None`` — composition errors
                should surface at startup, not at the first emission.
            table: The audit_events table name. Defaults to
                :data:`DEFAULT_TABLE`.

        Raises:
            ValueError: If ``pool`` is ``None`` or ``table`` is empty.
        """
        if pool is None:
            raise ValueError("audit/postgres: pool is required")
        if not table:
            raise ValueError("audit/postgres: table is required")
        self._pool = pool
        self._insert_sql = (
            f"INSERT INTO {table} (event_id, payload) "  # noqa: S608 — table name is validated above and operator-controlled
            "VALUES ($1, $2::jsonb) ON CONFLICT (event_id) DO NOTHING"
        )

    async def emit(self, event: AuditEvent) -> None:
        """Validate and INSERT ``event``. Non-raising — logs on failure.

        The Postgres INSERT runs inline (no background queue). The
        happy-path cost against a local pool is ~1 ms per call,
        which is well under the tool-dispatch budget. If future
        latency telemetry shows the INSERT dominating, a background
        queue is a mechanical wrapper around this emitter.
        """
        try:
            event.validate()
        except ValueError as exc:
            logger.warning("audit: invalid event dropped: %s", exc)
            return
        try:
            await self._pool.execute(self._insert_sql, event.event_id, json.dumps(event.to_payload()))
        except Exception as exc:  # noqa: BLE001 — intentionally swallow transport errors
            # ADR-0018 §durability: a Postgres hiccup must not fail a
            # tool dispatch. jk-metering can replay missed events only
            # for rows that landed, so a lost INSERT is lost billing —
            # operators wire alerting on the error log.
            logger.warning("audit: emit failed for %s: %s", event.event_id, exc)
