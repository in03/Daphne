"""
ElevenLabs API client for conversation initiation and context injection.

Uses the official ElevenLabs SDK for:
- Initiating outbound conversations (for reminders)
- Building conversation_initiation_client_data with dynamic variables
- Retrieving conversation history

Transcript storage is handled via post-call webhooks (see webhooks.py).
"""

import logging
from datetime import datetime
from typing import Any

from elevenlabs import AsyncElevenLabs, OutboundCallRecipient

from .config import settings
from .database import (
    get_all_user_lists,
    get_or_create_user,
    get_pending_reminders,
    get_recent_conversation_context,
    get_session,
)

logger = logging.getLogger(__name__)


class ElevenLabsClient:
    """
    Client for ElevenLabs Conversational AI API.

    Wraps the official SDK with context-building logic for Daphne.
    """

    def __init__(
        self,
        api_key: str | None = None,
        agent_id: str | None = None,
    ):
        self.api_key = api_key or settings.elevenlabs_api_key
        self.agent_id = agent_id or settings.elevenlabs_agent_id

        if not self.api_key:
            raise ValueError("ElevenLabs API key is required")

        self._client = AsyncElevenLabs(api_key=self.api_key)

    async def close(self):
        """Close the underlying client."""
        # AsyncElevenLabs doesn't require explicit close, but we keep the interface
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()

    # =========================================================================
    # CONTEXT BUILDING
    # =========================================================================

    async def build_user_context(self, user_id: str) -> dict[str, Any]:
        """
        Build context data for a user to include in conversation initiation.

        This fetches relevant data from the database and structures it for
        injection into the conversation via dynamic variables.

        Args:
            user_id: The user's external ID

        Returns:
            Dictionary of context data suitable for dynamic_variables
        """
        async with await get_session() as session:
            user = await get_or_create_user(session, user_id)

            # Get last 5 conversations verbatim (short convos, so this is fine)
            recent_contexts = await get_recent_conversation_context(session, user.id, limit=5)
            recent_conversations = ""
            if recent_contexts:
                # Format as simple numbered list of recent exchanges
                convos = []
                for i, ctx in enumerate(recent_contexts, 1):
                    # Each context.summary contains the conversation transcript
                    convos.append(f"{i}. {ctx.summary}")
                recent_conversations = "\n".join(convos)
            else:
                recent_conversations = "None yet."

            # Get pending reminders count
            pending_reminders = await get_pending_reminders(session, user.id)
            reminder_count = len(pending_reminders)

            # Get list names for awareness
            user_lists = await get_all_user_lists(session, user.id)
            list_names = [lst.name for lst in user_lists[:5]]  # Top 5 lists

            # Note: current_time is provided by ElevenLabs as system__time, no need to include it
            # user_id is ALSO in ConversationInitiationData for routing, but the agent needs it
            # in dynamic_variables to pass to MCP tools like set_reminder

            return {
                "user_id": user_id,
                "recent_conversations": recent_conversations,
                "pending_reminder_count": reminder_count,
                "user_lists": ", ".join(list_names) if list_names else "None yet.",
            }

    def build_conversation_initiation_data(
        self,
        dynamic_variables: dict[str, Any],
        first_message: str | None = None,
        system_prompt_override: str | None = None,
    ) -> dict[str, Any]:
        """
        Build the conversation_initiation_client_data structure.

        This is the payload sent when starting a new conversation,
        allowing personalization via dynamic variables and overrides.

        Args:
            dynamic_variables: Variables to inject into prompts ({{ var_name }} syntax)
            first_message: Optional override for the agent's first message
            system_prompt_override: Optional complete system prompt replacement

        Returns:
            The conversation_initiation_client_data structure
        """
        data: dict[str, Any] = {
            "type": "conversation_initiation_client_data",
            "dynamic_variables": dynamic_variables,
        }

        # Add overrides if provided
        if first_message or system_prompt_override:
            data["conversation_config_override"] = {"agent": {}}

            if first_message:
                data["conversation_config_override"]["agent"]["first_message"] = first_message

            if system_prompt_override:
                data["conversation_config_override"]["agent"]["prompt"] = {
                    "prompt": system_prompt_override
                }

        return data

    # =========================================================================
    # CONVERSATION INITIATION
    # =========================================================================

    async def initiate_conversation(
        self,
        user_id: str,
        include_context: bool = True,
        first_message: str | None = None,
        additional_variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Build conversation initiation data with optional context injection.

        Use this when starting conversations that need awareness of
        prior context (non-transactional queries).

        Args:
            user_id: The user's external ID
            include_context: Whether to include prior conversation context
            first_message: Optional custom first message
            additional_variables: Additional dynamic variables to include

        Returns:
            The conversation_initiation_client_data to use
        """
        dynamic_vars = {}

        if include_context:
            dynamic_vars = await self.build_user_context(user_id)

        if additional_variables:
            dynamic_vars.update(additional_variables)

        return self.build_conversation_initiation_data(
            dynamic_variables=dynamic_vars,
            first_message=first_message,
        )

    async def initiate_reminder_call(
        self,
        user_id: str,
        phone_number: str,
        reminder_content: str,
        user_name: str | None = None,
    ) -> Any:
        """
        Initiate an outbound call for a reminder using the ElevenLabs SDK.

        Args:
            user_id: The user's external ID
            phone_number: Phone number to call (E.164 format)
            reminder_content: The reminder message
            user_name: Optional user name for personalization

        Returns:
            BatchCallResponse from ElevenLabs
        """
        if not self.agent_id:
            raise ValueError("Agent ID required for outbound calls")

        # Build dynamic variables for the reminder
        dynamic_vars = {
            "user_id": user_id,
            "reminder_content": reminder_content,
            "is_reminder_call": True,
        }

        # Build the reminder-specific first message
        name = user_name or "there"
        first_message = (
            f"Hi {name}! This is Daphne with your reminder: {reminder_content}. "
            "Is there anything else you'd like me to help you with?"
        )

        # Create recipient with dynamic variables
        recipient = OutboundCallRecipient(
            phone_number=phone_number,
            prompt_variables=dynamic_vars,
            first_message=first_message,
        )

        # Use batch calls API for single outbound call
        response = await self._client.conversational_ai.batch_calls.create(
            call_name=f"reminder_{user_id}_{datetime.now().timestamp()}",
            agent_id=self.agent_id,
            recipients=[recipient],
        )

        logger.info(f"Initiated reminder call for user {user_id}: batch_id={response.batch_id}")
        return response

    # =========================================================================
    # CONVERSATION RETRIEVAL (Alternative to webhooks)
    # =========================================================================

    async def get_recent_conversations(
        self,
        user_id: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """
        Fetch recent conversations for a user from ElevenLabs API.

        This can be used as an alternative to webhooks for fetching transcripts,
        though webhooks are preferred for real-time updates.

        Args:
            user_id: The user's external ID
            limit: Maximum number of conversations to fetch

        Returns:
            List of conversation data with transcripts
        """
        try:
            response = await self._client.conversational_ai.conversations.list(
                agent_id=self.agent_id,
                user_id=user_id,
                page_size=limit,
            )

            conversations = []
            for conv in response.conversations or []:
                # Fetch full conversation details including transcript
                if conv.conversation_id:
                    full_conv = await self._client.conversational_ai.conversations.get(
                        conv.conversation_id
                    )
                    conversations.append({
                        "conversation_id": conv.conversation_id,
                        "transcript": full_conv.transcript,
                        "analysis": full_conv.analysis,
                        "metadata": full_conv.metadata,
                    })

            return conversations

        except Exception as e:
            logger.error(f"Failed to fetch conversations for user {user_id}: {e}")
            return []


# =========================================================================
# HELPER FUNCTIONS
# =========================================================================


def create_elevenlabs_client() -> ElevenLabsClient:
    """Create an ElevenLabs client with settings from config."""
    return ElevenLabsClient()


async def get_conversation_context_for_user(user_id: str) -> dict[str, Any]:
    """
    Convenience function to get conversation initiation data for a user.

    This is the main entry point for getting context to inject into
    new conversations.

    Args:
        user_id: The user's external ID

    Returns:
        conversation_initiation_client_data structure
    """
    client = create_elevenlabs_client()
    try:
        return await client.initiate_conversation(user_id=user_id, include_context=True)
    finally:
        await client.close()
