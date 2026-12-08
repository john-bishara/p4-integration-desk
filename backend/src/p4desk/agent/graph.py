"""The v2 triage graph:

START → extract → retrieve → diagnose_tools → classify → gate_node
      → (approve: await_approval → finalize | escalate: escalate → finalize) → END

Thread id = delivery id. Every node runs inside `tracing.span(name)`, and after it returns publishes an event
and logs a line with the correlation id. An `interrupt()` propagates untouched (no event until resumed).
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.agent import events, nodes
from p4desk.agent.causes import DEFAULT_REPLY_URL_DOMAINS
from p4desk.agent.classifiers import Classifier
from p4desk.agent.mcp_client import Diagnostics
from p4desk.agent.state import TriageState
from p4desk.core import tracing
from p4desk.rag.embedder import Embedder

log = structlog.get_logger(__name__)

NodeFn = Callable[[TriageState], Awaitable[dict[str, Any]]]


@dataclass
class GraphDeps:
    sessionmaker: async_sessionmaker[AsyncSession]
    embedder: Embedder
    diagnostics: Diagnostics
    classifier: Classifier
    redis: Any
    threshold: float = 0.80  # every classifier except the production LLM one (DESIGN §19)
    llm_threshold: float = 0.70  # verdicts stamped by ClaudeClassifier; calibrated on dev rows (DECISIONS #56)
    reply_url_domains: tuple[str, ...] = DEFAULT_REPLY_URL_DOMAINS  # draft-reply link allowlist (L-13)


def _instrument(name: str, fn: NodeFn, redis: Any) -> NodeFn:
    async def wrapped(state: TriageState) -> dict[str, Any]:
        did = state.get("delivery_id", "")
        bubble: GraphBubbleUp | None = None
        with tracing.span(name, delivery_id=did, correlation_id=state.get("correlation_id")):  # ids only
            try:
                update = await fn(state)
            except GraphBubbleUp as exc:  # interrupt() is control flow, not a failure: end the span normally
                bubble = exc
        if bubble is not None:
            raise bubble
        summary = nodes.summarize(name, update)
        await events.publish(redis, did, {"node": name, "ts": datetime.now(UTC).isoformat(), "summary": summary})
        log.info("triage_node", node=name, delivery_id=did, correlation_id=state.get("correlation_id"), summary=summary)
        return update

    return wrapped


def _with_session(deps: GraphDeps, fn: Callable[..., Awaitable[dict[str, Any]]], **kw: Any) -> NodeFn:
    async def run(state: TriageState) -> dict[str, Any]:
        async with deps.sessionmaker() as session:
            return await fn(state, session=session, **kw)

    return run


def _route(state: TriageState) -> str:
    return "await_approval" if state.get("route") == "approve" else "escalate"


def build_graph(deps: GraphDeps, checkpointer: Any) -> Any:
    """Compile the triage graph with the given checkpointer (InMemorySaver in tests, AsyncPostgresSaver live)."""
    node_fns: dict[str, NodeFn] = {
        "extract": _with_session(deps, nodes.extract),
        "retrieve": _with_session(deps, nodes.retrieve, embedder=deps.embedder),
        "diagnose_tools": functools.partial(nodes.diagnose_tools, diagnostics=deps.diagnostics),
        "classify": functools.partial(
            nodes.classify, classifier=deps.classifier, reply_url_domains=deps.reply_url_domains
        ),
        "gate_node": functools.partial(nodes.gate_node, threshold=deps.threshold, llm_threshold=deps.llm_threshold),
        "await_approval": nodes.await_approval,
        "escalate": nodes.escalate,
        "finalize": _with_session(deps, nodes.finalize),
    }
    g = StateGraph(TriageState)
    for name, fn in node_fns.items():
        node: Any = _instrument(name, fn, deps.redis)  # langgraph's node protocols are stricter than Callable
        g.add_node(name, node)
    g.add_edge(START, "extract")
    g.add_edge("extract", "retrieve")
    g.add_edge("retrieve", "diagnose_tools")
    g.add_edge("diagnose_tools", "classify")
    g.add_edge("classify", "gate_node")
    g.add_conditional_edges("gate_node", _route, ["await_approval", "escalate"])
    g.add_edge("await_approval", "finalize")
    g.add_edge("escalate", "finalize")
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
