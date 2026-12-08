"""Exercise 9: LangGraph human-in-the-loop with interrupt() and Command(resume=...).

Build a two-node graph: `draft` writes {"reply": "draft"}, then `approve` calls
`interrupt({"reply": state["reply"]})` and stores the resumed value under "decision".
Compile it with the given checkpointer, run it on thread `thread_id` until it pauses,
then resume with `Command(resume=decision)` and return the final state.
Remember: the interrupted node re-runs from its first line on resume.
"""

from typing import Any


async def run_with_approval(checkpointer: Any, thread_id: str, decision: str) -> dict[str, Any]:
    """Returns {"reply": "draft", "decision": decision} after one pause and one resume."""
    raise NotImplementedError
