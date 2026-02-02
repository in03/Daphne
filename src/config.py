"""Configuration management using Pydantic Settings."""

from pydantic_settings import BaseSettings
from pydantic import Field
from pathlib import Path


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # ElevenLabs
    elevenlabs_api_key: str = Field(default="", description="ElevenLabs API key")
    elevenlabs_agent_id: str = Field(default="", description="ElevenLabs Agent ID")
    elevenlabs_webhook_secret: str = Field(
        default="", description="ElevenLabs webhook HMAC secret for signature verification"
    )

    # Neo4j Graph Database
    neo4j_uri: str = Field(
        default="bolt://localhost:7687",
        description="Neo4j connection URI",
    )
    neo4j_username: str = Field(
        default="neo4j",
        description="Neo4j username",
    )
    neo4j_password: str = Field(
        default="password",
        description="Neo4j password",
    )
    neo4j_database: str = Field(
        default="neo4j",
        description="Neo4j database name",
    )

    # MCP Server
    mcp_server_host: str = Field(default="0.0.0.0", description="MCP server host")
    mcp_server_port: int = Field(default=8000, description="MCP server port")
    mcp_auth_token: str = Field(default="", description="Bearer token for MCP server authentication")
    admin_token: str = Field(default="", description="Token for admin dashboard access")

    # Webhook Server
    webhook_host: str = Field(default="0.0.0.0", description="Webhook server host")
    webhook_port: int = Field(default=8001, description="Webhook server port")

    # Twilio (optional SMS failover)
    twilio_account_sid: str = Field(default="", description="Twilio Account SID")
    twilio_auth_token: str = Field(default="", description="Twilio Auth Token")
    twilio_phone_number: str = Field(default="", description="Twilio phone number")

    # Scheduler
    reminder_check_interval_seconds: int = Field(
        default=30, description="How often to check for due reminders"
    )
    reminder_retry_attempts: int = Field(
        default=3, description="Number of retry attempts for failed reminders"
    )

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": False,
        "extra": "ignore",  # Allow extra fields (like GOOGLE_API_KEY for ADK)
    }


settings = Settings()

