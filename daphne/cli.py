"""Terminal chat interface for Daphne."""

import asyncio
import sys
from datetime import UTC, datetime, timezone, timedelta

import marvin
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from .agent import get_agent, set_session_user_id
from .config import settings
from .phone import normalize_phone
from .working_memory import format_working_memory, get_working_memory

console = Console()


def print_welcome():
    """Print welcome message."""
    console.print()
    console.print(
        Panel.fit(
            "[bold blue]Daphne[/bold blue] - Personal Knowledge Assistant\n"
            "[dim]Type your message, or 'quit' to exit[/dim]",
            border_style="blue",
        )
    )
    console.print()


async def _build_instructions_for_phone(phone: str) -> str:
    """Build per-turn instructions with working memory and phone as user_id/group_id (no auth)."""
    now_utc = datetime.now(UTC)
    now_aest = now_utc.astimezone(timezone(timedelta(hours=10)))
    memory = await get_working_memory(phone)
    memory_block = format_working_memory(memory)
    return (
        f"## Working Memory\n{memory_block}\n\n"
        f"The user's phone number is {phone}. "
        f"Use this exact value as: user_id for update_context and local_recall, "
        f"phone_number for reminders, and group_id for deep_recall and archive_memory.\n"
        f"Current time: {now_aest.strftime('%Y-%m-%d %H:%M %Z')} "
        f"(UTC: {now_utc.strftime('%Y-%m-%dT%H:%M:%S+00:00')})"
    )


async def run_chat():
    """Async chat loop using Marvin threads. Optional phone scopes memory to that user (no auth)."""
    agent = get_agent()

    print_welcome()

    # Optional phone: scope working memory and Graphiti to this user (no verification)
    raw_phone = Prompt.ask(
        "[dim]Phone number (optional, for your personal memory; press Enter for shared CLI)[/dim]",
        default="",
    ).strip()
    phone = normalize_phone(raw_phone) if raw_phone else None
    thread_id = f"cli-{phone}" if phone else "cli"
    thread = marvin.Thread(id=thread_id)
    if phone:
        console.print(f"[dim]Using personal memory for {phone}[/dim]\n")

    while True:
        try:
            user_input = Prompt.ask("[green]You[/green]")

            if user_input.lower() in ("quit", "exit", "q"):
                console.print("[dim]Goodbye![/dim]")
                return

            if not user_input.strip():
                continue

            if phone:
                set_session_user_id(phone)
                instructions = await _build_instructions_for_phone(phone)
                response = await marvin.say_async(
                    user_input, agent=agent, thread=thread, instructions=instructions
                )
            else:
                set_session_user_id("cli")
                response = await marvin.say_async(user_input, agent=agent, thread=thread)

            if response:
                console.print(f"\n[blue]Daphne:[/blue] {response}\n")

        except KeyboardInterrupt:
            console.print("\n[dim]Goodbye![/dim]")
            return
        except Exception as e:
            console.print(f"[red]Error:[/red] {e}")


def main():
    """Entry point for CLI."""
    if not settings.google_api_key:
        console.print("[red]Error:[/red] GOOGLE_API_KEY not set. Please add it to your .env file.")
        sys.exit(1)

    try:
        asyncio.run(run_chat())
    except KeyboardInterrupt:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
