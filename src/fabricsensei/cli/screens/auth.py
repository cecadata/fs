"""Auth — one row per client with its sign-in state (ADR 0003 §7.2).

A direct door for one job. The left list is the sign-in groups, the table is
one row per client, and the pane and its actions are the Clients pane. `⏎` on
a row goes to the pane with the cursor on Sign in or Sign out, and `⏎` there
runs it.

Everything else is `screens/clients.py`: the reads, the commands, and the rule
that no secret appears on the screen.
"""

from __future__ import annotations

from collections.abc import Callable

from rich.cells import cell_len
from rich.text import Text

from fabricsensei.cli.screens.clients import (
    BLANK_SLOT,
    CLIENT_COLUMNS,
    IN,
    NEEDS,
    NONE,
    ClientList,
    ClientsScreen,
    Row,
    Setup,
    slot,
)
from fabricsensei.cli.tokens import TEAL

#: The left list: sign-in groups instead of clients. A session that is not
#: read yet is in the first group only.
GROUPS: tuple[tuple[str, Callable[[Setup], bool]], ...] = (
    ("All clients", lambda s: True),
    ("Signed in", lambda s: s.session == IN),
    ("Sign-in needed", lambda s: s.session in NEEDS),
    ("No profile", lambda s: s.session == NONE),
)


class AuthScreen(ClientsScreen):
    """Left: frame + sign-in groups. Middle: the clients. Right: the profile."""

    TAG, TITLE, NAME = "fs · auth", "A U T H", "Auth"
    COLUMNS = CLIENT_COLUMNS
    EMPTY = "no client in this group"
    NO_WORKSPACE = "Watch works on one workspace · fs clients lists them"

    def scopes(self) -> list[tuple[str, bool]]:
        return [(label, False) for label, _ in GROUPS]

    def in_scope(self, n: int | None = None) -> list[Setup]:
        n = self.query_one(ClientList).s if n is None else n
        return [s for s in self.setups if GROUPS[n][1](s)]

    def rows(self) -> list[Row]:
        return [Row(s) for s in self.in_scope()]

    def mark(self, n: int) -> Text:
        k = len(self.in_scope(n))
        return Text(str(k) if k else "", style="dim")

    def fallback(self) -> Row | None:
        return None  # an empty group has nobody to act on

    def head(self, n: int) -> Text:
        group = self.in_scope(n)
        if not group:
            slots = [
                Text(BLANK_SLOT),
                Text("nobody here".center(cell_len(BLANK_SLOT)), style="dim"),
                Text(BLANK_SLOT),
                Text(BLANK_SLOT),
            ]
        else:
            slots = [
                slot(len(group), "clients"),
                slot(sum(1 for s in group if s.session == IN), "signed in"),
                slot(sum(len(s.spaces) for s in group), "workspaces"),
                slot(sum(s.watched for s in group), "watched"),
            ]
        if n == 0:
            return self._box(self.TITLE, "every client", slots, group)
        sub = f"{len(group)} of {len(self.setups)} clients"
        crumb = [(GROUPS[n][0], f"bold {TEAL}"), (sub, "dim")]
        return self._box(GROUPS[n][0], sub, slots, group, crumb)

    def _paint_bar(self) -> None:
        self.bar(
            Text("one row per client", style="dim"),
            Text("⏎ to sign in or out", style="dim"),
        )
