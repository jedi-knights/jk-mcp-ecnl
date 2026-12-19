"""Audit emission module — ADR-0018 conformance.

Public surface:

- :class:`AuditEvent` — the envelope (matches ``go-platform/audit.Event``
  JSON shape byte-for-byte).
- :class:`Sink` — the protocol an emission target must satisfy.
- :class:`NullSink` — the no-op default (safe when ``AUDIT_DSN`` is unset).
- :class:`PostgresSink` — writes to the shared ``audit_events`` table
  that ``jk-metering`` polls (ADR-0019).
- :func:`build_sink` — reads env config and returns the configured sink.

Tool invocations are the primary emission site (see
:func:`ecnl.adapters.inbound.tools._base._safe_call_authorized`). Every
authorized dispatch fires exactly one event; denied dispatches fire the
same event shape with ``decision="deny"`` and a stable ``reason``.
"""

from .events import AuditEvent, new_tool_invoked_event
from .sink import NullSink, PostgresSink, Sink, build_sink

__all__ = [
    "AuditEvent",
    "NullSink",
    "PostgresSink",
    "Sink",
    "build_sink",
    "new_tool_invoked_event",
]
