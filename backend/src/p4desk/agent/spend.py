"""Live-triage cost controls (security review M-1). Wired only by `runner.default_deps` in live mode; the benchmark
builds its own `ClaudeClassifier` and never goes through this module.

- `SpendLedger`: a daily spend cap kept in Postgres (`llm_spend`, migration 0007), one row per UTC day for all
  workspaces together ("global") and one per workspace ("ws:<id>"). Before a delivery goes to Claude, the worst case
  of every attempt the classifier may make is reserved under BOTH caps in one transaction (row locks, global first,
  so concurrent workers cannot overshoot); afterwards the reservation is settled down to the metered cost.
- `MeteredClient`: wraps the Anthropic client; each attempt is charged its `usage` at the prices below, or its
  worst case when it raised (it may still have been billed).
- `CostGuard`: the classifier wrapper. Also a fixed-window limit on Claude calls per (workspace, provider) in Redis.
  Over a cap or a limit, or when the ledger or Redis cannot be reached (fail closed), the delivery is not sent to
  Claude: the verdict is `needs_human` / low and unstamped, so the gate always escalates it, and its note carries
  what the rules would have said.

Prices are per model id (`PRICES`: Claude Sonnet 5.5's list prices, the default `ANTHROPIC_MODEL`). A model with no
row is refused (fails closed, like v1's `desk/spend.py` `priced`): its cost could not be bounded, so the caps would
not bite. Using another model means adding its row first.
"""

from __future__ import annotations

import contextvars
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_UP, Decimal
from typing import Any

import structlog
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.agent.classifiers import MAX_ATTEMPTS, ClaudeClassifier, RulesClassifier, _verdict
from p4desk.agent.state import TriageState
from p4desk.core import ratelimit

log = structlog.get_logger(__name__)

GLOBAL_SCOPE = "global"


@dataclass(frozen=True)
class Price:
    """USD per token. Thinking tokens are billed as output."""

    input: float
    output: float
    cache_write: float
    cache_read: float


PRICES: dict[str, Price] = {
    "claude-sonnet-5-5": Price(2.00 / 1_000_000, 10.00 / 1_000_000, 2.50 / 1_000_000, 0.10 / 1_000_000),
}


class UnpricedModel(ValueError):
    """The model has no row in PRICES, so its cost cannot be bounded."""


def priced(model: str) -> bool:
    return model in PRICES


def price(model: str) -> Price:
    try:
        return PRICES[model]
    except KeyError:
        raise UnpricedModel(f"no price for model {model!r} in agent/spend.py PRICES") from None


def worst_case_call_usd(kwargs: dict[str, Any]) -> float:
    """Upper bound for one request: every UTF-8 byte of system + tools + messages counted as an input token at the
    dearest input rate of its model, plus `max_tokens` of output. Tokenizers give well under one token per byte.
    Raises UnpricedModel for a model with no price row."""
    p = price(str(kwargs.get("model") or ""))
    body = json.dumps(
        {k: kwargs.get(k) for k in ("system", "tools", "messages")}, ensure_ascii=False, default=str
    ).encode("utf-8")
    return len(body) * max(p.input, p.cache_write) + int(kwargs.get("max_tokens") or 0) * p.output


def usage_cost_usd(usage: Any, model: str) -> float | None:
    """Cost of a response's `usage` at `model`'s prices; None when it carries no token counts. Raises
    UnpricedModel for a model with no price row."""
    p = price(model)

    def n(key: str) -> int:
        value = getattr(usage, key, None)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    if usage is None or not any(
        isinstance(getattr(usage, k, None), int)
        for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    ):
        return None
    return (
        n("input_tokens") * p.input
        + n("output_tokens") * p.output
        + n("cache_creation_input_tokens") * p.cache_write
        + n("cache_read_input_tokens") * p.cache_read
    )


# Charges of the classify() call running in this task (tenacity's attempts run in the same task).
_charges: contextvars.ContextVar[list[float] | None] = contextvars.ContextVar("llm_charges", default=None)


class _MeteredMessages:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def create(self, **kwargs: Any) -> Any:
        charges = _charges.get()
        try:
            response = await self._inner.create(**kwargs)
        except BaseException:
            if charges is not None:
                charges.append(worst_case_call_usd(kwargs))  # may have been billed: charge the worst case
            raise
        if charges is not None:
            cost = usage_cost_usd(getattr(response, "usage", None), str(kwargs.get("model") or ""))
            charges.append(cost if cost is not None else worst_case_call_usd(kwargs))
        return response


class MeteredClient:
    """An Anthropic client whose `messages.create` charges each attempt to the running `CostGuard.classify`."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.messages = _MeteredMessages(client.messages)


def _usd(value: float) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_UP)


@dataclass(frozen=True)
class Reservation:
    day: date
    workspace_scope: str
    amount: Decimal


class SpendLedger:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], global_cap_usd: float, workspace_cap_usd: float
    ) -> None:
        self._sm = sessionmaker
        self.global_cap = _usd(max(global_cap_usd, 0.0))
        self.workspace_cap = _usd(max(workspace_cap_usd, 0.0))

    async def reserve(self, workspace_id: uuid.UUID, amount_usd: float, day: date | None = None) -> Reservation | None:
        """Reserve under both caps at once, or nothing. None: a cap would be passed. Raises on database errors."""
        day = day or datetime.now(UTC).date()
        amount = _usd(amount_usd)
        scope = f"ws:{workspace_id}"
        upd = text(
            "UPDATE llm_spend SET spent_usd = spent_usd + :amt, calls = calls + 1 "
            "WHERE day = :day AND scope = :scope AND spent_usd + :amt <= :cap RETURNING spent_usd"
        )
        async with self._sm() as s:
            await s.execute(
                text(
                    "INSERT INTO llm_spend (day, scope, spent_usd, calls) VALUES (:day, :g, 0, 0), (:day, :w, 0, 0) "
                    "ON CONFLICT DO NOTHING"
                ),
                {"day": day, "g": GLOBAL_SCOPE, "w": scope},
            )
            await s.commit()
            ok = True
            for name, cap in ((GLOBAL_SCOPE, self.global_cap), (scope, self.workspace_cap)):  # always global first
                row = (await s.execute(upd, {"amt": amount, "day": day, "scope": name, "cap": cap})).first()
                if row is None:
                    ok = False
                    break
            if not ok:
                await s.rollback()
                return None
            await s.commit()
        return Reservation(day, scope, amount)

    async def settle(self, reservation: Reservation, actual_usd: float) -> None:
        """Give back what the calls did not use (never below zero)."""
        refund = reservation.amount - _usd(min(actual_usd, float(reservation.amount)))
        if refund <= 0:
            return
        async with self._sm() as s:
            await s.execute(
                text(
                    "UPDATE llm_spend SET spent_usd = GREATEST(spent_usd - :refund, 0) "
                    "WHERE day = :day AND scope IN (:g, :w)"
                ),
                {"refund": refund, "day": reservation.day, "g": GLOBAL_SCOPE, "w": reservation.workspace_scope},
            )
            await s.commit()

    async def spent(self, scope: str, day: date | None = None) -> Decimal:
        day = day or datetime.now(UTC).date()
        async with self._sm() as s:
            value = (
                await s.execute(
                    text("SELECT spent_usd FROM llm_spend WHERE day = :day AND scope = :scope"),
                    {"day": day, "scope": scope},
                )
            ).scalar_one_or_none()
        return Decimal(value) if value is not None else Decimal(0)


def llm_rate_key(workspace_id: str, provider: str) -> str:
    return f"ratelimit:llm:{workspace_id}:{provider}"


class CostGuard:
    """Classifier wrapper for the live Claude classifier (see the module docstring). `last_refusal` names why the
    last classify() did not call Claude (None: it did)."""

    def __init__(
        self,
        claude: ClaudeClassifier,
        ledger: SpendLedger,
        redis: Any,
        *,
        rate_limit: int,
        rate_window_s: int,
    ) -> None:
        self._claude = claude
        self._ledger = ledger
        self._redis = redis
        self._rate_limit = rate_limit
        self._rate_window_s = rate_window_s
        self._rules = RulesClassifier()
        self.last_refusal: str | None = None

    async def _refuse(self, state: TriageState, why: str) -> dict[str, Any]:
        self.last_refusal = why
        suggestion = await self._rules.classify(state)
        note = (
            f"Not sent to Claude ({why}); a human must triage. The rules alone suggest "
            f"{suggestion.get('root_cause')} ({suggestion.get('confidence')})."
        )
        log.warning("llm_call_refused", reason=why, delivery_id=state.get("delivery_id"))
        return _verdict("needs_human", "low", [], note=note)  # unstamped: the gate escalates needs_human always

    async def classify(self, state: TriageState) -> dict[str, Any]:
        self.last_refusal = None
        model = str(self._claude.request(state).get("model") or "")
        if not priced(model):  # fail closed before any store is touched (branch review M-A)
            log.error("llm_model_unpriced", model=model[:100])
            return await self._refuse(state, f"no price for model {model[:100]!r}, so its spend cannot be capped")
        try:
            workspace_id = uuid.UUID(str(state.get("workspace_id")))
        except ValueError:  # a state checkpointed before extract recorded it: no ledger row to charge
            return await self._refuse(state, "workspace unknown")
        provider = str((state.get("facts") or {}).get("provider") or "unknown")
        try:
            n, _wait = await ratelimit.hit(self._redis, llm_rate_key(str(workspace_id), provider), self._rate_window_s)
        except (RedisError, OSError) as exc:
            log.error("llm_rate_limit_unavailable", error_type=type(exc).__name__)
            return await self._refuse(state, "rate limit store unavailable")
        if n > self._rate_limit:
            return await self._refuse(state, "Claude call rate limit reached for this workspace and provider")
        worst = MAX_ATTEMPTS * worst_case_call_usd(self._claude.request(state))
        try:
            reservation = await self._ledger.reserve(workspace_id, worst)
        except Exception as exc:  # the ledger cannot be read: fail closed
            log.error("llm_spend_ledger_unavailable", error_type=type(exc).__name__)
            return await self._refuse(state, "spend ledger unavailable")
        if reservation is None:
            return await self._refuse(state, "daily LLM spend cap reached")
        charges: list[float] = []
        token = _charges.set(charges)
        try:
            return await self._claude.classify(state)
        finally:
            _charges.reset(token)
            try:
                await self._ledger.settle(reservation, sum(charges))
            except Exception as exc:  # the reservation stays charged: errs on the side of spending less
                log.error("llm_spend_settle_failed", error_type=type(exc).__name__)
