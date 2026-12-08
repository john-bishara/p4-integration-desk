"""Confidence gate (DESIGN §7, calibrated in §19): levels map to 0.4/0.7/0.9; below the threshold, needs_human,
or an ambiguous GitHub API 404 → escalate.

- Threshold per classifier (DECISIONS #56): a verdict stamped by the production LLM classifier (`CLAUDE`) is
  judged against `llm_threshold` (default 0.70, i.e. `medium` approves); every other verdict (rules, unsigned
  deliveries answered by the rules, benchmark-only v1 engines, anything unstamped) against `threshold` (0.80).
  The stamp is set in code by the classifier, never read from model output.
- Draft-reply flags (L-13, DECISIONS #74), for every classifier: a reply flagged by `causes.check_reply` (a URL
  outside the allowed provider domains, or over the length cap) always escalates.
- GitHub API 404 rule (DECISIONS #57, hardened in #66), for every classifier: GitHub's REST API answers 404,
  not 403, when the token cannot see a resource, so a 404 from a GitHub API call cannot tell a wrong URL from
  missing access or a private resource. A `wrong_endpoint` verdict resting only on such a record (or on one whose
  status is unknown or whose body is GitHub's 404 shape) is never auto-approved.
"""

from collections.abc import Sequence
from typing import Any, Literal, NamedTuple

CONFIDENCE_MAP: dict[str, float] = {"high": 0.9, "medium": 0.7, "low": 0.4}

CLAUDE = "claude"  # classified_by stamp of ClaudeClassifier's successful answers
LLM_CLASSIFIERS = frozenset({CLAUDE})

GITHUB_404_NOTE = (
    "Not auto-approved: a GitHub REST API call answered 404. GitHub returns 404 (not 403) when the token cannot "
    "see a resource, so this alone cannot tell a wrong URL from missing access or a private/renamed resource. "
    "Check the token's access to the resource before telling the customer the endpoint is wrong."
)

REPLY_FLAG_NOTE = (
    "Not put up for approval: the draft reply failed a check (a link outside the allowed provider domains, or "
    "longer than the cap). Read it as untrusted text before sending anything."
)

Route = Literal["escalate", "approve"]


class GateDecision(NamedTuple):
    route: Route
    note: str | None  # an extra escalation note the gate itself adds (None: nothing to add)


def to_score(level: str) -> float:
    return CONFIDENCE_MAP.get(level, 0.0)


def threshold_for(classified_by: str | None, threshold: float, llm_threshold: float) -> float:
    """The approval bar for a verdict: the calibrated LLM bar only for the production LLM classifier."""
    return llm_threshold if classified_by in LLM_CLASSIFIERS else threshold


def github_api_404_ambiguous(
    verdict: dict[str, Any], facts: dict[str, Any], signals: dict[str, Any] | None = None
) -> bool:
    """True when `wrong_endpoint` rests on a GitHub API call that answered, or may have answered, 404.

    `signals` are the gate-only inputs `nodes.gate_signals` derives in `extract` (kept out of the classifier's
    prompt). The graph always passes them (an empty dict if a checkpointed state predates them: strict).
    - GitHub API call: provider github and NOT a GitHub webhook. With signals, a webhook needs all of
      `X-GitHub-Event`, a GitHub signature header and a `GitHub-Hookshot/` user agent (an added event header alone
      no longer counts); without signals (offline replays of older rows) the event header alone, as before.
      A webhook that got a 404 is the receiver's 404, where GitHub's no-access rule does not apply.
    - May have answered 404: the upstream status (ruling R2) is 404; or (signals) the payload's
      `simulated_response_status` is present but not an HTTP status, so the real status is unknown; or the payload
      has GitHub's error-body shape for 404 (`message` "Not Found" or `status` "404", with `documentation_url`).
    - Only supporting evidence: the rule reads delivery facts only. Which tool a verdict cites is the classifier's
      choice, so no citation (not even `net_probe`) lifts it.
    The signals only ever make the rule fire more often (escalate more), never less.
    """
    if verdict.get("root_cause") != "wrong_endpoint" or facts.get("provider") != "github":
        return False
    if signals is None:
        headers = facts.get("headers") or {}
        webhook = not isinstance(headers, dict) or "x-github-event" in headers
        return not webhook and facts.get("upstream_status") == 404
    if signals.get("github_webhook") is True:
        return False
    return (
        facts.get("upstream_status") == 404
        or signals.get("status_unparseable") is True
        or signals.get("github_404_body") is True
    )


def gate_decision(
    verdict: dict[str, Any],
    threshold: float,
    *,
    facts: dict[str, Any],
    signals: dict[str, Any] | None = None,
    reply_flags: Sequence[str] = (),
) -> GateDecision:
    if verdict.get("root_cause") == "needs_human":
        return GateDecision("escalate", None)
    if reply_flags:  # L-13: a draft with a foreign URL or over the length cap is never put up for approval
        return GateDecision("escalate", f"{REPLY_FLAG_NOTE} Flags: {', '.join(reply_flags)}.")
    if github_api_404_ambiguous(verdict, facts, signals):
        return GateDecision("escalate", GITHUB_404_NOTE)
    if to_score(str(verdict.get("confidence"))) >= threshold:
        return GateDecision("approve", None)
    return GateDecision("escalate", None)


def gate(verdict: dict[str, Any], threshold: float, *, facts: dict[str, Any] | None = None) -> Route:
    """Route only. `facts=None` means no delivery facts, so the GitHub 404 rule cannot fire."""
    return gate_decision(verdict, threshold, facts=facts or {}).route
