"""Audit sinks — targets an :class:`AuditEvent` is emitted to.

Two implementations:

- :class:`NullSink` — no-op. The default when ``AUDIT_DSN`` is unset.
  Keeps the hot path free of Postgres I/O and preserves backwards
  compatibility with every existing operator-runbook step.

- :class:`PostgresSink` — writes to the shared ``audit_events`` table
  (schema defined by ``go-platform/audit/durable``). Matches
  ``jk-metering``'s poll path on the other side of the pipeline.

Emission is synchronous-in-request-path with a bounded per-event
timeout. ADR-0019 argues for this over a buffered background queue:
at-least-once delivery requires the row to be durably persisted
before the response goes out, so the shim can poll it rather than
racing a buffer. The default 2-second timeout matches the Go
``DEFAULT_WRITE_TIMEOUT``.

Environment variables (:func:`build_sink`):

- ``AUDIT_DSN`` — Postgres DSN. Empty → :class:`NullSink`.
- ``AUDIT_TABLE`` — table name. Defaults to ``audit_events``; must match
  whatever ``jk-metering`` polls.
- ``AUDIT_WRITE_TIMEOUT_SECONDS`` — override the per-event timeout.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Protocol

from .events import AuditEvent

logger = logging.getLogger(__name__)

# Matches the validateIdentifier rule from go-platform/audit/durable so
# the table name can't smuggle SQL even if AUDIT_TABLE is mis-configured.
# Postgres identifiers are 1-63 chars, leading letter/underscore, then
# letters/digits/underscores.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

DEFAULT_TABLE = "audit_events"
DEFAULT_WRITE_TIMEOUT_SECONDS = 2.0


class Sink(Protocol):
    """Async protocol a :class:`AuditEvent` emitter satisfies.

    ``emit`` returns normally on success and raises on failure. The
    caller decides whether a failed emission should bubble up (strict
    mode) or be logged and swallowed (default: visible, non-blocking) —
    see :func:`ecnl.adapters.inbound.tools._base._safe_call_authorized`
    for the one swallow site.
    """

    async def emit(self, event: AuditEvent) -> None: ...


class NullSink:
    """No-op sink. Default when audit emission is not configured.

    ``emit`` returns immediately so unconfigured deployments pay no
    runtime cost beyond a vtable dispatch.
    """

    async def emit(self, event: AuditEvent) -> None:  # noqa: ARG002 - interface contract
        return None


class PostgresSink:
    """Postgres-backed sink writing to the shared ``audit_events`` table.

    Mirrors the ``INSERT ... ON CONFLICT (event_id) DO NOTHING`` shape
    from ``go-platform/audit/durable`` so a replayed event (same ULID)
    is silently deduplicated — the Go sink and this Python sink are
    interchangeable on the write side.

    The connection is lazy: the pool is built on first :meth:`emit`
    call so a process that never emits an event (test harness, stdio
    transport with no traffic) pays no connect cost. Pool construction
    is guarded by an asyncio.Lock so concurrent first-emissions do not
    double-connect.
    """

    def __init__(
        self,
        dsn: str,
        *,
        table: str = DEFAULT_TABLE,
        write_timeout_seconds: float = DEFAULT_WRITE_TIMEOUT_SECONDS,
    ) -> None:
        if not dsn:
            raise ValueError("PostgresSink: dsn is required")
        if not _IDENT_RE.match(table):
            raise ValueError(f"PostgresSink: invalid table name: {table!r}")
        self._dsn = dsn
        self._table = table
        self._write_timeout = write_timeout_seconds
        self._pool: Any = None  # asyncpg.Pool once initialized
        self._lock: Any = None  # asyncio.Lock, created lazily
        # `#nosec` check: SQL is built with f-string but the table name
        # is validated above against a strict identifier regex, matching
        # the Go sink's defense.
        self._insert_sql = (
            f"INSERT INTO {self._table} (event_id, payload) VALUES ($1, $2::jsonb) ON CONFLICT (event_id) DO NOTHING"
        )

    async def emit(self, event: AuditEvent) -> None:
        pool = await self._ensure_pool()
        import asyncio

        payload = json.dumps(event.to_json_payload(), separators=(",", ":"))
        try:
            async with asyncio.timeout(self._write_timeout):
                async with pool.acquire() as conn:
                    await conn.execute(self._insert_sql, event.event_id, payload)
        except Exception:
            # Surface for the caller to decide — the default emission
            # site logs-and-swallows; strict callers can re-raise.
            raise

    async def _ensure_pool(self) -> Any:
        import asyncio

        if self._pool is not None:
            return self._pool
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._pool is None:
                # Imported lazily so a deployment that never emits
                # (NullSink only) doesn't need asyncpg installed. The
                # dependency is declared in pyproject for the prod path.
                import asyncpg  # noqa: PLC0415 - lazy by design

                self._pool = await asyncpg.create_pool(
                    self._dsn,
                    min_size=1,
                    max_size=4,
                    command_timeout=self._write_timeout,
                )
        return self._pool

    async def close(self) -> None:
        """Close the underlying pool. No-op when the pool was never
        built (NullSink-equivalent runtime path)."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def build_sink() -> Sink:
    """Build the sink the composition root wires into every tool dispatch.

    Returns :class:`NullSink` when ``AUDIT_DSN`` is unset — the safe
    default for stdio deployments and operator laptops. Returns a
    :class:`PostgresSink` when the DSN is present; the shared
    ``audit_events`` table is the destination, matching ADR-0019.
    """
    dsn = os.environ.get("AUDIT_DSN", "").strip()
    if not dsn:
        logger.info("audit: AUDIT_DSN not set — using NullSink (no audit emission)")
        return NullSink()
    table = os.environ.get("AUDIT_TABLE", DEFAULT_TABLE).strip() or DEFAULT_TABLE
    timeout_s = _parse_timeout(os.environ.get("AUDIT_WRITE_TIMEOUT_SECONDS"))
    logger.info("audit: PostgresSink enabled (table=%s, timeout=%.2fs)", table, timeout_s)
    return PostgresSink(dsn, table=table, write_timeout_seconds=timeout_s)


def _parse_timeout(raw: str | None) -> float:
    if not raw:
        return DEFAULT_WRITE_TIMEOUT_SECONDS
    try:
        v = float(raw)
    except ValueError:
        logger.warning("audit: AUDIT_WRITE_TIMEOUT_SECONDS=%r is not a float; using default", raw)
        return DEFAULT_WRITE_TIMEOUT_SECONDS
    if v <= 0:
        logger.warning("audit: AUDIT_WRITE_TIMEOUT_SECONDS=%s must be > 0; using default", v)
        return DEFAULT_WRITE_TIMEOUT_SECONDS
    return v
