"""Exercise 14: decide whether a paid benchmark may make its next model call.

Prices (USD per million tokens, Claude Sonnet 5.5): input 2.00, output 10.00, cache write 2.50, cache read 0.10.
`call_cost` prices one response's usage dict (missing or None counts are 0).
`may_call` is True only if spent + worst_case_next <= cap. The worst case for the next call is computed BEFORE
the call: you cannot know its real usage until you have already paid for it.
Why check before, not after: a check after the call lets the last call overshoot the cap.
"""


def call_cost(usage: dict[str, int | None]) -> float:
    """call_cost({"input_tokens": 1_000_000, "output_tokens": 0}) -> 2.0"""
    raise NotImplementedError


def may_call(spent: float, worst_case_next: float, cap: float) -> bool:
    """may_call(3.47, 0.04, 3.50) -> False"""
    raise NotImplementedError
