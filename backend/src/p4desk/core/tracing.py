"""Optional Langfuse tracing (DESIGN §5). No keys → every span is a no-op and nothing is constructed.

Uses the Langfuse SDK's `start_as_current_observation(as_type="span", name=...)` context manager.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from p4desk.core.config import get_settings

_client: Any = None  # tests inject a fake here; production builds it lazily from settings


def keys_configured() -> bool:
    s = get_settings()
    return bool(s.langfuse_public_key and s.langfuse_secret_key and s.langfuse_host)


def enabled() -> bool:
    return _client is not None or keys_configured()


def _get_client() -> Any:
    global _client
    if _client is None and enabled():
        from langfuse import Langfuse

        s = get_settings()
        _client = Langfuse(public_key=s.langfuse_public_key, secret_key=s.langfuse_secret_key, base_url=s.langfuse_host)
    return _client


@contextmanager
def span(name: str, **metadata: Any) -> Iterator[Any]:
    client = _get_client()
    if client is None:
        yield None
        return
    with client.start_as_current_observation(as_type="span", name=name, metadata=metadata or None) as obs:
        yield obs


def flush() -> None:
    if _client is not None:
        _client.flush()
