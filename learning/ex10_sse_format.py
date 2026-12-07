"""Exercise 10: the Server-Sent Events wire format.

Write `format_event` so that it returns one SSE frame as text:
- an optional `event: <name>` line,
- one `data: <line>` per line of `data` (a multi-line string becomes several data lines),
- an optional `retry: <ms>` line,
- and a blank line that ends the frame (the frame ends with "\n\n").
Then write `heartbeat`, which returns a comment frame (a line starting with ":") that clients ignore.
"""


def format_event(data: str, event: str | None = None, retry_ms: int | None = None) -> str:
    raise NotImplementedError


def heartbeat(text: str = "heartbeat") -> str:
    raise NotImplementedError
