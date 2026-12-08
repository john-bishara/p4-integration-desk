"""Exercise 6: ARQ retry with linear backoff.

Inside a job, a failure on try N (< max_tries) should raise arq.Retry(defer=N * 10);
on the final try mark the delivery failed and re-raise.
"""

from collections.abc import Awaitable, Callable
from typing import Any


async def run_with_retry(
    ctx: dict[str, Any], work: Callable[[], Awaitable[str]], mark_failed: Callable[[], Awaitable[None]]
) -> str:
    """Run `work`; on error retry via arq.Retry until ctx['job_try'] reaches 4, then mark_failed and re-raise."""
    raise NotImplementedError
