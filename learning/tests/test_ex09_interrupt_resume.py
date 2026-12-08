from langgraph.checkpoint.memory import InMemorySaver

from learning.ex09_interrupt_resume import run_with_approval


async def test_run_with_approval() -> None:
    out = await run_with_approval(InMemorySaver(), "t-1", "approve")
    assert out == {"reply": "draft", "decision": "approve"}
