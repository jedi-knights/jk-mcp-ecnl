"""Audit emitter protocol + nil-safe default.

The protocol is deliberately tiny — one ``async emit`` method — so
tool dispatch sites can ``await emitter.emit(ev)`` without caring
whether the composition root wired a Postgres sink or the NoopEmitter.
"""

import logging
from typing import Protocol

from .events import AuditEvent

logger = logging.getLogger(__name__)


class AuditEmitter(Protocol):
    """One-method port for emitting ADR-0018 events.

    Implementations MUST validate the envelope before transport (the
    sink-side ``json.dumps`` cannot distinguish an empty required
    field from a well-formed one). Transport errors MUST NOT raise
    out of ``emit``: a Postgres hiccup is not grounds to fail a tool
    dispatch. Log, swallow, continue.
    """

    async def emit(self, event: AuditEvent) -> None:
        """Emit ``event``. Non-raising."""
        ...


class NoopAuditEmitter:
    """Default emitter — discards every event.

    Returned by :func:`ecnl.audit.build_emitter` when no
    ``ECNL_AUDIT_DSN`` is configured. Keeps the tool-dispatch path
    code-identical between deployments that emit audit and those
    that don't, so the only toggle is one env var.
    """

    async def emit(self, event: AuditEvent) -> None:  # noqa: D401 — one-liner.
        """Discard ``event``."""
        return None
