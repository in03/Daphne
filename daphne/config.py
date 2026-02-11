"""Configuration for Daphne agent."""

import os
from pathlib import Path

from dotenv import load_dotenv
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

    # Graphiti MCP Server
    graphiti_mcp_url: str = Field(default="http://localhost:8000/mcp", description="Graphiti MCP server endpoint")

    # Default group ID for single-user mode
    default_group_id: str = Field(default="daphne", description="Default group ID for memories")

    # Conversation window
    context_window_max_messages: int = Field(default=10, description="Max messages in conversation window")
    context_window_max_age_minutes: int = Field(default=30, description="Max age of messages in window")

    # Twilio (optional - for SMS support)
    twilio_account_sid: str = Field(default="", description="Twilio Account SID")
    twilio_auth_token: str = Field(default="", description="Twilio Auth Token")
    twilio_phone_number: str = Field(default="", description="Twilio phone number")

    # SMS Webhook Server
    sms_webhook_host: str = Field(default="0.0.0.0", description="SMS webhook server host")
    sms_webhook_port: int = Field(default=8080, description="SMS webhook server port")

    def get_twilio_client(self):
        """Get a Twilio client if credentials are configured."""
        if not self.twilio_account_sid or not self.twilio_auth_token:
            return None
        try:
            from twilio.rest import Client
            return Client(self.twilio_account_sid, self.twilio_auth_token)
        except ImportError:
            return None


settings = Settings()

# Ensure API keys are in os.environ for libraries that read them directly
if settings.google_api_key:
    os.environ.setdefault("GOOGLE_API_KEY", settings.google_api_key)
