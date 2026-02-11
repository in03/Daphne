"""Terminal chat interface for Daphne."""

import sys

import marvin
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from .agent import get_agent
from .config import settings
from .sms import ConversationWindow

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


def main():
    """Entry point for CLI."""
    if not settings.google_api_key:
        console.print("[red]Error:[/red] GOOGLE_API_KEY not set. Please add it to your .env file.")
        sys.exit(1)

    agent = get_agent()
    window = ConversationWindow()
    user_id = "cli"

    print_welcome()

    while True:
        try:
            user_input = Prompt.ask("[green]You[/green]")

            if user_input.lower() in ("quit", "exit", "q"):
                console.print("[dim]Goodbye![/dim]")
                raise SystemExit(0)

            if not user_input.strip():
                continue

            window.add(user_id, "user", user_input)
            context = window.get_context(user_id)

            prompt = (
                "Continue the conversation and respond to the user's latest message.\n\n"
                f"Conversation:\n{context}\n\n"
                "Respond as Daphne."
            )

            result = marvin.run(prompt, agents=[agent])

            if result:
                window.add(user_id, "assistant", result)
                console.print(f"\n[blue]Daphne:[/blue] {result}\n")

        except KeyboardInterrupt:
            console.print("\n[dim]Goodbye![/dim]")
            raise SystemExit(0)
        except SystemExit:
            raise
        except Exception as e:
            console.print(f"[red]Error:[/red] {e}")


if __name__ == "__main__":
    main()
