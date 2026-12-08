"""Application settings (env-driven, optional repo-root .env)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[4]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://p4:p4@localhost:5432/p4"
    checkpoint_database_url: str = "postgresql://p4:p4@localhost:5432/p4"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-only-change-me"  # PUBLIC_JWT_DEFAULT: refused at startup
    jwt_ttl_s: int = 3600
    fernet_key: str | None = None
    embedder: Literal["fastembed", "fake"] = "fastembed"
    confidence_threshold: float = 0.80  # rules and every non-LLM classifier
    llm_confidence_threshold: float = 0.70  # ClaudeClassifier verdicts only (DECISIONS #56, dev rows only)
    hmac_tolerance_s: int = 300
    # Login throttle (Redis fixed windows): failed attempts per (normalised e-mail, client IP), per e-mail from any
    # address (a higher backstop against spread-out guessing; L-4) and per client IP.
    login_max_failures_per_email: int = 5
    login_max_failures_per_email_any_ip: int = 50
    login_max_failures_per_ip: int = 20
    login_window_s: int = 900
    # JWT claims checked on every request (L-5)
    jwt_issuer: str = "p4desk"
    jwt_audience: str = "p4desk-api"
    # Invalid-signature webhook posts per (workspace, provider); valid posts are never limited.
    webhook_invalid_sig_limit: int = 60
    webhook_invalid_sig_window_s: int = 60
    # Unsigned posts (M-2): stored cut to this many bytes, and deleted by the worker's retention job once older than
    # the age, or past the newest `unsigned_retention_max_rows` (0 turns either rule off).
    unsigned_body_max_bytes: int = 8192
    unsigned_retention_days: float = 7.0
    unsigned_retention_max_rows: int = 10000
    # GitHub signs only the body (no timestamp, no delivery id): a signed body already accepted in the last 24 h under
    # another X-GitHub-Delivery is a duplicate (L-2, M-1). Read through `core.ops_settings`; the benchmark never
    # goes through the gateway.
    github_body_dedupe: bool = True
    # Live triage (M-1): a daily spend cap kept in Postgres (all workspaces, and per workspace), reserved at the
    # worst case before each Claude call and settled to the metered cost; and Claude calls per (workspace,
    # provider) per window. Over either limit the delivery is not sent to Claude and goes to a human.
    llm_daily_cap_usd: float = 5.0
    llm_workspace_daily_cap_usd: float = 2.0
    llm_rate_limit: int = 20
    llm_rate_window_s: int = 60
    # Draft replies (L-13): a URL whose host is not one of these domains (or a subdomain) flags the reply, and a
    # flagged reply is never routed to approval.
    reply_url_allowed_domains: str = "stripe.com,github.com,githubstatus.com"
    # The provider-inspector MCP child connects with this URL (a read-only role; L-6). Unset: only APP_ENV=test/dev
    # fall back to DATABASE_URL (with a warning); production runs the inspector disabled.
    inspector_database_url: str | None = None
    # net_probe connects only to these ports (I-2), comma-separated
    net_probe_allowed_ports: str = "80,443,8080,8443"
    # Open SSE trace streams per user at once (I-6)
    sse_max_streams_per_user: int = 5
    # Operational knobs; read through `core.ops_settings` (process environment first, live; then this, incl. .env).
    healthy_short_circuit: bool = True
    webhook_secret_cache_ttl_s: float = 30.0
    mcp_call_deadline_s: float = 30.0
    # Webhook outbox (DECISIONS #69): a directory on a PERSISTENT local disk for the fsync'd SQLite file the 202
    # waits for. Empty = off: the 202 waits for Postgres' own synchronous commit, as before. Read at start-up.
    webhook_outbox_dir: str = ""
    # Failed replays of one outbox entry (for a reason of its own) before it moves to the dead-letter table.
    webhook_outbox_max_attempts: int = 40
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_host: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    llm_mode: Literal["off", "replay", "live"] = "off"
    anthropic_api_key: str | None = None
    # "test" lets the app start with the public defaults below (and /healthz reports them); anything else refuses.
    # "dev" and "test" also serve /docs, /redoc and /openapi.json (I-1) and let the inspector fall back to
    # DATABASE_URL (L-6); "dev" does NOT relax the secret checks.
    app_env: Literal["production", "dev", "test"] = "production"


PUBLIC_JWT_DEFAULT = "dev-only-change-me"
MIN_JWT_SECRET_LEN = 32


def config_problems(settings: Settings) -> list[str]:
    """Secrets the app must not run without. Messages name the env var, never a value."""
    problems = []
    if settings.jwt_secret == PUBLIC_JWT_DEFAULT or len(settings.jwt_secret) < MIN_JWT_SECRET_LEN:
        problems.append(f"JWT_SECRET is the public default or shorter than {MIN_JWT_SECRET_LEN} characters")
    if not settings.fernet_key:
        problems.append("FERNET_KEY is not set")
    return problems


def enforce_config(settings: Settings) -> None:
    """Refuse to start outside test settings when a required secret is missing or public."""
    problems = config_problems(settings)
    if problems and settings.app_env != "test":
        raise RuntimeError(
            "refusing to start: " + "; ".join(problems) + ". Set JWT_SECRET and FERNET_KEY in the repo-root .env."
        )


def is_dev_or_test(settings: Settings) -> bool:
    return settings.app_env in ("dev", "test")


def csv_set(value: str) -> list[str]:
    """A comma-separated setting as a list of non-empty, stripped, lower-cased items."""
    return [part.strip().lower() for part in value.split(",") if part.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
