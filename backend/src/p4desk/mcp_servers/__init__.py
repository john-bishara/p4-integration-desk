"""Read-only MCP diagnostic servers (DESIGN §11). Run each with `python -m p4desk.mcp_servers.<name>` (stdio)."""

LEAK_MARKERS = ("demo", "fault", "tok_", "x-p4-")


def is_leaky(value: str) -> bool:
    """True if a string could carry a fault name, a demo-fault header, a token name or a client x-p4-* header."""
    low = value.lower()
    return any(marker in low for marker in LEAK_MARKERS)
