"""Per-invocation context shared by every command."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

import typer

from fabricsensei.core.profiles import Profile, ProfileStore

# ADR §4 exit codes.
EXIT_CLEAN = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2

#: Profile origins that are an explicit narrowing to one client. `active` is
#: not one: the profile last chosen with `fs clients use` scopes the commands
#: that need a single client, but it must not silently shrink a surface whose
#: whole point is that it spans the fleet — the board (`cli/status.py`) and the
#: Radar (`cli/radar.py`). Kept here, beside `AppContext.origin`, because
#: two surfaces reading the same field must agree on what it means.
NARROWING_ORIGINS = frozenset({"flag", "env", "repo"})


@dataclass
class AppContext:
    store: ProfileStore
    profile: Profile | None
    origin: str
    json_mode: bool
    #: Bypass the snapshot cache and read from the tenant (ADR §10 reads). A
    #: root flag, so it lives on the context rather than on one command.
    fresh: bool = False


class NoAnswer(typer.Abort):
    """A prompt asked, and stdin is no terminal and gave no answer."""


def ask(text: str, **options: Any) -> Any:
    """`typer.prompt`, for every question a command asks in the shell.

    With no terminal and no piped answer the prompt ends in `NoAnswer`, which
    the root group turns into one line and exit 2 (`ScopeGroup.invoke`). Only
    a prompt raises it: an `EOFError` from any other code stays a crash. A
    person who presses Ctrl-C at a terminal still gets click's own abort.
    """
    try:
        return typer.prompt(text, **options)
    except (typer.Abort, EOFError):
        if sys.stdin.isatty():
            raise
        raise NoAnswer() from None


def app_context(ctx: typer.Context) -> AppContext:
    """The `AppContext` attached by the root callback."""
    obj = ctx.ensure_object(dict)
    return obj["app"]


def require_profile(ctx: typer.Context) -> Profile:
    """The active profile, or a clean exit 2 telling the operator what to do."""
    context = app_context(ctx)
    if context.profile is None:
        from fabricsensei.cli.render import console, unanswered

        message = "no active profile — run `fs connect`, or pass `--profile <name>`."
        console(stderr=True).print(message)
        unanswered("profile", message)
        raise typer.Exit(EXIT_ERROR)
    return context.profile
