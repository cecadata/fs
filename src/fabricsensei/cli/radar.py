"""`fs radar` — every client, workspace and model on one screen (ADR 0003 §4).

A screen, so it needs a terminal. Without one it exits `2` and names the print
command that answers the same question: an agent never lands in a screen
(ADR 0004 §7). `fs show --json` is the machine form, in v0.7.
"""

from __future__ import annotations

import sys
from typing import Annotated

import typer

from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR, AppContext, app_context
from fabricsensei.cli.render import console, emit_json, safe_text

# The board's own narrowing (ADR 0001 §4): two surfaces that disagree about
# what `--profile` means is a bug nobody can reproduce.
from fabricsensei.cli.status import _targets
from fabricsensei.cli.tokens import GLYPH_FAIL
from fabricsensei.core import board, demo
from fabricsensei.core.profiles import ProfileError, ProfileStore


def _refuse(message: str, *, context: AppContext) -> typer.Exit:
    """Exit 2 before the screen starts, with stdout still a contract."""
    if context.json_mode:
        emit_json({"error": message, "unanswered": ["radar"]})
        return typer.Exit(EXIT_ERROR)
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(message)}")
    return typer.Exit(EXIT_ERROR)


def radar(
    ctx: typer.Context,
    scope: Annotated[
        str | None,
        typer.Argument(
            help="Client, client/workspace, or client/workspace/model — e.g. "
            "acme, acme/prod, acme/prod/Sales. Defaults to every client.",
        ),
    ] = None,
    interval: Annotated[
        int | None,
        typer.Option(
            "--interval",
            min=1,
            help="Minutes between checks. Defaults to `radar_interval` in "
            "profiles.yml, else 30.",
        ),
    ] = None,
) -> None:
    """Radar: every item, what failed first, and why. Read-only."""
    context = app_context(ctx)
    if context.json_mode or not sys.stdout.isatty():
        raise _refuse(
            "`fs radar` is a screen and needs a terminal — `fs blip --json` "
            "prints the same models.",
            context=context,
        )
    if demo.wanted():
        # The fictional fleet: the real screen, no profile and no read.
        from fabricsensei.cli.screens.radar import RadarApp

        RadarApp([], fictional=True).run()
        raise typer.Exit(EXIT_CLEAN)
    try:
        target = board.parse_watch_scope(scope)
        profiles = _targets(context, target.client)
        store = ProfileStore.load()
        every = interval or store.radar_interval
    except (board.BoardError, ProfileError) as exc:
        raise _refuse(str(exc), context=context) from None
    if not profiles:
        raise _refuse("no client yet — run `fs connect`.", context=context)

    from fabricsensei.cli.screens.radar import RadarApp

    # The repo map: the local repo the workspace card deploys from (#149).
    RadarApp(
        profiles,
        target,
        fresh=context.fresh,
        interval=every,
        repos=store.repo_map,
    ).run()
    raise typer.Exit(EXIT_CLEAN)
