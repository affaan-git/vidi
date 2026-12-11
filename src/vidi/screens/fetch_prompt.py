"""Modal asking whether to fetch files missing from a partial clone."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from ..theme import resolve_theme_palette


class FetchPromptScreen(ModalScreen[bool]):
    """Ask whether git may fetch missing files from the repository's remote.

    Dismisses with True to fetch them until vidi closes.
    """

    CSS = """
    FetchPromptScreen {
        align: center middle;
    }

    #fetch-prompt-box {
        width: 64;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $primary;
        background: $panel;
    }

    #fetch-prompt-title {
        text-style: bold;
        margin-bottom: 1;
    }

    #fetch-prompt-address {
        margin-top: 1;
    }

    #fetch-prompt-buttons {
        height: auto;
        margin-top: 1;
        align-horizontal: right;
    }

    #fetch-prompt-buttons Button {
        margin-left: 2;
    }
    """

    BINDINGS = [
        Binding("escape", "decline", "Don't fetch"),
    ]

    def __init__(self, remote: str, address: str) -> None:
        super().__init__()
        self._remote = remote
        self._address = address

    def compose(self) -> ComposeResult:
        with Vertical(id="fetch-prompt-box"):
            yield Static("Files missing from this partial clone", id="fetch-prompt-title")
            yield Static(
                "This repository is a partial clone, and some of its files are only on its "
                "remote. Fetching them contacts this address from the repository's settings:"
            )
            # Text keeps the repository's own values from being read as markup.
            yield Static(Text(f"{self._remote}  {self._address}"), id="fetch-prompt-address")
            with Horizontal(id="fetch-prompt-buttons"):
                yield Button("Don't fetch", id="fetch-decline")
                yield Button("Fetch now", variant="primary", id="fetch-accept")

    def on_mount(self) -> None:
        self.styles.background = resolve_theme_palette(self.app.current_theme).overlay
        self.query_one("#fetch-decline", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "fetch-accept")

    def action_decline(self) -> None:
        self.dismiss(False)
