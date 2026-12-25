"""Application configuration via Pydantic Settings.

All env vars are documented in `.env.example`.
"""

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, PostgresDsn, RedisDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Built-in placeholder used when ``PILGRIM_JWT_SECRET`` is not configured.
# Kept >= 32 bytes so pyjwt (HS256) never warns about key length; the
# startup guard in ``app.core.security`` warns loudly while it is in use
# and refuses to boot ``strict`` auth mode on it.
DEFAULT_JWT_SECRET = "pilgrim-dev-secret-change-me-not-for-prod!!"
# HS256 keys of less than 32 bytes trigger pyjwt's InsecureKeyLengthWarning.
MIN_JWT_SECRET_BYTES = 32


class Settings(BaseSettings):
    """Typed, validated application settings.

    Values are loaded from environment variables and an optional ``.env`` file.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── Application ──────────────────────────────────────────────
    app_name: str = "Pilgrim"
    app_version: str = "0.1.0"
    environment: Literal["local", "dev", "staging", "prod"] = Field(
        default="local",
        validation_alias="PILGRIM_ENVIRONMENT",
    )
    debug: bool = Field(default=False, validation_alias="PILGRIM_DEBUG")
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")

    # ── Database ─────────────────────────────────────────────────
    database_url: PostgresDsn = Field(..., validation_alias="DATABASE_URL")
    database_pool_size: int = Field(
        default=10, ge=1, validation_alias="DB_POOL_SIZE"
    )
    database_max_overflow: int = Field(
        default=20, ge=0, validation_alias="DB_MAX_OVERFLOW"
    )

    # ── Redis ────────────────────────────────────────────────────
    redis_url: RedisDsn = Field(..., validation_alias="REDIS_URL")

    # ── Celery ───────────────────────────────────────────────────
    celery_broker_url: str = Field(
        default="",
        validation_alias="CELERY_BROKER_URL",
    )
    celery_result_backend: str = Field(
        default="",
        validation_alias="CELERY_RESULT_BACKEND",
    )
    celery_task_soft_time_limit_seconds: int = Field(
        default=300,
        ge=1,
        validation_alias="CELERY_SOFT_TIME_LIMIT",
    )
    celery_task_time_limit_seconds: int = Field(
        default=360,
        ge=1,
        validation_alias="CELERY_TIME_LIMIT",
    )

    # ── Stale crawl-job sweep (``pilgrim.maintenance.fail_stale_jobs``) ──
    # A worker killed by the hard time limit, OOM or a restart leaves its
    # job RUNNING; a lost or failed dispatch leaves it QUEUED.  Beat runs
    # the sweep every ``interval`` seconds and fails RUNNING rows idle for
    # longer than CELERY_TIME_LIMIT + ``grace`` and QUEUED rows older than
    # ``queued max age``.
    stale_running_grace_seconds: int = Field(
        default=300,
        ge=0,
        validation_alias="PILGRIM_STALE_RUNNING_GRACE_SECONDS",
    )
    stale_queued_max_age_seconds: int = Field(
        default=3600,
        ge=60,
        validation_alias="PILGRIM_STALE_QUEUED_MAX_AGE_SECONDS",
    )
    stale_job_sweep_interval_seconds: int = Field(
        default=300,
        ge=30,
        validation_alias="PILGRIM_STALE_JOB_SWEEP_INTERVAL_SECONDS",
    )

    # ── Finished-job retention (``pilgrim.maintenance.delete_old_jobs``) ──
    # Finished crawl jobs older than this many days are deleted together
    # with their results; 0 keeps them forever.
    job_retention_days: int = Field(
        default=0,
        ge=0,
        validation_alias="PILGRIM_JOB_RETENTION_DAYS",
    )

    # ── robots.txt (``fetch_options.respect_robots_txt``) ────────────
    robots_user_agent: str = Field(
        default="Pilgrim",
        min_length=1,
        validation_alias="PILGRIM_ROBOTS_USER_AGENT",
        description="Product token matched against robots.txt groups",
    )

    # ── Store catalog crawls (``pilgrim.catalog.tick``) ──────────
    # Beat starts a tick every minute on the ``catalog`` queue; one tick
    # crawls every running catalog run for at most ``tick seconds`` and
    # then hands over to the next tick (state lives in PostgreSQL).
    catalog_enabled: bool = Field(
        default=True,
        description="Schedule the store-catalog tick (needs a catalog worker)",
        validation_alias="PILGRIM_CATALOG_ENABLED",
    )
    catalog_tick_seconds: int = Field(
        default=240,
        ge=30,
        le=290,
        validation_alias="PILGRIM_CATALOG_TICK_SECONDS",
    )
    # Folder the price feeds are written to: ``<dir>/<slug>/<slug>-<ts>.json``.
    catalog_feed_dir: str = Field(
        default="/data/catalog-feeds",
        validation_alias="PILGRIM_CATALOG_FEED_DIR",
    )
    # Feed files kept per source (older ones are deleted after a write).
    catalog_feed_keep: int = Field(
        default=3,
        ge=1,
        le=50,
        validation_alias="PILGRIM_CATALOG_FEED_KEEP",
    )
    # A running crawl rewrites its source's feed this often, so price
    # changes reach readers before a long run ends.
    catalog_feed_refresh_minutes: int = Field(
        default=60,
        ge=5,
        validation_alias="PILGRIM_CATALOG_FEED_REFRESH_MINUTES",
    )

    # ── Auth ─────────────────────────────────────────────────────
    # read-open: GET/HEAD/OPTIONS stay public (local single-user setup);
    # mutations require a bearer token.  strict: *all* endpoints (except
    # /auth/login and /health/*) require a valid token.
    auth_mode: Literal["read-open", "strict"] = Field(
        default="read-open",
        validation_alias="PILGRIM_AUTH_MODE",
    )

    # ── Seed user (core → pilgrim dispatch credentials) ─────────
    # PILGRIM_USERNAME/PILGRIM_PASSWORD ayarlıysa startup'ta idempotent
    # seed edilir (app.core.bootstrap.ensure_seed_user).  Değerleri core
    # .env ile senkron tut — core bunları login için kullanıyor.
    seed_username: str | None = Field(
        default=None,
        # Kullanıcının .env'indeki adlar core'la birebir aynı: aynı isimler
        # her iki tarafta tek-kaynak olur.
        validation_alias=AliasChoices(
            "PILGRIM_SEED_USERNAME", "PILGRIM_USERNAME"
        ),
    )
    seed_password: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "PILGRIM_SEED_PASSWORD", "PILGRIM_PASSWORD"
        ),
    )
    # Change this in any multi-user / exposed deployment.  Secrets shorter
    # than ``MIN_JWT_SECRET_BYTES`` are rejected outright (HS256 security);
    # leaving it unset keeps the placeholder above, which the startup guard
    # announces loudly (strict mode refuses to start on it).
    jwt_secret: str = Field(
        default=DEFAULT_JWT_SECRET,
        validation_alias="PILGRIM_JWT_SECRET",
    )
    jwt_ttl_seconds: int = Field(
        default=3600,
        ge=60,
        validation_alias="PILGRIM_JWT_TTL_SECONDS",
    )

    # ── Rate limit (scrape trigger endpoints) ─────────────────────
    # redis: shared fixed-window counter (api + workers see one limit);
    # memory: per-process fallback (tests / no Redis); off: disabled.
    rate_limit_backend: Literal["redis", "memory", "off"] = Field(
        default="redis",
        validation_alias="PILGRIM_RATE_LIMIT_BACKEND",
    )
    rate_limit_limit: int = Field(
        default=30,
        ge=1,
        validation_alias="PILGRIM_RATE_LIMIT_LIMIT",
    )
    rate_limit_window_seconds: int = Field(
        default=60,
        ge=1,
        validation_alias="PILGRIM_RATE_LIMIT_WINDOW_SECONDS",
    )

    # ── Scrape response cache ─────────────────────────────────────
    # Caches responses keyed by (config_id, url) so repeated posts for the
    # same recipe+URL skip the real fetch.  0 disables.
    scrape_cache_backend: Literal["redis", "memory", "off"] = Field(
        default="redis",
        validation_alias="PILGRIM_SCRAPE_CACHE_BACKEND",
    )
    scrape_cache_ttl_seconds: int = Field(
        default=600,
        ge=0,
        le=900,
        validation_alias="PILGRIM_SCRAPE_CACHE_TTL_SECONDS",
    )

    # ── Scrapling ────────────────────────────────────────────────
    scrapling_browser_install: bool = Field(
        default=False,
        validation_alias="PILGRIM_SCRAPLING_BROWSER_INSTALL",
    )

    # ── Trustpilot trust-score collection ────────────────────────
    # Real trustpilot.com review-page crawling is ToS-sensitive: it must
    # only run on the weekly schedule when explicitly enabled, never as
    # a side effect of a beat tick or a manual API trigger.
    run_trustpilot: bool = Field(
        default=False,
        validation_alias="PILGRIM_RUN_TRUSTPILOT",
    )
    # Politeness jitter (seconds) applied before each Trustpilot job's
    # fetcher starts; 0 disables.  Capped at 30 s per job at the call
    # site so the capped window stays meaningful.
    trustpilot_stagger_seconds: float = Field(
        default=30.0,
        ge=0.0,
        validation_alias="PILGRIM_TRUSTPILOT_STAGGER_SECONDS",
    )
    # Which CrawlConfiguration the Trustpilot gating/stagger applies to.
    trustpilot_config_name: str = Field(
        default="trustpilot-trust-score",
        validation_alias="PILGRIM_TRUSTPILOT_CONFIG_NAME",
    )

    # ── SMTP ──────────────────────────────────────────────────────
    smtp_host: str = Field(
        default="localhost",
        validation_alias="PILGRIM_SMTP_HOST",
    )
    smtp_port: int = Field(
        default=587,
        validation_alias="PILGRIM_SMTP_PORT",
    )
    smtp_username: str | None = Field(
        default=None,
        validation_alias="PILGRIM_SMTP_USERNAME",
    )
    smtp_password: str | None = Field(
        default=None,
        validation_alias="PILGRIM_SMTP_PASSWORD",
    )
    smtp_use_tls: bool = Field(
        default=True,
        validation_alias="PILGRIM_SMTP_USE_TLS",
    )
    smtp_from_address: str = Field(
        default="pilgrim@localhost",
        validation_alias="PILGRIM_SMTP_FROM_ADDRESS",
    )

    # ── AI / LLM ────────────────────────────────────────────────
    ai_enabled: bool = Field(
        default=False,
        validation_alias="PILGRIM_AI_ENABLED",
    )
    llm_provider: Literal["ollama", "openai-compatible"] = Field(
        default="ollama",
        validation_alias="PILGRIM_LLM_PROVIDER",
    )
    # OPENAI_COMPATIBLE provider — any OpenAI-style /v1 endpoint works
    # (manifold gateway, OpenAI, vLLM, LM Studio, ...).
    llm_base_url: str = Field(
        default="https://manifold.gokaygunes.com/gateway/v1",
        validation_alias="LLM_BASE_URL",
    )
    llm_api_key: str = Field(
        default="",
        validation_alias="LLM_API_KEY",
    )
    llm_model: str = Field(
        default="",
        validation_alias="LLM_MODEL",
    )
    ollama_base_url: str = Field(
        default="http://host.docker.internal:11434",
        validation_alias="PILGRIM_OLLAMA_BASE_URL",
    )
    ollama_model: str = Field(
        default="llama3.2",
        validation_alias="PILGRIM_OLLAMA_MODEL",
    )
    ollama_token: str | None = Field(
        default=None,
        validation_alias="PILGRIM_OLLAMA_TOKEN",
    )
    ai_max_html_chars: int = Field(
        default=40000,
        ge=1000,
        le=500000,
        validation_alias="PILGRIM_AI_MAX_HTML_CHARS",
    )
    ai_max_verification_iterations: int = Field(
        default=2,
        ge=1,
        le=5,
        validation_alias="PILGRIM_AI_MAX_VERIFICATION_ITERATIONS",
    )

    # ── Observability ────────────────────────────────────────────
    sentry_dsn: str | None = Field(default=None, validation_alias="SENTRY_DSN")

    # ── Validators ───────────────────────────────────────────────
    @field_validator("jwt_secret", mode="after")
    @classmethod
    def require_long_enough_secret(cls, v: str) -> str:
        """Reject JWT secrets shorter than 32 bytes (HS256 key length)."""
        if len(v.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
            raise ValueError(
                f"PILGRIM_JWT_SECRET must be at least {MIN_JWT_SECRET_BYTES} "
                "bytes for HS256; generate one with `python -c \"import "
                "secrets; print(secrets.token_urlsafe(48))\"`"
            )
        return v

    @field_validator("database_url", mode="after")
    @classmethod
    def require_async_driver(cls, v: PostgresDsn) -> PostgresDsn:
        if not str(v).startswith("postgresql+asyncpg://"):
            raise ValueError(
                "DATABASE_URL must use the postgresql+asyncpg:// driver"
            )
        return v

    @field_validator("celery_broker_url", mode="before")
    @classmethod
    def default_celery_broker(cls, v: str, info) -> str:
        if v:
            return v
        return str(info.data.get("redis_url", ""))

    @field_validator("celery_result_backend", mode="before")
    @classmethod
    def default_celery_backend(cls, v: str, info) -> str:
        if v:
            return v
        return str(info.data.get("redis_url", ""))


@lru_cache
def get_settings() -> Settings:
    """Return a cached ``Settings`` instance."""
    return Settings()
