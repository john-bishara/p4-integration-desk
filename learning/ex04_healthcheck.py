"""Exercise 04: readiness probe.

Implement `probe` so a dependency check never hangs the health endpoint:
await `check()` but give up after `timeout_s` seconds and report False.
Any exception raised by `check` also means False.
"""

from collections.abc import Awaitable, Callable


async def probe(check: Callable[[], Awaitable[object]], timeout_s: float) -> bool:
    """Return True iff check() finishes in time without raising."""
    raise NotImplementedError
