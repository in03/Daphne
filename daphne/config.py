"""Configuration for Daphne agent."""

import os
from pathlib import Path

from dotenv import load_dotenv

from .phone import normalize_phone
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _find_and_load_dotenv():
    """Find .env file and load it into os.environ early."""
    env_paths = [
        Path.cwd() / ".env",
        Path(__file__).parent.parent / ".env",
    ]
    for env_path in env_paths:
        if env_path.exists():
            load_dotenv(env_path, override=True)
            return env_path
    return None


# Load .env into os.environ FIRST, before anything else reads env vars
_env_path = _find_and_load_dotenv()


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=str(_env_path) if _env_path else ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM Configuration
    google_api_key: str = Field(default="", description="Google AI API key for Gemini")
    llm_model: str = Field(default="google-gla:gemini-2.5-flash", description="Marvin LLM string, model to use")

    # OpenAI (for Tier 2 local recall embeddings)
    openai_api_key: str = Field(default="", description="OpenAI API key for embeddings (env: OPENAI_API_KEY)")

    # Working memory eviction (Tier 2): evict oldest keys when count exceeds this
    working_memory_eviction_threshold: int = Field(
        default=20,
        description="Evict working memory keys to local store when count exceeds this (env: WORKING_MEMORY_EVICTION_THRESHOLD)",
    )

    # Graphiti MCP Server
    graphiti_mcp_url: str = Field(default="http://localhost:8000/mcp", description="Graphiti MCP server endpoint")

    # Default group ID for single-user mode
    default_group_id: str = Field(default="daphne", description="Default group ID for memories")

    # Telnyx (optional - for SMS support)
    telnyx_api_key: str = Field(default="", description="Telnyx API key")
    telnyx_phone_number: str = Field(default="", description="Telnyx phone number (E.164)")

    # SMS Webhook Server
    sms_webhook_host: str = Field(default="0.0.0.0", description="SMS webhook server host")
    sms_webhook_port: int = Field(default=8080, description="SMS webhook server port")

    # Data directory for SQLite (reminders.db, memory.db). Default: project root.
    data_dir: str | None = Field(default=None, description="Directory for SQLite DBs (env: DATA_DIR)")

    # Chat frontend auth (token signing secret - set for production)
    chat_auth_secret: str = Field(
        default="dev-secret-change-in-production",
        description="Secret for signing chat auth tokens",
    )

    # Comma-separated phone numbers allowed to use the chat frontend
    # e.g. "+61412345678,+61498765432"
    chat_allowed_phones: str = Field(
        default="",
        description="Comma-separated whitelist of phone numbers for chat auth",
    )

    def is_phone_allowed(self, phone: str) -> bool:
        """Check if a phone number is on the whitelist. Empty whitelist = allow all.
        Both the input and whitelist entries are normalized to E.164 for consistent matching.
        """
        if not self.chat_allowed_phones.strip():
            return True
        normalized = normalize_phone(phone)
        if not normalized:
            return False
        allowed_raw = [p.strip() for p in self.chat_allowed_phones.split(",") if p.strip()]
        allowed_normalized = {normalize_phone(p) for p in allowed_raw if normalize_phone(p)}
        return normalized in allowed_normalized

    def get_telnyx_client(self):
        """Get a Telnyx client if configured. Returns None if not."""
        if not self.telnyx_api_key:
            return None
        try:
            from telnyx import Telnyx
            return Telnyx(api_key=self.telnyx_api_key)
        except ImportError:
            return None


settings = Settings()

# Ensure API keys are in os.environ for libraries that read them directly
if settings.google_api_key:
    os.environ.setdefault("GOOGLE_API_KEY", settings.google_api_key)
if settings.openai_api_key:
    os.environ.setdefault("OPENAI_API_KEY", settings.openai_api_key)
