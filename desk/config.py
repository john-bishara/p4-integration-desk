"""Settings read from environment variables (see .env.example). No secrets live in code.

The two webhook secrets fall back to clearly-labelled *offline demo* values so the app runs
without any account. Real Stripe / GitHub secrets go in .env.
"""
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
OFFLINE_DEMO_STRIPE_SECRET = "whsec_offline_demo_not_a_real_secret"
OFFLINE_DEMO_GITHUB_SECRET = "offline-demo-not-a-real-secret"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
# Host headers the app answers to (DNS-rebinding guard, desk/security.py): loopback names and the hosted read-only
# demos (Hugging Face Spaces, Fly). The in-process clients' names (`testserver`, `desk.internal`) are not on it: the
# guard admits them only from an in-process client (desk/security.py IN_PROCESS_HOSTS), never from a socket.
DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]", "*.hf.space", "p4-integration-desk-demo.fly.dev")
MIN_REVIEWER_PASSWORD_CHARS = 12  # enforced at start-up on a writable server that is not bound to loopback


class UnsafeConfig(RuntimeError):
    """The settings would expose a writable server with public defaults; the app refuses to start."""


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader (KEY=VALUE lines). Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _flag(name: str, default: str) -> bool:
    """A 1/0 switch. Empty (as in .env.example's `OPEN_ACTIONS=`) counts as not set, so the default applies."""
    value = os.environ.get(name, "").strip() or default
    return value.lower() in {"1", "true", "yes", "on"}


def is_loopback(host: str) -> bool:
    return host.strip().lower() in LOOPBACK_HOSTS


@dataclass
class Settings:
    db_path: str = str(ROOT / "data" / "desk.db")
    stripe_secret: str = OFFLINE_DEMO_STRIPE_SECRET
    github_secret: str = OFFLINE_DEMO_GITHUB_SECRET
    reviewer_password: str = ""          # empty = login disabled (fail closed)
    reviewer_password_hash: str = ""     # scrypt hash (desk/passwords.py); when set, the only thing checked
    session_secret: str = field(default_factory=lambda: secrets.token_hex(32))
    demo_faults: bool = False            # honour X-Desk-Demo-Fault (off unless set; start.py turns it on locally)
    read_only: bool = False              # hosted demo: block every write
    rate_limit_per_minute: int = 60      # per IP, applied in read-only mode and on any non-loopback bind
    open_actions: bool = True            # False: break-it and diagnosing need the reviewer login
                                         # (env default: 1 on a loopback bind, 0 otherwise)
    bind_host: str = "127.0.0.1"         # DESK_HOST, the address the server listens on (start.py, Docker)
    public_reads: bool = True            # False: every page except /try, /login needs the reviewer login
                                         # (env default: on only for a loopback bind with OPEN_ACTIONS=1)
    allowed_hosts: tuple = DEFAULT_ALLOWED_HOSTS  # Host header allowlist (ALLOWED_HOSTS, comma-separated)
    allow_demo_secrets: bool = False     # ALLOW_DEMO_SECRETS=1: start a reachable writable server anyway
    security_headers: bool = True        # CSP, nosniff, Referrer-Policy, Permissions-Policy (HSTS if https only)
    session_https_only: bool = False     # True on HTTPS hosts: session cookie gets the Secure flag
    client_ip_header: str = ""           # e.g. Fly-Client-IP: a header the host's proxy sets (clients cannot)
    handler_timeout_s: float = 2.0
    engine: str = "offline"              # offline | claude
    triage_model: str = "claude-haiku-5-5"
    diagnose_model: str = "claude-sonnet-5-5"
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 3
    cassette_dir: str = str(ROOT / "evals" / "cassettes")
    cassette_mode: str = "off"           # off | record | replay
    try_live: bool = False               # "Try it" page: live Claude on pasted text (also needs ANTHROPIC_API_KEY)
    try_live_daily_cap_usd: float = 1.0  # hard daily spend cap for that live mode, all visitors together
    try_live_per_ip_per_day: int = 3     # live tries per visitor address per day
    claude_daily_cap_usd: float = 5.0    # hard daily spend cap for live "claude" engine runs (all users), in the DB
    claude_run_max_usd: float = 1.5      # reserved per live run; the loop stops before a run could pass it
    claude_max_concurrent: int = 2       # live Claude runs at once (engine runs and live tries together)
    incidents_per_ip_per_minute: int = 10  # incident creation per visitor address (claude engine, or exposed)
    max_unsigned_body_bytes: int = 8192  # unsigned / bad-signature / unknown-path bodies are stored cut to this
    max_deliveries: int = 20_000         # retention: older deliveries nothing refers to are pruned past this
    max_audit_rows: int = 1_000_000      # audit retention, oldest first; pruning deliveries never deletes audit rows
    github_body_dedupe: bool = True      # a signed GitHub body already queued under another delivery id is a duplicate


def load_settings(env_file: Path | None = ROOT / ".env") -> Settings:
    if env_file is not None:
        _load_dotenv(env_file)
    def e(name: str, default: str | None = None) -> str | None:
        """An empty value (`NAME=` in .env, or `${NAME:-}` in compose.yaml) counts as not set."""
        value = os.environ.get(name, "")
        return value if value.strip() else default
    s = Settings()
    s.db_path = e("DESK_DB", s.db_path)
    s.stripe_secret = e("STRIPE_WEBHOOK_SECRET") or s.stripe_secret
    s.github_secret = e("GITHUB_WEBHOOK_SECRET") or s.github_secret
    s.reviewer_password = e("REVIEWER_PASSWORD", "")
    s.reviewer_password_hash = (e("REVIEWER_PASSWORD_HASH", "") or "").strip()
    s.session_secret = e("SESSION_SECRET") or s.session_secret
    s.demo_faults = _flag("DEMO_FAULTS", "0")
    s.read_only = _flag("DEMO_READ_ONLY", "0")
    s.rate_limit_per_minute = int(e("RATE_LIMIT_PER_MINUTE", "60"))
    s.bind_host = e("DESK_HOST", s.bind_host).strip() or s.bind_host
    loopback = is_loopback(s.bind_host)
    s.open_actions = _flag("OPEN_ACTIONS", "1" if loopback else "0")
    s.public_reads = _flag("PUBLIC_READS", "1" if loopback and s.open_actions else "0")
    hosts = e("ALLOWED_HOSTS", "").strip()
    s.allowed_hosts = tuple(h.strip().lower() for h in hosts.split(",") if h.strip()) if hosts else DEFAULT_ALLOWED_HOSTS
    s.allow_demo_secrets = _flag("ALLOW_DEMO_SECRETS", "0")
    s.session_https_only = _flag("SESSION_HTTPS_ONLY", "0")
    s.client_ip_header = e("CLIENT_IP_HEADER", "")
    s.handler_timeout_s = float(e("HANDLER_TIMEOUT_S", "2.0"))
    s.engine = e("DESK_ENGINE", "offline")
    s.triage_model = e("DESK_TRIAGE_MODEL", s.triage_model)
    s.diagnose_model = e("DESK_DIAGNOSE_MODEL", s.diagnose_model)
    s.cassette_mode = e("DESK_CASSETTES", "off")
    s.try_live = _flag("TRY_LIVE_CLAUDE", "0")
    s.try_live_daily_cap_usd = float(e("TRY_LIVE_DAILY_CAP_USD", "1.0"))
    s.try_live_per_ip_per_day = int(e("TRY_LIVE_PER_IP_PER_DAY", "3"))
    s.claude_daily_cap_usd = float(e("CLAUDE_DAILY_CAP_USD", str(s.claude_daily_cap_usd)))
    s.claude_run_max_usd = float(e("CLAUDE_RUN_MAX_USD", str(s.claude_run_max_usd)))
    s.claude_max_concurrent = max(1, int(e("CLAUDE_MAX_CONCURRENT", str(s.claude_max_concurrent))))
    s.incidents_per_ip_per_minute = int(e("INCIDENTS_PER_IP_PER_MINUTE", str(s.incidents_per_ip_per_minute)))
    s.max_deliveries = int(e("DESK_MAX_DELIVERIES", str(s.max_deliveries)))
    s.max_audit_rows = int(e("DESK_MAX_AUDIT_ROWS", str(s.max_audit_rows)))
    s.github_body_dedupe = _flag("GITHUB_BODY_DEDUPE", "1")
    return s


def exposed(settings: Settings) -> bool:
    """A writable server that others can reach: not the read-only demo and not bound to loopback."""
    return not settings.read_only and not is_loopback(settings.bind_host)


def enforce_config(settings: Settings) -> None:
    """Refuse to start a reachable writable server with public defaults (M-4, L-10). Loopback runs and the
    read-only demo are never refused, so `python start.py --seed` keeps working with no .env at all."""
    if not exposed(settings):
        return
    problems = []
    demo = [name for name, value, public in (
        ("STRIPE_WEBHOOK_SECRET", settings.stripe_secret, OFFLINE_DEMO_STRIPE_SECRET),
        ("GITHUB_WEBHOOK_SECRET", settings.github_secret, OFFLINE_DEMO_GITHUB_SECRET)) if value == public]
    if demo and not settings.allow_demo_secrets:
        problems.append(f"{' and '.join(demo)} use the public offline demo value, so anyone can sign webhooks for "
                        "this server. Set real secrets in .env, or ALLOW_DEMO_SECRETS=1 for a throwaway demo")
    if (settings.reviewer_password and not settings.reviewer_password_hash
            and len(settings.reviewer_password) < MIN_REVIEWER_PASSWORD_CHARS):
        problems.append(f"REVIEWER_PASSWORD is shorter than {MIN_REVIEWER_PASSWORD_CHARS} characters")
    from desk.passwords import parse_hash  # lazy: the browser (Pyodide) bundle ships config.py without it

    if settings.reviewer_password_hash and parse_hash(settings.reviewer_password_hash) is None:
        problems.append("REVIEWER_PASSWORD_HASH is not a hash made by `python -m desk.passwords`")
    if problems:
        raise UnsafeConfig(f"Refusing to start a writable server on {settings.bind_host} (DEMO_READ_ONLY=0): "
                           + "; ".join(problems) + ".")
