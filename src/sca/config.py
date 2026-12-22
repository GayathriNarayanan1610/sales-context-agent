"""Runtime configuration. Every setting comes from env vars prefixed SCA_ (or a .env file)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SCA_", env_file=".env", extra="ignore")

    # Which adapters to use
    crm_mode: Literal["mock", "salesforce"] = "mock"
    llm_mode: Literal["live", "record", "replay"] = "replay"

    # Data locations
    golden_dir: Path = REPO_ROOT / "evals" / "golden"
    cassette_dir: Path = REPO_ROOT / "evals" / "cassettes"

    # LLM: Azure OpenAI primary, Anthropic fallback, routed by LiteLLM
    azure_deployment: str = "gpt-4o"
    azure_api_base: str | None = None
    azure_api_key: SecretStr | None = None
    azure_api_version: str = "2024-10-21"
    anthropic_model: str = "claude-sonnet-5-5"
    anthropic_api_key: SecretStr | None = None
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 2

    # Salesforce (External Client App, OAuth 2.0 client credentials flow)
    sf_domain: str | None = None  # e.g. "yourname-dev-ed.develop.my.salesforce.com"
    sf_client_id: SecretStr | None = None
    sf_client_secret: SecretStr | None = None
    sf_api_version: str = "v64.0"

    # Seller identity: emails from this domain are our own reps, not the customer
    seller_domain: str = "northwind.io"

    # Reconciliation thresholds
    min_confidence_to_propose: float = 0.6
    close_date_tolerance_days: int = 7
    amount_tolerance_pct: float = 0.10

    # Any LiteLLM model string, e.g. "gemini/<model-id>", "groq/openai/gpt-oss-120b",
    # "ollama_chat/qwen3:8b". Used as primary if Azure/Anthropic are unset, else as fallback.
    alt_model: str | None = None
    alt_api_key: SecretStr | None = None
    alt_api_base: str | None = None  # Ollama: http://localhost:11434

    # --- Phase 2: services, storage, tracing, approvals ---
    database_url: str = "postgresql://sca:sca_local_only@localhost:5432/sca"
    # Where the remote agents live. Empty => run them in-process (tests, local dev).
    email_agent_url: str | None = None  # e.g. http://localhost:8101
    risk_agent_url: str | None = None  # e.g. http://localhost:8102
    a2a_token: SecretStr | None = None  # shared bearer between services (Phase 4: ID tokens)
    a2a_timeout_s: float = 120.0
    api_keys: str = ""  # comma-separated keys accepted by the REST API
    api_url: str = "http://localhost:8000"  # used by the MCP server
    api_key: SecretStr | None = None  # key the MCP server and CLI send to the API
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    environment: str = "local"
    # Health scoring: days without a customer reply before a deal counts as stalled
    stalled_after_days: int = 14

    # --- Phase 3 ---
    # Email source: labelled synthetic threads, or a real Gmail mailbox (read-only scope)
    email_source: Literal["synthetic", "gmail"] = "synthetic"
    gmail_client_secrets: Path = REPO_ROOT / ".secrets" / "gmail-client.json"
    gmail_token_file: Path = REPO_ROOT / ".secrets" / "gmail-token.json"
    gmail_lookback_days: int = 180
    gmail_max_threads: int = 20

    # Prompt-injection screening
    injection_classifier: bool = False  # needs `uv sync --extra guard`
    injection_threshold: float = 0.5

    # Thread memory (pgvector): embed every message, retrieve older context for long threads
    memory_enabled: bool = False
    embedding_model: str = "gemini/gemini-embedding-001"  # any LiteLLM embedding model
    embedding_dim: int = 768
    embedding_api_key: SecretStr | None = None
    prompt_max_messages: int = 12  # newest N messages verbatim; older ones by retrieval
    memory_top_k: int = 4

    # Change-triggered runs
    event_bus: Literal["memory", "pubsub"] = "memory"
    gcp_project: str = "sca-local"
    pubsub_topic: str = "account-events"
    pubsub_subscription: str = "account-events-worker"
    run_debounce_minutes: int = 10  # also stops our own approved writes re-triggering a run

    # Review UI sign-in (Google ID tokens) and CORS
    google_client_id: str | None = None
    reviewer_emails: str = ""  # comma-separated allowlist
    ui_origins: str = "http://localhost:5173"

    # --- Phase 4: Cloud Run ---
    # How services authenticate to each other: a shared bearer token (local, compose), or
    # Google ID tokens from each service's own service account (Cloud Run).
    a2a_auth: Literal["token", "google"] = "token"
    a2a_allowed_callers: str = ""  # comma-separated service-account emails (agents accept)
    # Pub/Sub push to the worker service: the OIDC audience and the pushing service account
    pubsub_push_audience: str | None = None
    pubsub_push_callers: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
