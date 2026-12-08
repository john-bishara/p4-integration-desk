"""Confidence gate (DESIGN §7, calibrated in §19): levels map to 0.4/0.7/0.9; below the threshold, needs_human,
or an ambiguous GitHub API 404 → escalate.

- Threshold per classifier (DECISIONS #56): a verdict stamped by the production LLM classifier (`CLAUDE`) is
  judged against `llm_threshold` (default 0.70, i.e. `medium` approves); every other verdict (rules, unsigned
  deliveries answered by the rules, benchmark-only v1 engines, anything unstamped) against `threshold` (0.80).
  The stamp is set in code by the classifier, never read from model output.
- GitHub API 404 rule (DECISIONS #57), for every classifier: GitHub's REST API answers 404, not 403, when the
  token cannot see a resource, so a 404 from a GitHub API call cannot tell a wrong URL from missing access or a
  private resource. A `wrong_endpoint` verdict resting only on such a record is never auto-approved.
"""

from typing import Any, Literal, NamedTuple

CONFIDENCE_MAP: dict[str, float] = {"high": 0.9, "medium": 0.7, "low": 0.4}

CLAUDE = "claude"  # classified_by stamp of ClaudeClassifier's successful answers
LLM_CLASSIFIERS = frozenset({CLAUDE})

GITHUB_404_NOTE = (
    "Not auto-approved: a GitHub REST API call answered 404. GitHub returns 404 (not 403) when the token cannot "
    "see a resource, so this alone cannot tell a wrong URL from missing access or a private/renamed resource. "
    "Check the token's access to the resource before telling the customer the endpoint is wrong."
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


def github_api_404_ambiguous(verdict: dict[str, Any], facts: dict[str, Any]) -> bool:
    """True when `wrong_endpoint` rests only on a GitHub API call that answered 404.

    - GitHub API call: provider github and no `x-github-event` header. GitHub sends `X-GitHub-Event` on every
      webhook delivery; a webhook that got a 404 is the receiver's 404, where GitHub's no-access rule does not apply.
    - Answered 404: the upstream status (ruling R2) is 404.
    - Only supporting evidence: no grounded evidence item from `net_probe`, the one tool that looks at the endpoint
      itself. `delivery` and `provider_inspector` evidence both describe the same stored record.
    """
    if verdict.get("root_cause") != "wrong_endpoint":
        return False
    if facts.get("provider") != "github" or facts.get("upstream_status") != 404:
        return False
    headers = facts.get("headers") or {}
    if not isinstance(headers, dict) or "x-github-event" in headers:
        return False
    return not any(isinstance(e, dict) and e.get("tool") == "net_probe" for e in verdict.get("evidence") or [])


def gate_decision(verdict: dict[str, Any], threshold: float, *, facts: dict[str, Any]) -> GateDecision:
    if verdict.get("root_cause") == "needs_human":
        return GateDecision("escalate", None)
    if github_api_404_ambiguous(verdict, facts):
        return GateDecision("escalate", GITHUB_404_NOTE)
    if to_score(str(verdict.get("confidence"))) >= threshold:
        return GateDecision("approve", None)
    return GateDecision("escalate", None)


def gate(verdict: dict[str, Any], threshold: float, *, facts: dict[str, Any] | None = None) -> Route:
    """Route only. `facts=None` means no delivery facts, so the GitHub 404 rule cannot fire."""
    return gate_decision(verdict, threshold, facts=facts or {}).route
