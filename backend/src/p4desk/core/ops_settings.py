"""Operational knobs read straight from the environment (kept out of `core.config.Settings` on purpose).

- `HEALTHY_SHORT_CIRCUIT` (default on): a correctly signed delivery with no failure signal gets the terminal
  status `healthy` in the worker without entering the triage graph (DECISIONS, DESIGN §20). Set to 0 to triage
  every delivery again.
- `WEBHOOK_SECRET_CACHE_TTL_S` (default 30): how long the gateway keeps a decrypted webhook secret in process
  memory. 0 disables the cache. A signature that fails against a cached secret is always re-checked against a
  fresh read, so a rotated secret takes effect at once.
"""

from __future__ import annotations

import os

_FALSE = {"0", "false", "no", "off"}


def healthy_short_circuit() -> bool:
    return os.environ.get("HEALTHY_SHORT_CIRCUIT", "1").strip().lower() not in _FALSE


def webhook_secret_cache_ttl_s() -> float:
    raw = os.environ.get("WEBHOOK_SECRET_CACHE_TTL_S", "30").strip()
    try:
        value = float(raw)
    except ValueError:
        return 30.0
    return max(value, 0.0)
