"""Terminal presentation for the agent-ab CLI.

In an interactive terminal, output is drawn as panels on a near-black background with
high-contrast text, so it reads the same in light and dark terminal themes. When stdout is
piped or redirected, the same content is written as plain `label: value` lines so it can be
grepped or saved. Colors respect NO_COLOR via Rich.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from rich import box
from rich.console import Console, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

# Palette, contrast measured against BG: text colors are 7.7:1 or higher (WCAG AAA);
# borders are 4:1 or higher (WCAG 1.4.11 asks for 3:1 on UI graphics).
BG = "#0b0d10"
BG_ALT = "#15181d"
BORDER = "#6b7385"

THEME = Theme(
    {
        "base": f"#e8eaed on {BG}",
        "muted": f"#a3abb8 on {BG}",
        "label": f"#a3abb8 on {BG}",
        "value": f"bold #f5f7fa on {BG}",
        "accent": f"bold #8cc8ff on {BG}",
        "ok": f"bold #6fe0a0 on {BG}",
        "error": f"bold #ff8a8a on {BG}",
        "warn": f"bold #ffd27a on {BG}",
        "border": BORDER,
        "border.ok": "#4fae7a",
        "border.error": "#d46a6a",
        "table.header": f"bold #f5f7fa on {BG_ALT}",
        "rule.line": BORDER,
    }
)

console = Console(theme=THEME, highlight=False)
err_console = Console(theme=THEME, highlight=False, stderr=True)


def _plain(target: Console) -> bool:
    return not target.is_terminal


def _panel(body: RenderableType, title: str, border_style: str) -> Panel:
    return Panel(
        body,
        title=title,
        title_align="left",
        border_style=border_style,
        style="base",
        box=box.ROUNDED,
        padding=(1, 2),
        expand=True,
    )


def _details(rows: Iterable[tuple[str, str]]) -> Table:
    grid = Table.grid(padding=(0, 3))
    grid.style = "base"
    grid.add_column(style="label", no_wrap=True)
    grid.add_column(style="value", overflow="fold")
    for label, value in rows:
        grid.add_row(label, Text(value))
    return grid


def success(kind: str, name: str, rows: Sequence[tuple[str, str]]) -> None:
    """Print a validation result: the object that passed and its key facts."""

    if _plain(console):
        console.print(Text(f"OK {kind}={name}"))
        for label, value in rows:
            console.print(Text(f"{label}: {value}"), soft_wrap=True)
        return
    title = Text.assemble((" OK ", "ok"), (f" {kind} ", "accent"), (f"{name} ", "value"))
    console.print(_panel(_details(rows), title=title, border_style="border.ok"))


def failure(heading: str, message: str) -> None:
    """Print an error panel on stderr."""

    if _plain(err_console):
        err_console.print(Text(f"FAILED {heading}: {message}"), soft_wrap=True)
        return
    title = Text.assemble((" FAILED ", "error"), (f" {heading} ", "value"))
    err_console.print(_panel(Text(message, style="base"), title=title, border_style="border.error"))


def data_table(title: str, columns: Sequence[str], wide: str | None = None) -> Table:
    """Return a table with alternating dark row bands and a bright header.

    ``wide`` gets the spare width; every column wraps rather than being cut off. When stdout
    is not a terminal the table is drawn without borders or background.
    """

    if _plain(console):
        table = Table(title=title, title_justify="left", box=None, show_edge=False)
        for column in columns:
            table.add_column(column, overflow="fold")
        return table

    table = Table(
        title=Text(title, style="value"),
        title_justify="left",
        box=box.SIMPLE_HEAD,
        border_style="border",
        header_style="table.header",
        style="base",
        row_styles=[f"#e8eaed on {BG}", f"#e8eaed on {BG_ALT}"],
        pad_edge=True,
        expand=True,
    )
    for column in columns:
        if column == wide:
            table.add_column(column, overflow="fold", ratio=2, min_width=24)
        else:
            table.add_column(column, overflow="fold", ratio=1)
    return table


def message_block(role: str, content: str) -> None:
    """Print one rendered prompt message."""

    if _plain(console):
        console.print(Text(f"--- {role} ---"))
        console.print(Text(content.rstrip()), soft_wrap=True)
        return
    title = Text(f" {role} ", style="accent")
    console.print(_panel(Text(content, style="base"), title=title, border_style="border"))
