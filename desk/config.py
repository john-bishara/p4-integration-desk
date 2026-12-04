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
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    db_path: str = str(ROOT / "data" / "desk.db")
    stripe_secret: str = OFFLINE_DEMO_STRIPE_SECRET
    github_secret: str = OFFLINE_DEMO_GITHUB_SECRET
    reviewer_password: str = ""          # empty = login disabled (fail closed)
    session_secret: str = field(default_factory=lambda: secrets.token_hex(32))
    demo_faults: bool = False            # honour X-Desk-Demo-Fault (off unless set; start.py turns it on locally)
    read_only: bool = False              # hosted demo: block every write
    rate_limit_per_minute: int = 60      # per IP, applied in read-only mode
    open_actions: bool = True            # False: break-it and diagnosing need the reviewer login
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


def load_settings(env_file: Path | None = ROOT / ".env") -> Settings:
    if env_file is not None:
        _load_dotenv(env_file)
    e = os.environ.get
    s = Settings()
    s.db_path = e("DESK_DB", s.db_path)
    s.stripe_secret = e("STRIPE_WEBHOOK_SECRET") or s.stripe_secret
    s.github_secret = e("GITHUB_WEBHOOK_SECRET") or s.github_secret
    s.reviewer_password = e("REVIEWER_PASSWORD", "")
    s.session_secret = e("SESSION_SECRET") or s.session_secret
    s.demo_faults = _flag("DEMO_FAULTS", "0")
    s.read_only = _flag("DEMO_READ_ONLY", "0")
    s.rate_limit_per_minute = int(e("RATE_LIMIT_PER_MINUTE", "60"))
    s.open_actions = _flag("OPEN_ACTIONS", "1")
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
    return s
