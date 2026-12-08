"""Cost meter for the paid `claude_v2` benchmark engine.

`MeteredClient` wraps an Anthropic client's `messages.create`. Before every attempt (tenacity retries included)
it refuses with `CostCapReached` if spent + the attempt's worst-case cost would exceed the cap. After it, it
adds the response's `usage` priced at Claude Sonnet 5.5 rates. An attempt that raises (timeout, 5xx) has no
visible usage and may still be billed, so it is charged at its worst-case estimate.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

# Claude Sonnet 5.5 (claude-sonnet-5-5), USD per token. Thinking tokens are billed as output.
PRICE_INPUT = 2.00 / 1_000_000
PRICE_OUTPUT = 10.00 / 1_000_000
PRICE_CACHE_WRITE = 2.50 / 1_000_000  # 1.25x input
PRICE_CACHE_READ = 0.10 / 1_000_000
PRICES_PER_MTOK = {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10}
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


class CostCapReached(Exception):
    """The next call could take the run over --max-cost-usd; nothing was sent."""


def _tokens(usage: Any, key: str) -> int:
    value = getattr(usage, key, None)
    return int(value) if isinstance(value, int) else 0


def usage_dict(usage: Any) -> dict[str, int]:
    return {k: _tokens(usage, k) for k in USAGE_KEYS}


def cost_usd(usage: Any) -> float:
    u = usage_dict(usage)
    return (
        u["input_tokens"] * PRICE_INPUT
        + u["output_tokens"] * PRICE_OUTPUT
        + u["cache_creation_input_tokens"] * PRICE_CACHE_WRITE
        + u["cache_read_input_tokens"] * PRICE_CACHE_READ
    )


def max_call_estimate(kwargs: dict[str, Any]) -> float:
    """Worst-case cost of one request: every UTF-8 byte of system + tools + messages counted as an input token
    priced as a cache write (the dearest input rate), plus max_tokens of output. Real tokenizers give well
    under one token per byte, so this over-estimates on purpose."""
    body = json.dumps(
        {k: kwargs.get(k) for k in ("system", "tools", "messages")}, ensure_ascii=False, default=str
    ).encode("utf-8")
    return len(body) * PRICE_CACHE_WRITE + int(kwargs.get("max_tokens") or 0) * PRICE_OUTPUT


class _Messages:
    def __init__(self, owner: MeteredClient) -> None:
        self._owner = owner

    async def create(self, **kwargs: Any) -> Any:
        return await self._owner._create(**kwargs)


class MeteredClient:
    def __init__(
        self,
        inner: Any,
        cap_usd: float,
        max_call_estimate: Callable[[dict[str, Any]], float] = max_call_estimate,
    ) -> None:
        self._inner = inner
        self.cap_usd = cap_usd
        self._estimate = max_call_estimate
        self.spent_usd = 0.0
        self.records: list[dict[str, Any]] = []
        self.max_estimate_seen = 0.0
        self.messages = _Messages(self)

    async def _create(self, **kwargs: Any) -> Any:
        estimate = self._estimate(kwargs)
        self.max_estimate_seen = max(self.max_estimate_seen, estimate)
        if self.spent_usd + estimate > self.cap_usd:
            raise CostCapReached(
                f"spent ${self.spent_usd:.4f} + next-call worst case ${estimate:.4f} > cap ${self.cap_usd:.2f}"
            )
        try:
            response = await self._inner.messages.create(**kwargs)
        except BaseException as exc:
            self.spent_usd += estimate
            self.records.append(
                {**dict.fromkeys(USAGE_KEYS, 0), "cost_usd": round(estimate, 6), "stop_reason": None,
                 "error": type(exc).__name__, "usage_unknown": True}
            )  # fmt: skip
            raise
        usage = getattr(response, "usage", None)
        cost = cost_usd(usage)
        self.spent_usd += cost
        self.records.append(
            {**usage_dict(usage), "cost_usd": round(cost, 6), "stop_reason": getattr(response, "stop_reason", None),
             "error": None, "usage_unknown": usage is None}
        )  # fmt: skip
        return response

    def totals(self) -> dict[str, Any]:
        out: dict[str, Any] = {k: sum(r[k] for r in self.records) for k in USAGE_KEYS}
        out["calls"] = len(self.records)
        out["failed_attempts"] = sum(1 for r in self.records if r["error"])
        out["total_usd"] = round(self.spent_usd, 6)
        return out
