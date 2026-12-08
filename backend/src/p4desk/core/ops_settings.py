"""Operational knobs. Each is read from the process environment first (live, so an operator or a test can flip it
without a restart), else from `Settings`, which also reads the repo-root `.env`. So the same `.env` line works
under Compose (`env_file` puts it in the environment) and for a local `uv run arq ...` / `uvicorn` (pydantic reads
the file). An unparseable environment value falls back to the default.

- `HEALTHY_SHORT_CIRCUIT` (default on): a correctly signed delivery with none of the known failure signals gets the
  terminal status `healthy` in the worker without entering the triage graph (DECISIONS #58, DESIGN §20). Set to 0
  to triage every delivery again.
- `WEBHOOK_SECRET_CACHE_TTL_S` (default 30): how long the gateway keeps a decrypted webhook secret in process
  memory. 0 disables the cache. A signature that fails against a cached secret is re-checked against a fresh
  read, so a NEW secret works on its first post; but a cached secret that still verifies is not re-read, so after
  a rotation the OLD secret keeps verifying for up to this TTL in every process that had cached it.
- `GITHUB_BODY_DEDUPE` (default on): the gateway answers `duplicate` to a correctly signed GitHub body it accepted in
  the last 24 h under another `X-GitHub-Delivery` (L-2 / M-1). Set to 0 only for a harness that reuses bodies.
- `MCP_CALL_DEADLINE_S` (default 30): one overall deadline per diagnostic tool call in `DiagnosticsClient`,
  covering the wait for another caller's start-up, the start-up, the call and its single retry (DECISIONS #63).
"""

from __future__ import annotations

import os

from p4desk.core.config import get_settings

_FALSE = {"0", "false", "no", "off"}


def _env(name: str) -> str | None:
    raw = os.environ.get(name)
    return raw.strip() if raw is not None else None


def _float(name: str, fallback: float, default: float) -> float:
    raw = _env(name)
    if raw is None:
        return max(fallback, 0.0)
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return default


def healthy_short_circuit() -> bool:
    raw = _env("HEALTHY_SHORT_CIRCUIT")
    if raw is None:
        return bool(get_settings().healthy_short_circuit)
    return raw.lower() not in _FALSE


def github_body_dedupe() -> bool:
    raw = _env("GITHUB_BODY_DEDUPE")
    if raw is None:
        return bool(get_settings().github_body_dedupe)
    return raw.lower() not in _FALSE


def webhook_secret_cache_ttl_s() -> float:
    return _float("WEBHOOK_SECRET_CACHE_TTL_S", get_settings().webhook_secret_cache_ttl_s, 30.0)


def mcp_call_deadline_s() -> float:
    return _float("MCP_CALL_DEADLINE_S", get_settings().mcp_call_deadline_s, 30.0)
