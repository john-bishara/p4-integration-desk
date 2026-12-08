"""Run and resume the triage graph on the Postgres checkpointer.

Each call opens its own `AsyncPostgresSaver` connection and compiles a fresh graph, so a resume after a
worker crash needs nothing from the process that hit `interrupt()`: thread id = delivery id is enough.
`saver.setup()` (creates/migrates the checkpoint tables) runs once per process.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command

from p4desk.agent.graph import GraphDeps, build_graph
from p4desk.agent.nodes import resolution_fields
from p4desk.core import tracing
from p4desk.core.config import Settings, csv_set, get_settings, is_dev_or_test
from p4desk.core.logging import bind_correlation_id
from p4desk.db.models import DeliveryStatus
from p4desk.db.repositories import set_delivery_status, set_delivery_status_if, set_delivery_trace_id

log = structlog.get_logger(__name__)

_setup_done: set[str] = set()
_setup_lock = asyncio.Lock()


class NotAwaitingApproval(Exception):
    """The delivery's graph thread has no pending approval interrupt."""


@asynccontextmanager
async def open_saver(conn_string: str) -> AsyncIterator[AsyncPostgresSaver]:
    async with AsyncPostgresSaver.from_conn_string(conn_string) as saver:
        if conn_string not in _setup_done:
            async with _setup_lock:
                if conn_string not in _setup_done:
                    await saver.setup()
                    _setup_done.add(conn_string)
        yield saver


def _config(delivery_id: uuid.UUID) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(delivery_id)}}


def validate_decision(decision: dict[str, Any]) -> dict[str, Any]:
    """Reject a bad decision before it consumes the interrupt (a failure after that would strand the thread)."""
    action = decision.get("action")
    if action not in ("approve", "reject"):
        raise ValueError("decision action must be 'approve' or 'reject'")
    try:
        user_id = str(uuid.UUID(str(decision.get("user_id"))))
    except ValueError as exc:
        raise ValueError("decision user_id must be a UUID") from exc
    edited = decision.get("edited_reply")
    if edited is not None and not isinstance(edited, str):
        raise ValueError("edited_reply must be a string")
    return {"action": action, "edited_reply": edited or None, "user_id": user_id}


class TriageRunner:
    def __init__(self, deps: GraphDeps, checkpoint_url: str) -> None:
        self.deps = deps
        self.checkpoint_url = checkpoint_url

    async def _mark_awaiting(self, delivery_id: uuid.UUID) -> DeliveryStatus:
        async with self.deps.sessionmaker() as s:
            await set_delivery_status(s, delivery_id, DeliveryStatus.awaiting_approval)
            await s.commit()
        return DeliveryStatus.awaiting_approval

    async def _sync_final(self, delivery_id: uuid.UUID, status: DeliveryStatus) -> DeliveryStatus:
        """A finished thread whose row is still `triaging` (e.g. a decision request died after finalize's
        checkpoint) gets the thread's final status; any other row status is left alone."""
        async with self.deps.sessionmaker() as s:
            await set_delivery_status_if(s, delivery_id, status, [DeliveryStatus.triaging])
            await s.commit()
        return status

    async def _record_trace_id(self, delivery_id: uuid.UUID, obs: Any) -> None:
        """Write the top-level triage span's Langfuse trace id onto the delivery row (tracing on only).

        A re-entered run (arq retry) opens a new trace and overwrites the id, so the row names the latest run.
        Best effort: a failed write is logged and never fails the triage (which would trigger an arq retry).
        """
        trace_id = getattr(obs, "trace_id", None)
        if not isinstance(trace_id, str) or not trace_id:
            return
        try:
            async with self.deps.sessionmaker() as s:
                await set_delivery_trace_id(s, delivery_id, trace_id)
                await s.commit()
        except Exception as exc:
            log.warning("trace_id_write_failed", delivery_id=str(delivery_id), error_type=type(exc).__name__)

    async def pending_approval(self, delivery_id: uuid.UUID) -> bool:
        """True while the thread still waits at the approval interrupt (no decision consumed yet)."""
        async with open_saver(self.checkpoint_url) as saver:
            snap = await build_graph(self.deps, saver).aget_state(_config(delivery_id))
            return bool(snap.interrupts)

    async def proposal(self, delivery_id: uuid.UUID) -> dict[str, Any] | None:
        """What an approver is asked to approve: the resolution fields finalize would write with no decision,
        read from the thread waiting at the interrupt. None when no approval is pending."""
        async with open_saver(self.checkpoint_url) as saver:
            snap = await build_graph(self.deps, saver).aget_state(_config(delivery_id))
        if not snap.interrupts or not (snap.values or {}).get("verdict"):
            return None
        return resolution_fields(snap.values)

    async def run_triage(self, delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        """Run to the end or to the approval interrupt.

        Re-entry on the same thread (arq retry, leftover job) never re-runs over existing work: a pending
        approval returns `awaiting_approval`, a finished thread returns its stored final status, and a thread
        that crashed mid-way continues from its last checkpoint. Correlation id: the thread's stored id, else
        the one passed in (the gateway's, carried by the job), else a new one.
        """
        config = _config(delivery_id)
        try:
            async with open_saver(self.checkpoint_url) as saver:
                graph = build_graph(self.deps, saver)
                snap = await graph.aget_state(config)
                cid = bind_correlation_id((snap.values or {}).get("correlation_id") or correlation_id)
                if snap.interrupts:
                    return await self._mark_awaiting(delivery_id)
                if snap.values and not snap.next and snap.values.get("final_status"):
                    return await self._sync_final(delivery_id, DeliveryStatus(snap.values["final_status"]))
                start = None if snap.next else {"delivery_id": str(delivery_id), "correlation_id": cid}
                with tracing.span("triage", delivery_id=str(delivery_id), correlation_id=cid) as obs:
                    await self._record_trace_id(delivery_id, obs)
                    await graph.ainvoke(start, config)
                snap = await graph.aget_state(config)
                if snap.interrupts:
                    return await self._mark_awaiting(delivery_id)
                return DeliveryStatus(snap.values["final_status"])
        finally:
            await asyncio.to_thread(tracing.flush)

    async def resume(self, delivery_id: uuid.UUID, decision: dict[str, Any]) -> DeliveryStatus:
        clean = validate_decision(decision)
        config = _config(delivery_id)
        try:
            async with open_saver(self.checkpoint_url) as saver:
                graph = build_graph(self.deps, saver)
                snap = await graph.aget_state(config)
                cid = bind_correlation_id((snap.values or {}).get("correlation_id"))
                if not snap.interrupts:
                    raise NotAwaitingApproval(str(delivery_id))
                with tracing.span("triage_resume", delivery_id=str(delivery_id), correlation_id=cid):
                    await graph.ainvoke(Command(resume=clean), config)
                snap = await graph.aget_state(config)
                return DeliveryStatus(snap.values["final_status"])
        finally:
            await asyncio.to_thread(tracing.flush)


# ---------- process-wide default runner (worker / API) ----------

_default: TriageRunner | None = None


def configure(runner: TriageRunner | None) -> None:
    global _default
    _default = runner


LIVE_CLIENT_TIMEOUT_S = 60.0  # x3 tenacity attempts stays under the worker's TRIAGE_TIMEOUT_S (240 s)


def inspector_database_url(settings: Settings) -> str | None:
    """The URL the provider-inspector child gets (L-6). None: the inspector stays off (production without
    INSPECTOR_DATABASE_URL), so it never runs with the read-write role."""
    if settings.inspector_database_url:
        return settings.inspector_database_url
    if is_dev_or_test(settings):
        log.warning("inspector_uses_app_database_url", app_env=settings.app_env)
        return settings.database_url
    log.error("inspector_database_url_missing", hint="set INSPECTOR_DATABASE_URL to a read-only role")
    return None


def default_deps(settings: Settings, sessionmaker: Any = None, redis: Any = None) -> GraphDeps:
    """Production wiring (worker and API).

    - Diagnostics: real MCP over stdio, one long-lived child process per server, opened on first use and closed
      by the owner's shutdown hook (`DiagnosticsClient`, DECISIONS #61). The probe child gets mcp's allow-listed
      environment plus NET_PROBE_ALLOWED_PORTS; the inspector child gets only DATABASE_URL (see below).
      `InProcessDiagnostics` is for tests and the benchmark.
    - Classifier: Claude only when llm_mode == "live" and a key is configured (env or .env), and never for a
      delivery whose signature failed (`UnsignedUsesRules`); "replay" has no v2 cassettes yet (DESIGN §9), so it
      falls back to the rules classifier, never a live call. Live Claude runs behind `CostGuard` (M-1): a daily
      spend cap in Postgres (global and per workspace) and a call limit per (workspace, provider); over either, or
      if they cannot be checked, the delivery goes to a human without a Claude call.
    - Inspector child: connects with INSPECTOR_DATABASE_URL (a read-only role, L-6). Without it, APP_ENV=test/dev
      fall back to DATABASE_URL with a warning; production leaves the inspector off (its calls are tool_errors).
    """
    from redis.asyncio import Redis

    from p4desk.agent.classifiers import Classifier, ClaudeClassifier, RulesClassifier, UnsignedUsesRules
    from p4desk.agent.mcp_client import DiagnosticsClient
    from p4desk.db.session import make_engine, make_sessionmaker
    from p4desk.rag.embedder import make_embedder

    sm = sessionmaker or make_sessionmaker(make_engine(settings.database_url))
    redis = redis if redis is not None else Redis.from_url(settings.redis_url)
    inspector_url = inspector_database_url(settings)
    classifier: Classifier = RulesClassifier()
    if settings.llm_mode == "live" and settings.anthropic_api_key:
        import anthropic

        from p4desk.agent.spend import CostGuard, MeteredClient, SpendLedger

        client = anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key, max_retries=0, timeout=LIVE_CLIENT_TIMEOUT_S
        )  # tenacity owns the retries
        ledger = SpendLedger(sm, settings.llm_daily_cap_usd, settings.llm_workspace_daily_cap_usd)
        classifier = CostGuard(
            ClaudeClassifier(MeteredClient(client), settings.anthropic_model),
            ledger,
            redis,
            rate_limit=settings.llm_rate_limit,
            rate_window_s=settings.llm_rate_window_s,
        )
    elif settings.llm_mode != "off":
        log.warning("claude_classifier_unavailable", llm_mode=settings.llm_mode, using="rules")
    return GraphDeps(
        sessionmaker=sm,
        embedder=make_embedder(settings),
        diagnostics=DiagnosticsClient(
            python=sys.executable,
            database_url=inspector_url,
            inspector_enabled=inspector_url is not None,
            net_probe_allowed_ports=settings.net_probe_allowed_ports,
        ),
        classifier=UnsignedUsesRules(classifier),  # every mode, so every unsigned incident carries the same note
        redis=redis,
        threshold=settings.confidence_threshold,
        llm_threshold=settings.llm_confidence_threshold,
        reply_url_domains=tuple(csv_set(settings.reply_url_allowed_domains)),
    )


def get_runner() -> TriageRunner:
    global _default
    if _default is None:
        settings = get_settings()
        _default = TriageRunner(default_deps(settings), settings.checkpoint_database_url)
    return _default


async def run_triage(delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
    return await get_runner().run_triage(delivery_id, correlation_id)


async def resume(delivery_id: uuid.UUID, decision: dict[str, Any]) -> DeliveryStatus:
    return await get_runner().resume(delivery_id, decision)
