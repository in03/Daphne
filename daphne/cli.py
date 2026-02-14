"""Terminal chat interface for Daphne."""

import asyncio
import sys
from datetime import UTC, datetime, timedelta, timezone

import marvin
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from .agent import get_agent
from .config import settings
from .conversation_handler import ConversationLogHandler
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


async def _build_cli_instructions() -> str:
    """Build per-turn instructions with working memory for CLI user."""
    now_utc = datetime.now(UTC)
    now_aest = now_utc.astimezone(timezone(timedelta(hours=10)))

    memory = await get_working_memory("cli")
    memory_block = format_working_memory(memory)

    return (
        f"## Working Memory\n{memory_block}\n\n"
        f"The user is using the CLI terminal. "
        f"Use 'cli' as the user_id parameter for update_context "
        f"and the phone_number parameter for reminders.\n"
        f"Current time: {now_aest.strftime('%Y-%m-%d %H:%M %Z')} "
        f"(UTC: {now_utc.strftime('%Y-%m-%dT%H:%M:%S+00:00')})"
    )


async def run_chat():
    """Async chat loop using Marvin threads."""
    agent = get_agent()
    thread = marvin.Thread(id="cli")

    print_welcome()

    while True:
        try:
            user_input = Prompt.ask("[green]You[/green]")

            if user_input.lower() in ("quit", "exit", "q"):
                console.print("[dim]Goodbye![/dim]")
                return

            if not user_input.strip():
                continue

            instructions = await _build_cli_instructions()
            response = await marvin.say_async(
                user_input,
                agent=agent,
                thread=thread,
                instructions=instructions,
                handlers=[ConversationLogHandler("cli")],
            )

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
