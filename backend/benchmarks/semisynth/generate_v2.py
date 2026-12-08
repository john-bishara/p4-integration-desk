"""Generate the frozen held-out benchmark "p4-semisynth-v2": same recipes and case schema as p4-semisynth-v1, built
only from provider material that v1 never touched.

    cd backend
    uv run python -m benchmarks.semisynth.generate --version v2 --source G:/datasets/p4          # writes frozen_v2/
    uv run python -m benchmarks.semisynth.generate --version v2 --source G:/datasets/p4 --check  # byte-compare

Every v2 case is split "heldout": v2 is a pure held-out set for re-measuring a classifier tuned while v1 existed.
v1 assigned every GitHub event type, Stripe resource and REST tag that passed its filters, so v2 draws on what
those filters left out:

- GitHub: the octokit event types whose examples were all above v1's 16 kB cap (v2 allows up to 40 kB and keeps
  at most FILES_PER_EVENT examples per event, spread evenly over the sorted file list).
- Stripe: event types whose prefix has no fixture of the same name (v1 matched by name only). STRIPE_MAP names the
  fixture each prefix wraps (the object the event carries); `charge.refund -> refund` is left out because v1 used
  the refund fixture.
- GitHub REST: the tags v1's generator never picked. None of them documents 401/429 and only `git` documents 403,
  so v2 relaxes v1's "documented status" filter for statuses GitHub returns API-wide (bad token 401, primary and
  secondary rate limits 403/429, 5xx), and keeps it for 404. OP_RULES keep each fault plausible for the operation:
  no permission error on a public endpoint, no rate limit on /rate_limit, no "requires authentication" on an
  endpoint that works anonymously. The closed GitHub Classroom endpoints are not used.
- Customer messages, pasted-text templates and their intros are new wording (a test checks no v1 string recurs).

No payload_schema_changed case can be built: v1's payload contract covers only push/issues/ping and
payment_intent.succeeded/invoice.paid (all v1 units), and the builder cannot touch the Stripe envelope fields the
default contract checks. v2 therefore has 10 labels, not 11; the demo-API recipes are also gone (a v1 unit).
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchmarks.semisynth import generate as v1
from benchmarks.semisynth.generate import Generator, Sources, _refs

HERE = Path(__file__).resolve().parent
FROZEN_V2 = HERE / "frozen_v2"
DATASET = "p4-semisynth-v2"
SEED = 20261209
SPLIT = "heldout"
MAX_PAYLOAD_BYTES = 40_000
FILES_PER_EVENT = 6
ID_PREFIX = "s2-"

GH_EVENTS = ["deployment_review", "pull_request", "pull_request_review", "pull_request_review_comment",
             "pull_request_review_thread", "registry_package", "workflow_run"]  # fmt: skip
STRIPE_MAP = {  # event type prefix -> fixtures3.json resource the event's data.object is
    "account.application": "application", "account.external_account": "bank_account",
    "application_fee.refund": "fee_refund", "charge.dispute": "dispute", "customer.discount": "discount",
    "customer.source": "card", "customer.subscription": "subscription", "customer.tax_id": "tax_id",
    "issuing_authorization": "issuing.authorization", "issuing_card": "issuing.card",
    "issuing_cardholder": "issuing.cardholder", "issuing_dispute": "issuing.dispute",
    "issuing_personalization_design": "issuing.personalization_design", "issuing_token": "issuing.token",
    "issuing_transaction": "issuing.transaction", "sigma.scheduled_query_run": "scheduled_query_run",
    "source.transaction": "source_transaction",
}  # fmt: skip
STRIPE_API_PATHS = ["/v1/disputes", "/v1/issuing/authorizations", "/v1/issuing/cardholders", "/v1/issuing/cards",
                    "/v1/issuing/disputes", "/v1/issuing/personalization_designs", "/v1/issuing/tokens",
                    "/v1/issuing/transactions", "/v1/sigma/scheduled_query_runs", "/v1/tax_ids"]  # fmt: skip
GH_TAGS = ["agents", "codes-of-conduct", "credentials", "emojis", "git", "gitignore", "hosted-compute", "markdown",
           "meta", "private-registries", "rate-limit"]  # fmt: skip
AUTH_TAGS = {"agents", "git", "hosted-compute", "private-registries"}  # need a token with org/repo permissions
WRITE_METHODS = {"post", "put", "patch", "delete"}
OP_RULES: dict[str, Callable[[dict[str, Any]], bool]] = {
    "auth_gh_api": lambda op: True,  # a bad token is refused with 401 on every endpoint
    "scope_gh_api": lambda op: op["tag"] in AUTH_TAGS,
    "rate_gh_api_primary": lambda op: op["tag"] != "rate-limit",  # /rate_limit does not count against the limit
    "rate_gh_api_secondary": lambda op: op["method"] in WRITE_METHODS,  # content-creating calls
    "nh_gh_api_404": lambda op: "404" in op["codes"],  # documented 404 only, as in v1
    "nh_gh_api_5xx": lambda op: True,
}
OWNERS = ["copperline", "tidewater-co", "quillstack", "brightforge", "marlowe-apps"]
REPOS = ["ledger-bridge", "event-fanout", "payout-worker", "docs-site", "mobile-gateway", "catalog-sync"]
SECRET_NAMES = ["DEPLOY_TOKEN", "NPM_AUTH", "SENTRY_DSN", "REGISTRY_PASSWORD"]
GH_WRONG_PATHS = ["/webhooks/git-hub", "/integrations/github/webhook", "/v2/webhooks/github", "/webhooks/github-app",
                  "/hooks/gh-events", "/webhooks/githubb", "/callbacks/github"]  # fmt: skip
STRIPE_WRONG_PATHS = ["/v2/webhooks/stripe", "/webhooks/stripe-live", "/stripe-webhook", "/webhooks/strip",
                      "/payments/stripe/webhook", "/webhooks/stripe/events", "/callbacks/stripe"]  # fmt: skip

# ---------- customer messages (new wording; never name the label) ----------

CUSTOMER: dict[str, list[str]] = {
    "signature_mismatch": [
        "Ever since our security team swapped out the {provider} keys on Wednesday, {event} notifications no "
        "longer land in your system.",
        "{provider} flags each {event} notification it sends to you as unsuccessful. We have not touched the "
        "integration in weeks, I think.",
        "Our platform team rebuilt the container that sits in front of your hook last night; {provider} has listed "
        "{event} attempts as errors since.",
        "Every {event} notification is turned away within milliseconds. What does your side not like about them?",
        "We let a contractor redo the {provider} hook configuration. Now nothing from {event} gets accepted.",
        "Two environments, one config template. The {provider} hook in the newer environment gets {event} refused "
        "every time.",
        "Could you explain why {event} notifications from {provider} bounce right at your front door?",
    ],
    "timestamp_too_old": [
        "We had {event} notifications parked in a dead-letter queue over the weekend. When we pushed them on to you "
        "on Monday, every one was refused.",
        "Our gateway holds {provider} traffic while it scales up. The {event} notifications it held during the "
        "night all came back with an error.",
        "A {event} notification finally made it to you after sitting in our outbox for most of the morning, and "
        "your side said no.",
        "Fresh {event} notifications go through fine. The ones that hung around in our pipeline first do not.",
        "During our region failover, {provider} notifications piled up in our broker. Once it drained, the {event} "
        "ones were all declined by you.",
        "We re-sent yesterday's {event} notifications from our archive to fill a gap, and you declined all of them.",
        "Our forwarding layer lags badly under load; the late {event} notifications seem to be the ones you turn down.",
    ],
    "auth_missing_or_expired": [
        "Our scheduled pull from {api} fails on the very first request, starting with last night's run.",
        "We rolled out the integration to a new server and copied the config by hand. Every request to {api} is "
        "now denied.",
        "Someone on our team tidied up unused tokens on Saturday. Since then {api} turns us away on every call.",
        "The dashboard widget that reads from {api} has been empty since the token reminder email last week.",
        "Requests to {api} from our worker get denied before anything happens. The same request in Postman, with "
        "my own login, is fine.",
        "We moved our secrets to a new vault yesterday and the job talking to {api} has failed ever since.",
        "Our quarterly export via {api} stopped at the first call this time. Last quarter it ran without problems.",
    ],
    "insufficient_scope": [
        "Our service can list things fine but is turned down when it tries to {action}.",
        "We set up a slimmer token for the reporting job. Most calls work, except when it tries to {action}.",
        "After a security review we trimmed what our app installation may do. Now it can no longer {action}.",
        "Reads succeed, but the moment our bot tries to {action} it gets refused.",
        "Our deploy tool switched to a fine-grained token last week; the step that has to {action} fails now.",
        "A single endpoint denies us while every other call made with the same credentials goes through.",
        "We gave the new automation its own token. It works except for one step: it cannot {action}.",
    ],
    "rate_limited": [
        "Our bulk sync against {api} runs smoothly for the first minute or so and then calls start failing.",
        "We bumped the worker count from 4 to 32 to finish the migration faster; now {api} sends errors back on a "
        "large share of calls.",
        "Small customers sync fine. The big ones fail part of the way through, every time.",
        "If we wait an hour and retry, the job against {api} goes through. Right after a big run it fails.",
        "Our CI pipelines all hit {api} at the top of the hour and some of them fail together.",
        "The backfill gets a few hundred records in and then stalls with errors from {api}.",
        "We started polling {api} every few seconds instead of every minute, and failures followed.",
    ],
    "handler_timeout": [
        "{provider} reports the {event} notification as received by you, yet the downstream effect never shows up.",
        "Your endpoint acknowledges {event} quickly, but the work behind it never seems to finish.",
        "Our {event} notifications show green at {provider}. On your side, though, they look stuck and then fail.",
        "Since your maintenance on Sunday, {event} notifications are taken in but never completed.",
        "Processing of {event} seems to take forever on your side and then just gives up.",
        "The {event} notification reached you and your activity view lists it, but after a while it is marked as "
        "failed.",
        "We see nothing happening after you take in {event} notifications; the queue on your side looks slow.",
    ],
    "wrong_endpoint": [
        "We tidied up our {provider} webhook list and re-added your URL by hand. Since then nothing arrives.",
        "Our Terraform change to the {provider} webhook went out yesterday, and every {event} attempt fails now.",
        "The fresh {provider} account we opened for the EU entity has not delivered a single notification to you.",
        "I pasted the hook URL from an old onboarding email when setting up staging; {provider} reports failures.",
        "After we changed the hook to point at the new hostname, {provider} lists each {event} attempt as failed.",
        "A colleague edited the {provider} webhook settings on Friday. Nothing has reached you since.",
        "{provider} says it is sending {event} notifications, but none of them are being taken by your service.",
    ],
    "duplicate_delivery": [
        "{provider} shows one {event} notification that went out twice within seconds. Did you handle it twice?",
        "We noticed the same {event} notification reaching you two times. Is anything counted double now?",
        "In the {provider} log a single {event} notification has a second attempt right after the first. Is that a "
        "concern?",
        "A client wants to know whether their {event} got processed more than once. Could you check?",
        "Our alerting picked up a repeated {event} notification from {provider}. What happened there?",
        "Your answer to the second {event} attempt differed from the first. Why would that be?",
        "{provider} retried a {event} notification. Should we expect double bookings?",
    ],
    "handler_error": [
        "Since this morning some {event} notifications are taken in by you but never have any effect.",
        "{event} notifications get a positive reply from you and then fail on your side, every single time.",
        "Your activity view lists the {event} notification as failed, even though you took it in.",
        "Ever since your release yesterday, {event} notifications do not get through processing.",
        "One particular {event} notification keeps ending up failed on your side.",
        "{event} handling appears broken after your latest deployment.",
        "Why does a {event} notification fail after you have already taken it in?",
    ],
    "needs_human": [
        "Something about our {provider} setup seems not quite right lately. Could someone have a look?",
        "The totals in your dashboard and in our books disagree for this week.",
        "Just checking: was everything fine on your end today? Our day was odd.",
        "Our manager asked whether that {event} notification from this morning went through all right.",
        "We might be missing some records from last month, but we cannot say where.",
        "There was a slow patch yesterday afternoon; it looks normal again. Anything we should know about?",
        "We go live on Monday. Could you look over our configuration?",
        "A customer mentioned that one of their changes never showed up. We have no further details yet.",
    ],
}
PASTED_INTRO = [
    "Below is the output we captured:",
    "Our engineer grabbed this from the logs:",
    "Here is the raw response we got:",
    "This is what our tooling printed:",
]

# ---------- pasted texts (new templates; real header names and error envelope shapes) ----------
# Bodies quoted from the desk's own receiver are its literal responses (desk/receiver.py), as in v1.

PastedFn = Callable[[random.Random, dict[str, Any]], str]
ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _clock(rng: random.Random) -> str:
    return f"2026-12-0{rng.randint(1, 7)} {rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}"


def _req(rng: random.Random) -> str:
    return "req_" + "".join(rng.choices(ALNUM, k=14))


def _stripe_cli(status: int, body: str, path: str = "/webhooks/stripe") -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        t = _clock(rng)
        return (
            f"$ stripe listen --forward-to https://hooks.{ctx['owner']}.example{path}\n"
            f"Ready! Your webhook signing secret is whsec_**************** (^C to quit)\n"
            f"{t}   --> {ctx['event']} [{ctx['event_id']}]\n"
            f"{t}  <--  [{status}] POST https://hooks.{ctx['owner']}.example{path} [{ctx['event_id']}]\n"
            f"forwarder response body: {body}"
        )

    return render


def _edge_log(status: int, body: str, path: str = "/webhooks/github") -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        ip = f"140.82.{rng.randint(112, 115)}.{rng.randint(1, 254)}"
        return (
            f"{ip} - - [0{rng.randint(1, 7)}/Dec/2026:{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:"
            f'{rng.randint(0, 59):02d} +0000] "POST {path} HTTP/1.1" {status} {len(body)} "-" '
            f'"GitHub-Hookshot/{rng.randint(0x1000000, 0xFFFFFFF):07x}" x_github_event={ctx["event"]} '
            f"x_github_delivery={ctx['guid']}\nupstream_response_body={body}"
        )

    return render


def _replay_script(rng: random.Random, ctx: dict[str, Any]) -> str:
    hours, minutes = rng.randint(2, 40), rng.randint(0, 59)
    return (
        f"$ python replay_stored_events.py --target https://hooks.{ctx['owner']}.example/webhooks/stripe\n"
        f"loaded {rng.randint(8, 60)} stored events (original Stripe-Signature headers kept)\n"
        f"{ctx['event_id']} {ctx['event']} stored {hours}h{minutes:02d}m ago -> 400 "
        '{"error": "signature_timestamp_too_old"}\nstopping after the first failure'
    )


def _forwarder_json(rng: random.Random, ctx: dict[str, Any]) -> str:
    return json.dumps(
        {"level": "error", "component": "webhook-forwarder", "event_id": ctx["event_id"], "event_type": ctx["event"],
         "held_seconds": rng.randint(400, 20000), "upstream_status": 400,
         "upstream_body": '{"error": "signature_timestamp_too_old"}'}
    )  # fmt: skip


def _stripe_sdk(cls: str, status: int, message: str, code: str | None = None) -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        extra = f" code={code}" if code else ""
        return (
            f"GET https://api.stripe.com{ctx['stripe_path']}?limit=100\n"
            f"stripe.{cls} (HTTP {status}) request_id={_req(rng)}{extra}\n  message: {message}"
        )

    return render


def _gh_curl(status: int, message: str, headers: dict[str, str], token: bool = True) -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        sent = ["> Accept: application/vnd.github+json", "> X-GitHub-Api-Version: 2022-11-28"]
        if token:
            sent.insert(0, "> Authorization: Bearer ghs_****************************")
        doc = ctx["doc_url"] if status in (401, 403) else "https://docs.github.com/rest"
        body = json.dumps({"message": message, "documentation_url": doc, "status": str(status)})
        got = "\n".join(f"< {k}: {v}" for k, v in headers.items())
        return (
            f"$ curl -sv -X {ctx['method'].upper()} https://api.github.com{ctx['gh_path']}\n"
            f"> {ctx['method'].upper()} {ctx['gh_path']} HTTP/2\n> Host: api.github.com\n" + "\n".join(sent)
            + f"\n< HTTP/2 {status}\n{got}\n{body}"
        )  # fmt: skip

    return render


def _octokit(status: int, message: str, headers: dict[str, str]) -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        head = ", ".join(f"'{k}': '{v}'" for k, v in headers.items())
        return (
            f"HttpError: {message} - {ctx['doc_url']}\n"
            f"    at fetchWrapper (node_modules/@octokit/request/dist-node/index.js:{rng.randint(90, 140)}:11)\n"
            f"  status: {status},\n  request: {{ method: '{ctx['method'].upper()}', "
            f"url: 'https://api.github.com{ctx['gh_path']}' }},\n  response: {{ headers: {{ {head} }} }}"
        )

    return render


def _gh_git_conflict(rng: random.Random, ctx: dict[str, Any]) -> str:
    body = json.dumps({"message": "Git Repository is empty.", "documentation_url": ctx["git_doc_url"],
                       "status": "409"})  # fmt: skip
    remaining = rng.randint(3000, 4990)
    return f"GET https://api.github.com{ctx['git_path']}\nHTTP/2 409\nx-ratelimit-remaining: {remaining}\n\n{body}"


PASTED: dict[str, dict[str, PastedFn]] = {
    "signature_mismatch": {
        "v2-sig-stripe-cli": _stripe_cli(400, '{"error": "signature_mismatch"}'),
        "v2-sig-edge-log": _edge_log(400, '{"error": "signature_mismatch"}'),
    },
    "timestamp_too_old": {"v2-ts-replay-script": _replay_script, "v2-ts-forwarder-json": _forwarder_json},
    "auth_missing_or_expired": {
        "v2-auth-stripe-expired": _stripe_sdk(
            "AuthenticationError", 401, "Expired API Key provided: sk_test_********************7c1d"
        ),
        "v2-auth-gh-curl": _gh_curl(
            401, "Requires authentication", {"content-type": "application/json; charset=utf-8"}, token=False
        ),
        "v2-auth-gh-octokit": _octokit(401, "Bad credentials", {"x-ratelimit-limit": "60"}),
    },
    "insufficient_scope": {
        "v2-scope-gh-octokit": _octokit(
            403, "Resource not accessible by integration", {"x-accepted-github-permissions": "secrets=write"}
        ),
        "v2-scope-stripe-restricted": _stripe_sdk(
            "PermissionError", 403, "This restricted key (rk_test_****9e2b) has no write access to this resource."
        ),
    },
    "rate_limited": {
        "v2-rate-gh-curl": _gh_curl(
            429,
            "API rate limit exceeded for installation ID 48211907.",
            {
                "x-ratelimit-limit": "5000",
                "x-ratelimit-remaining": "0",
                "x-ratelimit-resource": "core",
                "retry-after": "60",
            },
        ),  # fmt: skip
        "v2-rate-stripe-sdk": _stripe_sdk(
            "RateLimitError",
            429,
            "Request rate for this account is over the allowed burst; retry with backoff.",
            code="rate_limit",
        ),
    },
    "wrong_endpoint": {
        "v2-wrong-stripe-cli": _stripe_cli(404, '{"error": "not_found", "path": "/stripe-webhook"}', "/stripe-webhook"),
        "v2-wrong-edge-log": _edge_log(
            404, '{"error": "not_found", "path": "/integrations/github/webhook"}', "/integrations/github/webhook"
        ),
    },
    "needs_human": {
        "v2-nh-stripe-connection": lambda rng, ctx: (
            f"GET https://api.stripe.com{ctx['stripe_path']}\nstripe.APIConnectionError: Unexpected error "
            f"communicating with Stripe. If this problem persists, let us know at support@stripe.com.\n"
            f"(Network error: ReadTimeout after {rng.choice([30, 60, 80])}s)"
        ),
        "v2-nh-gh-git-409": _gh_git_conflict,
        "v2-nh-gh-504": _gh_curl(
            504,
            "We couldn't respond to your request in time. Sorry about that. Please try resubmitting your request "
            "and contact us if the problem persists.",
            {"x-ratelimit-remaining": "4377"},
        ),
    },
}

# ---------- recipes: same names and labels as v1 (payload_schema_changed and demo-API recipes cannot be built) ----

RECIPES: list[tuple[str, str, int]] = [
    ("sig_gh_wrong_secret", "signature_mismatch", 6),
    ("sig_gh_reserialized", "signature_mismatch", 4),
    ("sig_gh_no_header", "signature_mismatch", 2),
    ("sig_stripe_wrong_secret", "signature_mismatch", 4),
    ("sig_pasted", "signature_mismatch", 2),
    ("ts_stripe_old", "timestamp_too_old", 15),
    ("ts_pasted", "timestamp_too_old", 3),
    ("auth_gh_api", "auth_missing_or_expired", 13),
    ("auth_pasted", "auth_missing_or_expired", 5),
    ("scope_gh_api", "insufficient_scope", 14),
    ("scope_pasted", "insufficient_scope", 4),
    ("rate_gh_api_primary", "rate_limited", 7),
    ("rate_gh_api_secondary", "rate_limited", 7),
    ("rate_pasted", "rate_limited", 4),
    ("timeout_gh", "handler_timeout", 9),
    ("timeout_stripe", "handler_timeout", 9),
    ("wrong_gh_path", "wrong_endpoint", 8),
    ("wrong_stripe_path", "wrong_endpoint", 7),
    ("wrong_pasted", "wrong_endpoint", 3),
    ("dup_gh", "duplicate_delivery", 9),
    ("dup_stripe", "duplicate_delivery", 9),
    ("crash_gh", "handler_error", 9),
    ("crash_stripe", "handler_error", 9),
    ("nh_healthy_delivery", "needs_human", 7),
    ("nh_no_delivery", "needs_human", 5),
    ("nh_gh_api_404", "needs_human", 3),
    ("nh_gh_api_5xx", "needs_human", 2),
    ("nh_pasted", "needs_human", 3),
]


class SourcesV2(Sources):
    """The v2 source units only (no v1 unit), read from the downloads in a deterministic order."""

    def __init__(self, root: Path) -> None:  # noqa: C901 - one block per source, on purpose
        from desk.payload_schema import missing_fields  # v1's contract (sys.path set up by generate's import)

        self.root = root
        self.payloads = {}
        self.gh_contract_fail = []
        self.gh = {}
        ex = root / "octokit-webhooks" / "payload-examples" / "api.github.com"
        for event in GH_EVENTS:
            files = [f.name for f in sorted((ex / event).glob("*.json")) if f.stat().st_size <= MAX_PAYLOAD_BYTES
                     and not missing_fields("github", event, json.loads(f.read_text(encoding="utf-8")))]  # fmt: skip
            step = max(1, -(-len(files) // FILES_PER_EVENT))  # ceil: at most FILES_PER_EVENT, spread evenly
            if files:
                self.gh[event] = files[::step][:FILES_PER_EVENT]
        missing = sorted(set(GH_EVENTS) - set(self.gh))
        if missing:
            raise ValueError(f"no usable octokit example for {missing}")
        spec = json.loads((root / "stripe-openapi" / "spec3.json").read_text(encoding="utf-8"))
        fixtures = json.loads((root / "stripe-openapi" / "fixtures3.json").read_text(encoding="utf-8"))["resources"]
        enabled = spec["paths"]["/v1/webhook_endpoints"]["post"]["requestBody"]["content"][
            "application/x-www-form-urlencoded"]["schema"]["properties"]["enabled_events"]["items"]["enum"]  # fmt: skip
        self.stripe = {}
        for prefix, resource in sorted(STRIPE_MAP.items(), key=lambda kv: kv[1]):
            types = sorted(e for e in enabled if e.rsplit(".", 1)[0] == prefix)
            if not types or resource not in fixtures or fixtures[resource].get("object") != resource:
                raise ValueError(f"stripe mapping {prefix} -> {resource} does not hold in this spec")
            self.stripe[resource] = types
        self.fixtures = fixtures
        get_paths = {p for p, ops in spec["paths"].items() if "get" in ops}
        self.stripe_paths = [p for p in STRIPE_API_PATHS if p in get_paths]
        if len(self.stripe_paths) != len(STRIPE_API_PATHS):
            raise ValueError("a STRIPE_API_PATHS entry is not a GET path of this spec")
        gh_spec = json.loads((root / "github-rest" / "api.github.com.json").read_text(encoding="utf-8"))
        self.gh_ops = []
        for path, ops in sorted(gh_spec["paths"].items()):
            for method, op in sorted(ops.items()):
                if not isinstance(op, dict) or "responses" not in op or path.count("{") > 3:
                    continue
                tag = (op.get("tags") or ["misc"])[0]
                doc_url = (op.get("externalDocs") or {}).get("url", "")
                if tag in GH_TAGS and doc_url:
                    self.gh_ops.append(
                        {"method": method, "path": path, "tag": tag, "summary": op.get("summary") or "",
                         "doc_url": doc_url, "codes": sorted(c for c in op["responses"] if c[:1] in "45")}
                    )  # fmt: skip
        self.gh_tags = sorted({o["tag"] for o in self.gh_ops})
        if self.gh_tags != sorted(GH_TAGS):
            raise ValueError(f"REST tags differ from GH_TAGS: {self.gh_tags}")


class GeneratorV2(Generator):
    def __init__(self, src: Sources) -> None:  # v1's __init__ assigns v1 splits; nothing of it is reused here
        self.src = src
        self.rng = random.Random(SEED)
        self.split = {f"gh:{e}": SPLIT for e in src.gh}
        self.split.update({f"stripe:{r}": SPLIT for r in src.stripe})
        self.split.update({f"ghapi:{t}": SPLIT for t in src.gh_tags})
        self.split.update({f"pasted:{label}:{t}": SPLIT for label, ts in PASTED.items() for t in ts})
        self.customer = {(label, SPLIT): list(templates) for label, templates in CUSTOMER.items()}
        self.cursor = {}
        self.orders = {}
        self.quota = {}

    def case(self, recipe: str, label: str, source: str, framing: str, setup: list[dict[str, Any]],
             incident: dict[str, Any], expect: dict[str, Any], source_ref: str) -> dict[str, Any]:  # fmt: skip
        out = super().case(recipe, label, source, framing, setup, incident, expect, source_ref)
        out["dataset"] = DATASET
        return out

    def gh_path(self, template: str) -> str:
        out = template
        while "{" in out:
            start = out.index("{")
            end = out.index("}", start)
            name = out[start + 1 : end]
            if name in ("owner", "org", "enterprise", "username"):
                value = self.rng.choice(OWNERS)
            elif name in ("repo", "repository"):
                value = self.rng.choice(REPOS)
            elif name == "secret_name":
                value = self.rng.choice(SECRET_NAMES)
            elif name.endswith("_sha"):
                value = f"{self.rng.getrandbits(160):040x}"
            elif name == "ref":
                value = self.rng.choice(["heads/main", "heads/release-7", "tags/v3.2.0"])
            elif name.endswith(("_id", "_number", "number", "id")):
                value = str(self.rng.randint(100, 999999))
            else:
                value = self.rng.choice(["mit", "python", "contributor_covenant", "build-cache"])
            out = out[:start] + value + out[end + 1 :]
        return out

    def gh_api_case(self, recipe: str, label: str, codes: tuple[str, ...], build: Any,
                    expect: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
        ops = [o for o in self.src.gh_ops if OP_RULES[recipe](o)]
        tag = self.pick_in_split(recipe, "ghapi", sorted({o["tag"] for o in ops}))
        op = self.pick(f"{recipe}:op:{tag}", [o for o in ops if o["tag"] == tag])
        source = f"ghapi:{tag}"
        path = self.gh_path(op["path"])
        api_opt = {"method": op["method"].upper(), "path": path, **build(op)}
        setup = self.noise(SPLIT) + [{"gh_api": api_opt, "target": True}]
        action = op["summary"][:1].lower() + op["summary"][1:] if op["summary"] else "call that endpoint"
        msg = self.customer_message(
            label, SPLIT, api="the GitHub API", action=action.rstrip("."), provider="GitHub", event=f"{tag} API"
        )
        ref = f"github/rest-api-description api.github.com.json paths['{op['path']}'].{op['method']}"
        return self.case(
            recipe, label, source, "delivery", setup, {"delivery": "target", "customer_message": msg}, expect, ref
        )

    def pasted_case(self, recipe: str, label: str) -> dict[str, Any]:
        tid = self.pick_in_split(recipe, f"pasted:{label}", sorted(PASTED[label]))
        source = f"pasted:{label}:{tid}"
        ev = self.pick(f"{recipe}:ev", list(self.src.gh))
        res = self.pick(f"{recipe}:res", list(self.src.stripe))
        op = self.pick(f"{recipe}:op", [o for o in self.src.gh_ops if o["tag"] in AUTH_TAGS])
        git_op = self.pick(f"{recipe}:git", [o for o in self.src.gh_ops if o["tag"] == "git" and "409" in o["codes"]
                                             and o["method"] == "get"])  # fmt: skip
        is_gh = "-gh-" in tid or "edge" in tid
        ctx = {"guid": self.guid(), "event": ev if is_gh else self.pick(f"sttype:{res}", self.src.stripe[res]),
               "event_id": self.evt_id(), "owner": self.rng.choice(OWNERS),
               "stripe_path": self.pick(f"{recipe}:sp", self.src.stripe_paths), "doc_url": op["doc_url"],
               "method": op["method"], "gh_path": self.gh_path(op["path"]), "git_doc_url": git_op["doc_url"],
               "git_path": self.gh_path(git_op["path"])}  # fmt: skip
        text = PASTED[label][tid](self.rng, ctx)
        msg = self.rng.choice(PASTED_INTRO)
        ref = "composed text; shapes from " + ("github/rest-api-description" if is_gh else "stripe/openapi")
        return self.case(
            recipe, label, source, "pasted", self.noise(SPLIT),
            {"delivery": None, "customer_message": msg, "pasted_text": text}, {}, ref,
        )  # fmt: skip

    def make(self, recipe: str, label: str) -> dict[str, Any]:
        if recipe == "wrong_gh_path":
            return self.webhook_case(
                recipe, label, "github", {"path": self.pick("ghwp", GH_WRONG_PATHS)}, {"status": 404}
            )
        if recipe == "wrong_stripe_path":
            return self.webhook_case(
                recipe, label, "stripe", {"path": self.pick("stwp", STRIPE_WRONG_PATHS)}, {"status": 404}
            )
        if recipe == "nh_no_delivery":
            ev = self.pick("nh:ev", list(self.src.gh))
            setup = self.noise(SPLIT) + [{"gh_hook": self.gh_opt(ev, secret="ok")}]
            msg = self.customer_message(label, SPLIT, provider="GitHub", event=ev)
            return self.case(
                recipe, label, f"gh:{ev}", "customer_only", setup, {"delivery": None, "customer_message": msg}, {},
                "octokit/webhooks (healthy background delivery only)",
            )  # fmt: skip
        if recipe == "auth_gh_api":

            def build(op: dict[str, Any]) -> dict[str, Any]:
                headers = self._gh_headers(limit=60, remaining=self.rng.randint(40, 59))
                if op["tag"] in AUTH_TAGS and self.rng.random() < 0.4:  # no token sent to an endpoint that needs one
                    return {"status": 401, "auth": False, "headers": headers,
                            "body": {"message": "Requires authentication", "documentation_url": op["doc_url"],
                                     "status": "401"}}  # fmt: skip
                return {"status": 401, "auth": True, "headers": headers,
                        "body": {"message": "Bad credentials", "documentation_url": "https://docs.github.com/rest",
                                 "status": "401"}}  # fmt: skip

            return self.gh_api_case(recipe, label, (), build, {"status": 401, "kind": "api_call"})
        if recipe in ("schema_gh", "schema_stripe") or recipe.endswith("_demo_api"):
            raise ValueError(f"{recipe} has no v2 source unit")
        return super().make(recipe, label)

    def run(self) -> list[dict[str, Any]]:
        cases = [self.make(recipe, label) for recipe, label, n in RECIPES for _ in range(n)]
        self.rng.shuffle(cases)
        for i, c in enumerate(cases, start=1):
            c["id"] = f"{ID_PREFIX}{i:04d}"
        return cases


def v1_units(cases: list[dict[str, Any]], payload_refs: list[str]) -> set[str]:
    """Every source unit a v1 case names: its source, each hook's event / Stripe resource and the payload refs."""
    units = {c["source"] for c in cases}
    for ref in payload_refs:
        kind, rest = ref.split(":", 1)
        units.add(f"gh:{rest.split('/')[0]}" if kind == "octokit" else f"stripe:{rest}")
    return units


def check_disjoint_from_v1(cases: list[dict[str, Any]], payloads: dict[str, Any]) -> None:
    from benchmarks.semisynth.builder import load_cases

    v1_cases = load_cases(v1.FROZEN / "cases.jsonl")
    v1_payloads = json.loads((v1.FROZEN / "payloads.json").read_text(encoding="utf-8"))
    ours = v1_units(cases, list(payloads))
    shared = ours & v1_units(v1_cases, list(v1_payloads))
    if shared or set(payloads) & set(v1_payloads):
        raise ValueError(f"v2 shares source units with p4-semisynth-v1: {sorted(shared)[:10]}")


def render(source_root: Path) -> tuple[str, str]:
    """(cases.jsonl text, payloads.json text) for the given dataset root."""
    src = SourcesV2(source_root)
    cases = GeneratorV2(src).run()
    used = sorted({ref for c in cases for ref in _refs(c["setup"])})
    payloads = {ref: src.payloads[ref] for ref in used}
    check_disjoint_from_v1(cases, payloads)
    cases_text = "".join(json.dumps(c, ensure_ascii=False, sort_keys=False) + "\n" for c in cases)
    payloads_text = json.dumps(payloads, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    return cases_text, payloads_text
