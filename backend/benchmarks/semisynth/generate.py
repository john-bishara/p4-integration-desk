"""Generate the frozen semi-synthetic benchmark "p4-semisynth-v1" from real MIT-licensed provider material.

    cd backend
    uv run python -m benchmarks.semisynth.generate --source G:/datasets/p4          # writes frozen/
    uv run python -m benchmarks.semisynth.generate --source G:/datasets/p4 --check  # byte-compare, no write

Sources (read-only; see frozen/NOTICE): octokit/webhooks payload examples (real GitHub webhook bodies),
stripe/openapi fixtures3.json (real Stripe object fixtures) and the event type list of spec3.json, and
github/rest-api-description api.github.com.json (real GitHub REST operations: method, path, documented error
statuses, documentation URL). Every case is semi-synthetic: real payload or real error format plus exactly one
injected fault, and its label is the injection recipe, fixed here before any engine runs. Customer messages and
pasted error texts are composed (English only) from the templates below; they never name the label.

Split: every source unit (GitHub event type, Stripe resource, GitHub REST tag, pasted-text template, the v1 demo
API) and every customer-message template belongs to exactly one split, chosen with a fixed seed (a few sources
are pinned by hand, see PINNED), so held-out cases use event types, error bodies and wording never seen in dev.
Output is deterministic: the same sources and seed give byte-identical files.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchmarks.v1_adapter import REPO_ROOT  # noqa: F401  (first: puts the repo root on sys.path for v1)

# isort: split
from desk.payload_schema import missing_fields  # v1's payload contract, read-only

HERE = Path(__file__).resolve().parent
FROZEN = HERE / "frozen"
DATASET = "p4-semisynth-v1"
SEED = 20261208
DEV_SHARE = 0.45
MAX_PAYLOAD_BYTES = 16_000  # octokit examples above this are skipped (keeps the frozen file small)
NOISE_EVENTS = 2  # healthy real deliveries before the fault, at most

# Sources pinned to one split so that payload_schema_changed (only these carry a v1 payload contract) has
# disjoint sources in both splits.
PINNED = {
    "gh:push": "dev", "stripe:payment_intent": "dev",
    "gh:issues": "heldout", "gh:ping": "heldout", "stripe:invoice": "heldout",
    "demo_api": "dev",  # v1's own API format: the held-out API cases use GitHub/Stripe formats only
}  # fmt: skip
OWNERS = ["northwind", "acme-tools", "lumen-labs", "harbor-io", "kestrel-dev"]
REPOS = ["billing-sync", "webhook-relay", "orders-api", "release-bot", "infra-config", "shop-backend"]

# ---------- customer messages (composed; never name the label) ----------

CUSTOMER: dict[str, list[str]] = {
    "signature_mismatch": [
        "Since we rotated a few credentials on Friday, none of our {provider} {event} events get through to you. "
        "{provider} shows them as failed.",
        "Our {provider} webhook to your endpoint started failing this morning. Nothing changed on our side as far "
        "as I know.",
        "Every {event} delivery from {provider} gets bounced straight away. Could you check what is wrong?",
        "We moved the webhook configuration to a new deployment pipeline last week and now {provider} reports "
        "failed deliveries for {event}.",
        "The {provider} delivery log shows red for all recent {event} events to your URL. Can you look?",
        "Hi, {event} events from {provider} have not shown up in our system since yesterday afternoon.",
        "Our staging and production hooks were set up from the same script; production deliveries of {event} fail now.",
        "Can you tell me why {provider} keeps listing our {event} events as undelivered?",
    ],
    "timestamp_too_old": [
        "We replayed a batch of older {event} events from our own queue this morning and your side refused them.",
        "Our relay buffers {provider} events during deploys; after last night's deploy the buffered {event} "
        "events were all rejected.",
        "The {event} event got rejected when it finally reached you. It sat in our retry queue for a while.",
        "Some {event} deliveries fail and some succeed. The failing ones seem to be the ones that were held up "
        "on our end.",
        "We forward {provider} webhooks through an internal message bus. Since the bus had an outage, {event} "
        "events bounce.",
        "Our forwarding proxy was down for an hour; the events it delivered afterwards were refused.",
        "After restoring our forwarder from a backup, the {event} events it pushed to you all failed.",
        "Why would a {event} event that {provider} sent us be refused when we pass it on to you?",
    ],
    "auth_missing_or_expired": [
        "Our nightly sync job against {api} stopped working after midnight. It gets kicked back immediately.",
        "We redeployed our integration with fresh config and now every call to {api} is refused.",
        "The reporting script that calls {api} worked last week; now nothing comes back.",
        "Our CI job that talks to {api} fails at the very first request since this morning.",
        "We cleaned up old credentials over the weekend; the integration has not fetched anything since.",
        "Calls from our backend to {api} fail, though the same request from a teammate's laptop works.",
        "The integration broke right after our admin changed the app settings. The first request already fails.",
        "Since the start of the month our export job against {api} gets an error on every call.",
    ],
    "insufficient_scope": [
        "The new read-only key we created cannot {action}; the old key still works.",
        "Our app can read most things but gets turned away when it tries to {action}.",
        "We split our integration into two services with separate keys; the reporting one gets refused.",
        "The bot account works for some calls, but the call to {action} keeps failing.",
        "After we narrowed the permissions of our app installation, some calls started failing.",
        "One endpoint fails for us while others with the same key work fine.",
        "We switched from a personal key to the app's own key and one of our jobs broke.",
        "Our automation stopped being able to {action}; the rest of it still runs.",
    ],
    "rate_limited": [
        "When we run the backfill against {api}, the first requests work and then it starts failing.",
        "Our sync works for small accounts but fails half-way through on big ones.",
        "We added parallel workers to speed up the import; now lots of calls to {api} fail.",
        "Our job fails a few minutes in, and works again if we rerun it later.",
        "Since we doubled the polling frequency, some calls to {api} come back with errors.",
        "The migration script fails after a burst of requests and recovers on its own after a while.",
        "The nightly import fails at around the same point every night.",
        "Requests to {api} fail in bursts during our busiest hour.",
    ],
    "handler_timeout": [
        "{provider} marks some of our {event} events as delivered, but nothing happens afterwards on your side.",
        "{event} events are accepted, but the follow-up work never happens.",
        "Things got sluggish on your side yesterday; {event} events seem to be acknowledged but not processed.",
        "Your endpoint answered {provider} fine, but the {event} event never shows as processed.",
        "We see the {event} delivery as successful at {provider}, yet the result never appeared.",
        "Some {event} events seem to vanish after you receive them.",
        "Processing of {event} events looks stuck since the maintenance window.",
        "The {event} events are received, but your activity log shows them as failed afterwards.",
    ],
    "payload_schema_changed": [
        "After {provider} moved our account to a newer API version, {event} events stopped being processed.",
        "We upgraded our {provider} integration settings and now {event} events are refused.",
        "{event} events fail since Tuesday; other event types still work.",
        "Something changed in what {provider} sends for {event}; your side rejects them now.",
        "Since the upgrade on our side, {event} deliveries come back with an error.",
        "Only {event} events fail, starting with this week's release.",
        "We enabled a new webhook format option and {event} events stopped working.",
        "Is there a problem with {event} events? They all fail since this morning.",
    ],
    "wrong_endpoint": [
        "We re-created the {provider} webhook after cleaning up old endpoints. Nothing has come through since.",
        "We moved our webhook settings to infrastructure-as-code yesterday; {provider} deliveries all fail now.",
        "Our new {provider} account is not delivering anything to you.",
        "We copied the webhook URL from an old wiki page when setting up the new environment; deliveries fail.",
        "After we switched the hook to the new domain, {provider} shows every delivery as failed.",
        "Our {provider} webhook was edited by a teammate and has not worked since.",
        "{provider} says it tried to send {event} events but you never accepted them.",
        "Nothing from {provider} has arrived since our config change on Monday.",
    ],
    "duplicate_delivery": [
        "{provider}'s log lists one {event} event with two delivery attempts a few seconds apart. Did we process "
        "it twice?",
        "We saw the same {event} event arrive twice. Is our data counted double now?",
        "Two deliveries for one {event} event showed up in {provider}'s log. Should we worry?",
        "A customer asks whether their {event} was handled twice. Can you check?",
        "Our monitoring flagged a repeated {event} delivery from {provider}. What happened?",
        "Is it a problem that {provider} sent the same {event} event again?",
        "The second attempt for a {event} event got a different response from you than the first. Why?",
        "We are worried about double processing after {provider} retried a {event} event.",
    ],
    "handler_error": [
        "Some {event} events since this morning are accepted but never take effect on our side.",
        "{event} events get acknowledged and then fail on your side, every time.",
        "Your system accepted the {event} event but shows it as failed in the activity log.",
        "After yesterday's release on your side, {event} events do not complete.",
        "One {event} event keeps failing on your end.",
        "{event} processing seems broken since the last deploy.",
        "We get confirmation that you received the {event} event, but nothing shows up afterwards.",
        "Why does {event} fail after you accepted it?",
    ],
    "needs_human": [
        "Something feels off with our {provider} integration lately. Can you take a look?",
        "Our numbers in the dashboard do not match our own records this week.",
        "Is everything OK on your side? We had a weird day.",
        "Can you check whether the {event} event from earlier was fine? Our team lead asked.",
        "We think we lost some data last week, not sure where.",
        "The integration was slow for a while yesterday; now it seems fine. Anything we should know?",
        "Please review our setup, we are going live next week.",
        "A user said something did not sync. No details yet.",
    ],
}
PASTED_INTRO = [
    "Here is what we see on our side:",
    "Pasting the error from our logs:",
    "This is what came back:",
    "Copied from the provider dashboard:",
]

# ---------- pasted error texts (composed; real header names, real paths, real error envelope shapes) ----------

PastedFn = Callable[[random.Random, dict[str, Any]], str]


def _gh_delivery_panel(status: int, body: str) -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        return (
            f"Recent Deliveries  {ctx['guid']}\nRequest\n  X-GitHub-Event: {ctx['event']}\n"
            f"  X-GitHub-Hook-ID: {rng.randint(400000000, 499999999)}\n  User-Agent: GitHub-Hookshot/7c1a2e9\n"
            f"Response {status}\n  {body}"
        )

    return render


def _stripe_attempt(status: int, reason: str, body: str, path: str = "/webhooks/stripe") -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        return (
            f"Webhook attempt for {ctx['event_id']} ({ctx['event']})\n"
            f"POST https://hooks.{ctx['owner']}.example{path}\nHTTP status code {status} ({reason})\n{body}"
        )

    return render


def _stripe_api(status: int, error: dict[str, Any], method: str = "GET") -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        req = f"req_{''.join(rng.choices('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789', k=14))}"
        return (
            f"{method} https://api.stripe.com{ctx['stripe_path']} -> {status}\nRequest-Id: {req}\n"
            + json.dumps({"error": {**error, "request_log_url": f"https://dashboard.stripe.com/test/logs/{req}"}},
                         indent=2)
        )  # fmt: skip

    return render


def _gh_api_text(status: int, message: str, headers: dict[str, str]) -> PastedFn:
    def render(rng: random.Random, ctx: dict[str, Any]) -> str:
        head = "\n".join(f"{k}: {v}" for k, v in headers.items())
        body = json.dumps({"message": message, "documentation_url": ctx["doc_url"], "status": str(status)})
        return f"{ctx['method'].upper()} https://api.github.com{ctx['gh_path']}\nHTTP/2 {status}\n{head}\n\n{body}"

    return render


PASTED: dict[str, dict[str, PastedFn]] = {
    "signature_mismatch": {
        "sig-gh-panel": _gh_delivery_panel(400, '{"error": "signature_mismatch"}'),
        "sig-stripe-attempt": _stripe_attempt(400, "Bad Request", '{"error": "signature_mismatch"}'),
    },
    "timestamp_too_old": {
        "ts-stripe-attempt": _stripe_attempt(400, "Bad Request", '{"error": "signature_timestamp_too_old"}'),
        "ts-relay-log": lambda rng, ctx: (
            f"relay: forwarded {ctx['event_id']} ({ctx['event']}) after {rng.randint(7, 95)} min in the retry "
            'queue\nrelay: upstream answered 400 Bad Request\nrelay: body {"error": "signature_timestamp_too_old"}'
        ),
    },
    "auth_missing_or_expired": {
        "auth-stripe-invalid-key": _stripe_api(
            401, {"type": "invalid_request_error", "message": "Invalid API Key provided: sk_test_****************"}
        ),
        "auth-stripe-no-key": _stripe_api(
            401,
            {
                "type": "invalid_request_error",
                "message": "You did not provide an API key. You need to provide your "
                "API key in the Authorization header.",
            },
        ),
        "auth-gh-text": _gh_api_text(
            401, "Bad credentials", {"x-ratelimit-limit": "60", "x-ratelimit-remaining": "57"}
        ),
    },
    "insufficient_scope": {
        "scope-stripe-restricted": _stripe_api(
            403,
            {
                "type": "invalid_request_error",
                "message": "The provided key does not have the required permissions for this endpoint. "
                "Having the 'rak_read' "
                "permission for this resource would allow this request to continue.",
            },
        ),
        "scope-gh-text": _gh_api_text(
            403,
            "Resource not accessible by personal access token",
            {"x-accepted-github-permissions": "contents=write", "x-ratelimit-remaining": "4890"},
        ),
    },  # fmt: skip
    "rate_limited": {
        "rate-stripe-429": _stripe_api(
            429,
            {
                "type": "invalid_request_error",
                "code": "rate_limit",
                "message": "Too many requests hit the API too quickly. "
                "We recommend an exponential backoff of your requests.",
            },
        ),
        "rate-gh-text": _gh_api_text(
            403,
            "API rate limit exceeded for user ID 81234567.",
            {
                "x-ratelimit-limit": "5000",
                "x-ratelimit-remaining": "0",
                "x-ratelimit-used": "5000",
                "x-ratelimit-resource": "core",
            },
        ),
    },  # fmt: skip
    "wrong_endpoint": {
        "wrong-stripe-attempt": _stripe_attempt(
            404, "Not Found", '{"error": "not_found", "path": "/webhook/stripe"}', "/webhook/stripe"
        ),
        "wrong-gh-panel": _gh_delivery_panel(404, '{"error": "not_found", "path": "/hooks/github"}'),
    },
    "needs_human": {
        "nh-stripe-500": _stripe_api(
            500, {"type": "api_error", "message": "An unknown error occurred while processing your request."}
        ),
        "nh-stripe-idempotency": _stripe_api(
            400,
            {
                "type": "idempotency_error",
                "message": "Keys for idempotent requests can only be used with the same parameters "
                "they were first used with.",
            },
            method="POST",
        ),
        "nh-gh-502": _gh_api_text(502, "Server Error", {"x-ratelimit-remaining": "4211"}),
    },  # fmt: skip
}

# ---------- recipes: label, how many cases, framing ----------

RECIPES: list[tuple[str, str, int]] = [
    ("sig_gh_wrong_secret", "signature_mismatch", 9),
    ("sig_gh_reserialized", "signature_mismatch", 6),
    ("sig_gh_no_header", "signature_mismatch", 3),
    ("sig_stripe_wrong_secret", "signature_mismatch", 6),
    ("sig_pasted", "signature_mismatch", 3),
    ("ts_stripe_old", "timestamp_too_old", 23),
    ("ts_pasted", "timestamp_too_old", 4),
    ("auth_demo_api", "auth_missing_or_expired", 5),
    ("auth_gh_api", "auth_missing_or_expired", 16),
    ("auth_pasted", "auth_missing_or_expired", 6),
    ("scope_demo_api", "insufficient_scope", 5),
    ("scope_gh_api", "insufficient_scope", 17),
    ("scope_pasted", "insufficient_scope", 5),
    ("rate_demo_api", "rate_limited", 4),
    ("rate_gh_api_primary", "rate_limited", 9),
    ("rate_gh_api_secondary", "rate_limited", 9),
    ("rate_pasted", "rate_limited", 5),
    ("timeout_gh", "handler_timeout", 15),
    ("timeout_stripe", "handler_timeout", 12),
    ("schema_gh", "payload_schema_changed", 17),
    ("schema_stripe", "payload_schema_changed", 10),
    ("wrong_gh_path", "wrong_endpoint", 12),
    ("wrong_stripe_path", "wrong_endpoint", 11),
    ("wrong_pasted", "wrong_endpoint", 4),
    ("dup_gh", "duplicate_delivery", 14),
    ("dup_stripe", "duplicate_delivery", 13),
    ("crash_gh", "handler_error", 14),
    ("crash_stripe", "handler_error", 13),
    ("nh_healthy_delivery", "needs_human", 10),
    ("nh_no_delivery", "needs_human", 7),
    ("nh_gh_api_404", "needs_human", 5),
    ("nh_gh_api_5xx", "needs_human", 4),
    ("nh_pasted", "needs_human", 4),
]
GH_WRONG_PATHS = ["/webhook/github", "/hooks/github", "/api/webhooks/github", "/webhooks/github/v2",
                  "/webhooks/gh", "/github/webhook", "/webhooks/github/", "/webhooks/GitHub"]  # fmt: skip
STRIPE_WRONG_PATHS = ["/webhook/stripe", "/stripe/webhook", "/webhooks/stripe-events", "/webhooks/stripe/",
                      "/api/stripe/webhooks", "/webhooks/Stripe", "/hooks/stripe"]  # fmt: skip
GH_SCHEMA = {  # event -> mutations of fields the v1 contract requires (desk/schemas)
    "issues": [{"remove": ["issue.number"]}, {"rename": [["issue.title", "name"]]}, {"remove": ["action"]},
               {"rename": [["repository.full_name", "fullName"]]}],
    "push": [{"remove": ["ref"]}, {"rename": [["repository.full_name", "name_with_owner"]]},
             {"remove": ["head_commit"]}],
    "ping": [{"remove": ["hook_id"]}, {"rename": [["zen", "zen_message"]]}],
}  # fmt: skip
STRIPE_SCHEMA = {
    "payment_intent": ("payment_intent.succeeded", [{"rename": [["data.object.amount", "amount_cents"]]},
                                                    {"remove": ["data.object.currency"]},
                                                    {"rename": [["data.object.status", "state"]]}]),
    "invoice": ("invoice.paid", [{"remove": ["data.object.amount_paid"]},
                                 {"rename": [["data.object.customer", "customer_id"]]}]),
}  # fmt: skip


class Sources:
    """Everything read from the downloaded datasets, in a deterministic order."""

    def __init__(self, root: Path) -> None:
        self.root = root
        ex = root / "octokit-webhooks" / "payload-examples" / "api.github.com"
        self.gh: dict[str, list[str]] = {}  # event -> example file names
        self.payloads: dict[str, Any] = {}
        self.gh_contract_fail: list[str] = []  # real examples that v1's own contract already rejects (skipped)
        for d in sorted(p for p in ex.iterdir() if p.is_dir()):
            files = []
            for f in sorted(d.glob("*.json")):
                if f.stat().st_size > MAX_PAYLOAD_BYTES:
                    continue
                if missing_fields("github", d.name, json.loads(f.read_text(encoding="utf-8"))):
                    self.gh_contract_fail.append(f"{d.name}/{f.name}")
                    continue
                files.append(f.name)
            if files:
                self.gh[d.name] = files
        fixtures = json.loads((root / "stripe-openapi" / "fixtures3.json").read_text(encoding="utf-8"))["resources"]
        spec = json.loads((root / "stripe-openapi" / "spec3.json").read_text(encoding="utf-8"))
        enabled = spec["paths"]["/v1/webhook_endpoints"]["post"]["requestBody"]["content"][
            "application/x-www-form-urlencoded"]["schema"]["properties"]["enabled_events"]["items"]["enum"]  # fmt: skip
        self.stripe: dict[str, list[str]] = {}  # resource -> real event types
        for ev in enabled:
            prefix = ev.rsplit(".", 1)[0]
            if ev != "*" and prefix in fixtures:
                self.stripe.setdefault(prefix, []).append(ev)
        self.stripe = {k: sorted(v) for k, v in sorted(self.stripe.items())}
        self.fixtures = fixtures
        self.stripe_paths = sorted(p for p, ops in spec["paths"].items() if "{" not in p and "get" in ops)
        gh_spec = json.loads((root / "github-rest" / "api.github.com.json").read_text(encoding="utf-8"))
        self.gh_ops: list[dict[str, Any]] = []
        for path, ops in sorted(gh_spec["paths"].items()):
            for method, op in sorted(ops.items()):
                if not isinstance(op, dict) or "responses" not in op or path.count("{") > 3:
                    continue
                codes = sorted(c for c in op["responses"] if c[:1] in "45")
                self.gh_ops.append(
                    {"method": method, "path": path, "tag": (op.get("tags") or ["misc"])[0],
                     "summary": op.get("summary") or "", "doc_url": (op.get("externalDocs") or {}).get("url", ""),
                     "codes": codes}
                )  # fmt: skip
        self.gh_tags = sorted({o["tag"] for o in self.gh_ops})

    def gh_payload(self, event: str, name: str) -> str:
        ref = f"octokit:{event}/{name}"
        if ref not in self.payloads:
            path = self.root / "octokit-webhooks" / "payload-examples" / "api.github.com" / event / name
            self.payloads[ref] = json.loads(path.read_text(encoding="utf-8"))
        return ref

    def stripe_payload(self, resource: str) -> str:
        ref = f"stripe-fixture:{resource}"
        self.payloads.setdefault(ref, self.fixtures[resource])
        return ref


class Generator:
    def __init__(self, src: Sources) -> None:
        self.src = src
        self.rng = random.Random(SEED)
        self.split: dict[str, str] = dict(PINNED)
        self._assign([f"gh:{e}" for e in src.gh])
        self._assign([f"stripe:{r}" for r in src.stripe])
        self._assign([f"ghapi:{t}" for t in src.gh_tags])
        self._assign([f"pasted:{label}:{t}" for label, ts in sorted(PASTED.items()) for t in ts], alternate=True)
        self.customer: dict[tuple[str, str], list[str]] = {}
        for label, templates in CUSTOMER.items():
            order = list(range(len(templates)))
            self.rng.shuffle(order)
            cut = round(len(order) * DEV_SHARE)
            self.customer[(label, "dev")] = [templates[i] for i in sorted(order[:cut])]
            self.customer[(label, "heldout")] = [templates[i] for i in sorted(order[cut:])]
        self.cursor: dict[str, int] = {}
        self.orders: dict[str, list[Any]] = {}
        self.quota: dict[str, tuple[int, int]] = {}

    def _assign(self, units: list[str], alternate: bool = False) -> None:
        free = [u for u in units if u not in self.split]
        self.rng.shuffle(free)
        if alternate:  # small groups (pasted templates per label): alternate so each label has both splits
            for i, u in enumerate(sorted(free)):
                self.split[u] = "dev" if i % 2 == 0 else "heldout"
            return
        cut = round(len(free) * DEV_SHARE)
        for i, u in enumerate(free):
            self.split[u] = "dev" if i < cut else "heldout"

    # ---- helpers ----
    def pick(self, key: str, pool: list[Any]) -> Any:
        """Cycle through a pool (shuffled once per pass) so every source gets used before any repeats."""
        if not pool:
            raise ValueError(f"empty pool for {key}")
        if key in self.orders and sorted(map(str, self.orders[key])) != sorted(map(str, pool)):
            raise ValueError(f"pool for {key} changed between picks")  # one key, one pool
        i = self.cursor.get(key, 0)
        self.cursor[key] = i + 1
        if i % len(pool) == 0:
            order = list(pool)
            self.rng.shuffle(order)
            self.orders[key] = order
        return self.orders[key][i % len(pool)]

    def pick_in_split(self, recipe: str, prefix: str, pool: list[str]) -> str:
        """Pick a source unit for the next case of `recipe`, keeping each recipe near DEV_SHARE dev: the split
        is chosen first (deterministic running quota), then a unit of that split (the other if it has none)."""
        dev, total = self.quota.get(recipe, (0, 0))
        want = "dev" if dev < round(DEV_SHARE * (total + 1)) else "heldout"
        units = [u for u in pool if self.split[f"{prefix}:{u}"] == want]
        if not units:
            want = "heldout" if want == "dev" else "dev"
            units = [u for u in pool if self.split[f"{prefix}:{u}"] == want]
        self.quota[recipe] = (dev + (want == "dev"), total + 1)
        return str(self.pick(f"{recipe}:{prefix}:{want}", units))

    def guid(self) -> str:
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

    def evt_id(self) -> str:
        return "evt_" + "".join(
            self.rng.choices("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", k=24)
        )

    def customer_message(self, label: str, split: str, **ctx: str) -> str:
        template = self.pick(f"cust:{label}:{split}", self.customer[(label, split)])
        return str(template.format(**{"provider": "", "event": "", "api": "the API", "action": "", **ctx}))

    def noise(self, split: str) -> list[dict[str, Any]]:
        """0..NOISE_EVENTS healthy real deliveries from sources of the same split (background traffic)."""
        steps: list[dict[str, Any]] = []
        for _ in range(self.rng.randint(0, NOISE_EVENTS)):
            if self.rng.random() < 0.5:
                ev = self.pick(f"noise-gh:{split}", [e for e in self.src.gh if self.split[f"gh:{e}"] == split])
                steps.append({"gh_hook": self.gh_opt(ev, secret="ok")})
            else:
                res = self.pick(f"noise-st:{split}", [r for r in self.src.stripe if self.split[f"stripe:{r}"] == split])
                steps.append({"stripe_hook": self.stripe_opt(res, secret="ok")})
        return steps

    def gh_opt(self, event: str, **extra: Any) -> dict[str, Any]:
        name = self.pick(f"ghfile:{event}", self.src.gh[event])
        return {"event": event, "payload_ref": self.src.gh_payload(event, name), "delivery": self.guid(),
                "hook_id": self.rng.randint(400000000, 499999999), **extra}  # fmt: skip

    def stripe_opt(self, resource: str, etype: str | None = None, **extra: Any) -> dict[str, Any]:
        return {"payload_ref": self.src.stripe_payload(resource), "event_id": self.evt_id(),
                "type": etype or self.pick(f"sttype:{resource}", self.src.stripe[resource]),
                "created": 1765000000 + self.rng.randint(0, 3_000_000), **extra}  # fmt: skip

    def units(self, prefix: str, pool: list[str]) -> list[str]:
        return [f"{prefix}:{x}" for x in pool]

    def gh_path(self, template: str) -> str:
        out = template
        while "{" in out:
            start = out.index("{")
            name = out[start + 1 : out.index("}", start)]
            if name in ("owner", "org", "enterprise", "username"):
                value = self.rng.choice(OWNERS)
            elif name in ("repo", "repository"):
                value = self.rng.choice(REPOS)
            elif name.endswith(("_id", "_number", "number", "id")):
                value = str(self.rng.randint(10, 99999))
            else:
                value = self.rng.choice(["main", "release-2026-11", "default", "ci"])
            out = out[:start] + value + out[out.index("}", start) + 1 :]
        return out

    # ---- case assembly ----
    def case(self, recipe: str, label: str, source: str, framing: str, setup: list[dict[str, Any]],
             incident: dict[str, Any], expect: dict[str, Any], source_ref: str) -> dict[str, Any]:  # fmt: skip
        return {
            "id": "", "dataset": DATASET, "provenance": "semi-synthetic", "label": label, "recipe": recipe,
            "family": recipe.split("_", 1)[0], "source": source, "source_ref": source_ref, "framing": framing,
            "category": framing, "lang": "en", "scenario": recipe, "split": self.split[source],
            "setup": setup, "incident": incident, "expect": expect,
        }  # fmt: skip

    def webhook_case(self, recipe: str, label: str, provider: str, opt_extra: dict[str, Any],
                     expect: dict[str, Any], events: list[str] | None = None,
                     stripe_resources: list[str] | None = None, mutate: Any = None) -> dict[str, Any]:  # fmt: skip
        if provider == "github":
            ev = self.pick_in_split(recipe, "gh", events or list(self.src.gh))
            source = f"gh:{ev}"
            opt = self.gh_opt(ev, **{"secret": "ok", **opt_extra})
            if mutate:
                opt["patch"] = mutate(ev)
            step = {"gh_hook": opt, "target": True}
            shown_event = ev
            ref = f"octokit/webhooks payload-examples/api.github.com/{ev}/{opt['payload_ref'].split('/', 1)[1]}"
        else:
            res = self.pick_in_split(recipe, "stripe", stripe_resources or list(self.src.stripe))
            source = f"stripe:{res}"
            etype = None
            if mutate:
                etype, patch = mutate(res)
                opt = self.stripe_opt(res, etype, patch=patch, **{"secret": "ok", **opt_extra})
            else:
                opt = self.stripe_opt(res, **{"secret": "ok", **opt_extra})
            step = {"stripe_hook": opt, "target": True}
            shown_event = opt["type"]
            ref = f"stripe/openapi fixtures3.json resources.{res}; event type {opt['type']} from spec3.json"
        split = self.split[source]
        setup = self.noise(split) + [step]
        if recipe.startswith("dup_"):  # the same event (same delivery GUID / event id) sent twice
            first = json.loads(json.dumps(step))
            first.pop("target")
            setup = [*setup[:-1], first, step]
        prov = "GitHub" if provider == "github" else "Stripe"
        msg = self.customer_message(label, split, provider=prov, event=shown_event)
        return self.case(
            recipe, label, source, "delivery", setup, {"delivery": "target", "customer_message": msg}, expect, ref
        )

    def gh_api_case(self, recipe: str, label: str, codes: tuple[str, ...], build: Any,
                    expect: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
        ops = [o for o in self.src.gh_ops if any(c in o["codes"] for c in codes) and o["doc_url"]]
        tag = self.pick_in_split(recipe, "ghapi", sorted({o["tag"] for o in ops}))
        op = self.pick(f"{recipe}:op:{tag}", [o for o in ops if o["tag"] == tag])
        source = f"ghapi:{tag}"
        split = self.split[source]
        path = self.gh_path(op["path"])
        api_opt = {"method": op["method"].upper(), "path": path, **build(op)}
        setup = self.noise(split) + [{"gh_api": api_opt, "target": True}]
        action = op["summary"][:1].lower() + op["summary"][1:] if op["summary"] else "call that endpoint"
        msg = self.customer_message(
            label, split, api="the GitHub API", action=action.rstrip("."), provider="GitHub", event=f"{tag} API"
        )
        ref = f"github/rest-api-description api.github.com.json paths['{op['path']}'].{op['method']}"
        return self.case(
            recipe, label, source, "delivery", setup, {"delivery": "target", "customer_message": msg}, expect, ref
        )

    def demo_api_case(self, recipe: str, label: str, steps: list[dict[str, Any]], expect: dict[str, Any],
                      action: str = "read orders") -> dict[str, Any]:  # fmt: skip
        source = "demo_api"
        split = self.split[source]
        setup = self.noise(split) + steps
        msg = self.customer_message(label, split, api="the Orders API", action=action, provider="", event="")
        ref = "v1 desk/demo_api.py (the app's own simulated Orders API; not a provider format)"
        return self.case(
            recipe, label, source, "delivery", setup, {"delivery": "target", "customer_message": msg}, expect, ref
        )

    def pasted_case(self, recipe: str, label: str) -> dict[str, Any]:
        tid = self.pick_in_split(recipe, f"pasted:{label}", sorted(PASTED[label]))
        source = f"pasted:{label}:{tid}"
        split = self.split[source]
        # names inside the text come from sources of the template's own split
        ev = self.pick(f"{recipe}:ev:{split}", [e for e in self.src.gh if self.split[f"gh:{e}"] == split])
        res = self.pick(f"{recipe}:res:{split}", [r for r in self.src.stripe if self.split[f"stripe:{r}"] == split])
        op = self.pick(
            f"{recipe}:op:{split}",
            [o for o in self.src.gh_ops if o["doc_url"] and self.split[f"ghapi:{o['tag']}"] == split],
        )
        ctx = {"guid": self.guid(), "event": ev if "gh" in tid else self.pick(f"sttype:{res}", self.src.stripe[res]),
               "event_id": self.evt_id(), "owner": self.rng.choice(OWNERS),
               "stripe_path": self.pick(f"{recipe}:sp", self.src.stripe_paths), "doc_url": op["doc_url"],
               "method": op["method"], "gh_path": self.gh_path(op["path"])}  # fmt: skip
        text = PASTED[label][tid](self.rng, ctx)
        msg = self.rng.choice(PASTED_INTRO)
        setup = self.noise(split)
        ref = "composed text; shapes from " + ("github/rest-api-description" if "gh" in tid else "stripe/openapi")
        return self.case(
            recipe,
            label,
            source,
            "pasted",
            setup,
            {"delivery": None, "customer_message": msg, "pasted_text": text},
            {},
            ref,
        )

    # ---- recipes ----
    def make(self, recipe: str, label: str) -> dict[str, Any]:  # noqa: C901 - one branch per recipe, on purpose
        gh_events = list(self.src.gh)
        if recipe == "sig_gh_wrong_secret":
            return self.webhook_case(
                recipe, label, "github", {"secret": "wrong"}, {"status": 400, "sig_reason": "mismatch"}
            )
        if recipe == "sig_gh_reserialized":
            return self.webhook_case(
                recipe, label, "github", {"reserialize": True}, {"status": 400, "sig_reason": "mismatch"}
            )
        if recipe == "sig_gh_no_header":
            return self.webhook_case(
                recipe, label, "github", {"secret": "none"}, {"status": 400, "sig_reason": "missing_header"}
            )
        if recipe == "sig_stripe_wrong_secret":
            return self.webhook_case(
                recipe, label, "stripe", {"secret": "wrong"}, {"status": 400, "sig_reason": "mismatch"}
            )
        if recipe == "ts_stripe_old":
            offset = -self.rng.choice([self.rng.randint(330, 1800), self.rng.randint(1800, 86400)])
            return self.webhook_case(
                recipe, label, "stripe", {"ts_offset": offset}, {"status": 400, "sig_reason": "timestamp_too_old"}
            )
        if recipe in ("timeout_gh", "timeout_stripe"):
            return self.webhook_case(
                recipe,
                label,
                "github" if recipe.endswith("gh") else "stripe",
                {"fault": "slow"},
                {"status": 200, "job_state": "failed", "job_error": "TimeoutError"},
            )
        if recipe in ("crash_gh", "crash_stripe"):
            return self.webhook_case(
                recipe,
                label,
                "github" if recipe.endswith("gh") else "stripe",
                {"fault": "crash"},
                {"status": 200, "job_state": "failed", "job_error": "KeyError"},
            )
        if recipe in ("dup_gh", "dup_stripe"):
            return self.webhook_case(
                recipe, label, "github" if recipe.endswith("gh") else "stripe", {}, {"status": 200, "note": "duplicate"}
            )
        if recipe == "wrong_gh_path":
            return self.webhook_case(
                recipe, label, "github", {"path": self.pick("ghwp", GH_WRONG_PATHS)}, {"status": 404}
            )
        if recipe == "wrong_stripe_path":
            return self.webhook_case(
                recipe, label, "stripe", {"path": self.pick("stwp", STRIPE_WRONG_PATHS)}, {"status": 404}
            )
        if recipe == "schema_gh":
            events = [e for e in GH_SCHEMA if e in self.src.gh]
            return self.webhook_case(
                recipe,
                label,
                "github",
                {},
                {"status": 422},
                events=events,
                mutate=lambda ev: self.pick(f"mut:{ev}", GH_SCHEMA[ev]),
            )
        if recipe == "schema_stripe":
            return self.webhook_case(
                recipe,
                label,
                "stripe",
                {},
                {"status": 422},
                stripe_resources=sorted(STRIPE_SCHEMA),
                mutate=lambda res: (STRIPE_SCHEMA[res][0], self.pick(f"mut:{res}", STRIPE_SCHEMA[res][1])),
            )
        if recipe == "nh_healthy_delivery":
            provider = "github" if self.rng.random() < 0.6 else "stripe"
            return self.webhook_case(
                recipe, label, provider, {}, {"status": 200, "job_state": "done"}, events=gh_events
            )
        if recipe == "nh_no_delivery":
            # no delivery and no error text: the incident does not determine a cause
            split = "dev" if self.rng.random() < DEV_SHARE else "heldout"
            ev = self.pick(f"nh:ev:{split}", [e for e in gh_events if self.split[f"gh:{e}"] == split])
            source = f"gh:{ev}"
            setup = self.noise(split) + [{"gh_hook": self.gh_opt(ev, secret="ok")}]
            msg = self.customer_message(label, split, provider="GitHub", event=ev)
            return self.case(
                recipe,
                label,
                source,
                "customer_only",
                setup,
                {"delivery": None, "customer_message": msg},
                {},
                "octokit/webhooks (healthy background delivery only)",
            )
        if recipe == "auth_demo_api":
            token = self.pick("authtok", ["expired", "expired", "unknown", "none"])
            return self.demo_api_case(
                recipe,
                label,
                [{"api": {"token": "valid"}}, {"api": {"token": token}, "target": True}],
                {"status": 401, "kind": "api_call"},
            )
        if recipe == "scope_demo_api":
            return self.demo_api_case(
                recipe,
                label,
                [{"api": {"token": "valid"}}, {"api": {"token": "noscope"}, "target": True}],
                {"status": 403, "kind": "api_call"},
            )
        if recipe == "rate_demo_api":
            n = self.rng.randint(6, 9)
            return self.demo_api_case(
                recipe,
                label,
                [{"api": {"token": "valid", "repeat": n}, "target": True}],
                {"status": 429, "kind": "api_call"},
            )
        if recipe == "auth_gh_api":

            def build(op: dict[str, Any]) -> dict[str, Any]:
                if self.rng.random() < 0.6:
                    return {
                        "status": 401,
                        "auth": True,
                        "body": {
                            "message": "Bad credentials",
                            "documentation_url": "https://docs.github.com/rest",
                            "status": "401",
                        },
                        "headers": self._gh_headers(limit=60, remaining=self.rng.randint(40, 59)),
                    }
                return {
                    "status": 401,
                    "auth": False,
                    "body": {"message": "Requires authentication", "documentation_url": op["doc_url"], "status": "401"},
                    "headers": self._gh_headers(limit=60, remaining=self.rng.randint(40, 59)),
                }

            return self.gh_api_case(recipe, label, ("401",), build, {"status": 401, "kind": "api_call"})
        if recipe == "scope_gh_api":

            def build(op: dict[str, Any]) -> dict[str, Any]:
                remaining = self.rng.randint(3000, 4990)
                if self.rng.random() < 0.55:
                    perm = self.rng.choice(
                        [
                            "contents",
                            "issues",
                            "pull_requests",
                            "administration",
                            "actions",
                            "metadata",
                            "members",
                            "checks",
                        ]
                    )
                    headers = {
                        **self._gh_headers(5000, remaining),
                        "x-accepted-github-permissions": f"{perm}={self.rng.choice(['read', 'write'])}",
                    }
                    return {
                        "status": 403,
                        "body": {
                            "message": "Resource not accessible by integration",
                            "documentation_url": op["doc_url"],
                            "status": "403",
                        },
                        "headers": headers,
                    }
                granted = self.rng.choice(["read:org", "repo:status, read:user", "public_repo", "gist, read:org"])
                accepted = self.rng.choice(["repo", "admin:org", "repo, workflow", "write:packages", "admin:repo_hook"])
                headers = {
                    **self._gh_headers(5000, remaining),
                    "x-oauth-scopes": granted,
                    "x-accepted-oauth-scopes": accepted,
                }
                return {
                    "status": 403,
                    "body": {
                        "message": "Resource not accessible by personal access token",
                        "documentation_url": op["doc_url"],
                        "status": "403",
                    },
                    "headers": headers,
                }

            return self.gh_api_case(recipe, label, ("403",), build, {"status": 403, "kind": "api_call"})
        if recipe == "rate_gh_api_primary":

            def build(op: dict[str, Any]) -> dict[str, Any]:
                limit = self.rng.choice([5000, 15000])
                status = 429 if "429" in op["codes"] else 403
                ok_headers = [self._gh_headers(limit, r) for r in (2, 1)]
                headers = {**self._gh_headers(limit, 0), "x-ratelimit-used": str(limit), "x-ratelimit-resource": "core"}
                who = self.rng.choice(
                    [
                        f"installation ID {self.rng.randint(10_000_000, 99_999_999)}",
                        f"user ID {self.rng.randint(1_000_000, 99_999_999)}",
                    ]
                )
                return {"status": status, "ok_before": 2, "ok_headers": ok_headers,
                        "body": {"message": f"API rate limit exceeded for {who}.",
                                 "documentation_url": "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api",
                                 "status": str(status)}, "headers": headers}  # fmt: skip

            return self.gh_api_case(recipe, label, ("403", "429"), build, {"kind": "api_call"})
        if recipe == "rate_gh_api_secondary":

            def build(op: dict[str, Any]) -> dict[str, Any]:
                status = 429 if "429" in op["codes"] else 403
                headers = {
                    **self._gh_headers(5000, self.rng.randint(1000, 4900)),
                    "retry-after": str(self.rng.choice([30, 60, 120])),
                }
                return {"status": status, "ok_before": 1, "ok_headers": [self._gh_headers(5000, 4950)],
                        "body": {"message": "You have exceeded a secondary rate limit. Please wait a few minutes "
                                            "before you try again.", "documentation_url": op["doc_url"],
                                 "status": str(status)}, "headers": headers}  # fmt: skip

            return self.gh_api_case(recipe, label, ("403", "429"), build, {"kind": "api_call"})
        if recipe == "nh_gh_api_404":
            # 404 on a real route with a token sent: GitHub answers 404 for a missing resource, a private one the
            # token cannot see, or a typo'd owner/repo. The record alone does not determine which.
            def build(op: dict[str, Any]) -> dict[str, Any]:
                return {
                    "status": 404,
                    "body": {"message": "Not Found", "documentation_url": op["doc_url"], "status": "404"},
                    "headers": self._gh_headers(5000, self.rng.randint(3000, 4990)),
                }

            return self.gh_api_case(recipe, label, ("404",), build, {"status": 404, "kind": "api_call"})
        if recipe == "nh_gh_api_5xx":

            def build(op: dict[str, Any]) -> dict[str, Any]:
                status = self.rng.choice([500, 503])
                msg = "Service Unavailable" if status == 503 else "Server Error"
                return {
                    "status": status,
                    "body": {"message": msg, "documentation_url": op["doc_url"], "status": str(status)},
                    "headers": self._gh_headers(5000, self.rng.randint(3000, 4990)),
                }

            return self.gh_api_case(recipe, label, ("500", "503"), build, {"kind": "api_call"})
        if recipe.endswith("_pasted"):
            return self.pasted_case(recipe, label)
        raise ValueError(f"unknown recipe {recipe}")

    def _gh_headers(self, limit: int, remaining: int) -> dict[str, str]:
        return {"x-github-request-id": f"{self.rng.randint(0, 0xFFFF):04X}:{self.rng.randint(0, 0xFFFFFF):06X}:"
                                      f"{self.rng.randint(0, 0xFFFFFFF):07X}",
                "x-ratelimit-limit": str(limit), "x-ratelimit-remaining": str(remaining),
                "x-ratelimit-reset": str(1765200000 + self.rng.randint(0, 3600))}  # fmt: skip

    def run(self) -> list[dict[str, Any]]:
        cases = [self.make(recipe, label) for recipe, label, n in RECIPES for _ in range(n)]
        self.rng.shuffle(cases)
        for i, c in enumerate(cases, start=1):
            c["id"] = f"ss-{i:04d}"
        return cases


def render(source_root: Path) -> tuple[str, str]:
    """(cases.jsonl text, payloads.json text) for the given dataset root."""
    src = Sources(source_root)
    cases = Generator(src).run()
    used = sorted({ref for c in cases for ref in _refs(c["setup"])})
    payloads = {ref: src.payloads[ref] for ref in used}
    cases_text = "".join(json.dumps(c, ensure_ascii=False, sort_keys=False) + "\n" for c in cases)
    payloads_text = json.dumps(payloads, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    return cases_text, payloads_text


def _refs(setup: list[dict[str, Any]]) -> list[str]:
    return [opt["payload_ref"] for step in setup for opt in step.values() if isinstance(opt, dict)
            and "payload_ref" in opt]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--source", default="G:/datasets/p4", help="folder with github-rest, stripe-openapi, octokit-webhooks"
    )
    p.add_argument("--check", action="store_true", help="compare with frozen/ instead of writing")
    p.add_argument(
        "--version", choices=["v1", "v2"], default="v1", help="v1 (default): frozen/; v2: p4-semisynth-v2 in frozen_v2/"
    )
    args = p.parse_args(argv)
    frozen = FROZEN
    if args.version == "v2":
        from benchmarks.semisynth import generate_v2

        frozen = generate_v2.FROZEN_V2
        cases_text, payloads_text = generate_v2.render(Path(args.source))
    else:
        cases_text, payloads_text = render(Path(args.source))
    targets = {frozen / "cases.jsonl": cases_text, frozen / "payloads.json": payloads_text}
    if args.check:
        same = all(path.read_text(encoding="utf-8") == text for path, text in targets.items())
        print("identical" if same else "DIFFERENT")
        return 0 if same else 1
    frozen.mkdir(parents=True, exist_ok=True)
    for path, text in targets.items():
        path.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {sum(1 for _ in cases_text.splitlines())} cases, {len(payloads_text)} bytes of payloads")
    return 0


if __name__ == "__main__":
    sys.exit(main())
