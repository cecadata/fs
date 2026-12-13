"""`fs repo init` (#275): the agent files of a Power BI repo, local only.

One run reads the repo folder and writes the kit of `core/repokit.py`: the
repo `AGENTS.md` and the line that imports it, the git files, `parameter.yml`
and the agent settings. No tenant call, no client read, no network. It is not
a write of the gate: it changes files in the repo, never a tenant.

`--plan` prints what each file would get and writes nothing. Without it, the
run writes the same plan. A file that is there is changed only by an fs block
or by a merge of the settings, and a block that differs is replaced only with
`--overwrite`. The person picks the pieces once: `--monitor-only`,
`--no-deploy`, `--no-git`, `--no-settings`.

**Printed once.** The tag line, one line per file with its mark, and the one
next command. State is the glyphs and the ANSI names, so the terminal's own
palette picks the shade; the tag carries the brand teal, as every banner does.
"""

from __future__ import annotations

import shlex
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from rich.text import Text

from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR, EXIT_FINDINGS, app_context
from fabricsensei.cli.render import console, emit_json, safe_text, unanswered
from fabricsensei.cli.tokens import (
    DIM,
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_WARN,
    OK_GREEN,
    TEAL,
    WARN_AMBER,
    command_tag,
)
from fabricsensei.core import repokit
from fabricsensei.core.profiles import ENV_NAME_RE

repo_app = typer.Typer(
    name="repo",
    help="The agent files of a Power BI repo: local files only.",
    no_args_is_help=False,
)

#: Why the command stopped, as `unanswered` names it.
UNANSWERED_PATH = "path"
UNANSWERED_CLIENT = "client"
UNANSWERED_REPO = "repo"
UNANSWERED_WRITE = "write"

NO_FOLDER = "no folder at {path} — pass --path <the repo folder>."
BAD_CLIENT = (
    "invalid client name {name!r}: lowercase letters, digits, - or _, "
    "32 characters at most."
)
NO_CLIENT = "no client named {name!r} on this machine — run `fs connect` first."
OTHER_CLIENT = (
    "this folder is linked to client {owner}, not {name} — run fs repo init in "
    "the repo of {name}."
)
PLANNED = "plan · nothing written"
WRITTEN = "{count} file(s) written"
NOTHING = "nothing to write · every file is current"
LEFT = "{count} file(s) left for you to read"

#: The column of the path, so the reasons line up.
_PATH_WIDTH = max(
    len(path)
    for path in (
        repokit.AGENTS_FILE, repokit.IMPORT_FILE, repokit.GITIGNORE,
        repokit.GITATTRIBUTES, repokit.PARAMETER_FILE, repokit.SETTINGS_FILE,
    )
)  # fmt: skip
_ACTION_WIDTH = max(len(action) for action in (*repokit.WRITES, repokit.SKIP))


def _fail(message: str, reason: str) -> typer.Exit:
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(message)}")
    unanswered(reason, message)
    return typer.Exit(EXIT_ERROR)


def _flags(options: repokit.Options, path: Path | None) -> list[str]:
    """The flags of this run, as a person types them again."""
    words: list[str] = []
    if path is not None:
        words += ["--path", str(path)]
    if options.client:
        words += ["--client", options.client]
    for flag, on in (
        ("--monitor-only", options.monitor_only),
        ("--no-deploy", not options.deploy and not options.monitor_only),
        ("--no-git", not options.git and not options.monitor_only),
        ("--no-settings", not options.settings and not options.monitor_only),
        ("--overwrite", options.overwrite),
    ):
        if on:
            words.append(flag)
    return words


def next_command(plan: repokit.KitPlan, *, planned: bool, path: Path | None) -> str:
    """The one command a person runs next."""
    if planned:
        return shlex.join(["fs", "repo", "init", *_flags(plan.options, path)])
    client = plan.options.client
    # The folder is not linked to its client yet: the link comes first, so
    # every read of the kit finds the client from this folder.
    if client and plan.options.link:
        return shlex.join(
            ["fs", "clients", "edit", client, "--repo", str(plan.root)]
        )
    if plan.pieces["deploy"] and any(p.entry for p in plan.parameters):
        line = ["fs", "deploy", "--check-params"]
        if path is not None:
            line += ["--path", str(path)]
        return shlex.join(line)
    return shlex.join(["fs", "blip", client] if client else ["fs", "blip"])


def payload(
    plan: repokit.KitPlan, *, planned: bool, path: Path | None
) -> dict[str, object]:
    written = sum(1 for row in plan.files if row.action in repokit.WRITES)
    return {
        "repo": str(plan.root),
        "plan": planned,
        "git_repo": plan.git_repo,
        "pieces": plan.pieces,
        "files": [row.to_dict() for row in plan.files],
        "parameters": [parameter.to_dict() for parameter in plan.parameters],
        "written": 0 if planned else written,
        "next_command": next_command(plan, planned=planned, path=path),
    }


def _mark(row: repokit.FileRow) -> tuple[str, str]:
    if row.attention:
        return GLYPH_WARN, WARN_AMBER
    if row.action in repokit.WRITES:
        return GLYPH_PASS, OK_GREEN
    return GLYPH_OFF, DIM


def print_plan(plan: repokit.KitPlan, *, planned: bool, path: Path | None) -> None:
    out = console()
    pieces = plan.pieces
    mode = "monitor + deploy" if pieces["deploy"] else "monitor only"
    git = "git" if pieces["git"] else "no git"
    head = Text()
    head.append(command_tag("repo init"), style=f"bold {TEAL}")
    head.append(f"  ·  {plan.root.name or plan.root}  ·  {mode}  ·  {git}")
    out.print(head)
    for row in plan.files:
        glyph, style = _mark(row)
        line = Text("  ")
        line.append(glyph, style=style)
        line.append(f" {row.action:<{_ACTION_WIDTH}}  ")
        line.append(f"{row.path:<{_PATH_WIDTH}}", style="bold")
        line.append(f"  {safe_text(row.why)}", style=DIM if not row.attention else "")
        out.print(line)
    written = sum(1 for row in plan.files if row.action in repokit.WRITES)
    left = sum(1 for row in plan.files if row.attention)
    if planned:
        summary = PLANNED
    elif written:
        summary = WRITTEN.format(count=written)
    else:
        summary = NOTHING
    if left:
        # A file left for the person is never "every file is current".
        summary = LEFT.format(count=left) if not (written or planned) else (
            f"{summary} · {LEFT.format(count=left)}"
        )
    out.print(Text(summary, style=DIM))
    tail = Text()
    tail.append("next  ", style=DIM)
    tail.append(next_command(plan, planned=planned, path=path), style="bold")
    out.print(tail)


@repo_app.command("init")
def init(
    ctx: typer.Context,
    plan: Annotated[
        bool,
        typer.Option("--plan", help="List each file it would write, and why. "
                     "Writes nothing."),
    ] = False,
    path: Annotated[
        Path | None,
        typer.Option("--path", help="The repo folder. Default: this folder.",
                     show_default=False),
    ] = None,
    client: Annotated[
        str | None,
        typer.Option("--client", help="The fs client of this repo, named in the "
                     "repo AGENTS.md.", show_default=False),
    ] = None,
    monitor_only: Annotated[
        bool,
        typer.Option("--monitor-only", help="Write only the agent context: "
                     "AGENTS.md and the line that imports it."),
    ] = False,
    no_deploy: Annotated[
        bool,
        typer.Option("--no-deploy", help="No parameter.yml and no deploy loop."),
    ] = False,
    no_git: Annotated[
        bool,
        typer.Option("--no-git", help="No .gitignore and no .gitattributes."),
    ] = False,
    no_settings: Annotated[
        bool,
        typer.Option("--no-settings", help="No agent settings file."),
    ] = False,
    overwrite: Annotated[
        bool,
        typer.Option("--overwrite", help="Replace an fs block or a parameter.yml "
                     "that differs from what this version writes."),
    ] = False,
) -> None:
    """Write the agent files of a Power BI repo. Local files only.

    The repo AGENTS.md (the rules of the repo and the daily loop) and the
    line that imports it; a .gitignore block for the files Power BI Desktop
    keeps on one machine and a .gitattributes block that follows the line
    endings the repo already uses; parameter.yml from the model parameters
    of expressions.tmdl; the fs rules of the agent settings. Never
    overwrites a file without --overwrite. Each piece can be skipped.
    """
    context = app_context(ctx)
    if client is not None and not ENV_NAME_RE.match(client):
        raise _fail(BAD_CLIENT.format(name=client), UNANSWERED_CLIENT)
    options = repokit.Options(
        deploy=not no_deploy,
        git=not no_git,
        settings=not no_settings,
        monitor_only=monitor_only,
        overwrite=overwrite,
        client=client,
    )
    root = (path or Path.cwd()).expanduser()
    if not root.is_dir():
        raise _fail(NO_FOLDER.format(path=root), UNANSWERED_PATH)
    if client is not None:
        # The kit names one client in its text and in its allow rules: it
        # must be a client of this machine, and this folder must not be
        # another client's.
        if client not in context.store.profiles:
            raise _fail(NO_CLIENT.format(name=client), UNANSWERED_CLIENT)
        owner = context.store.profile_for_path(root)
        if owner is not None and owner.name != client:
            message = OTHER_CLIENT.format(owner=owner.name, name=client)
            raise _fail(message, UNANSWERED_CLIENT)
        if owner is None:
            options = replace(options, link=True)
    try:
        made = repokit.plan_kit(root, options)
    except repokit.KitError as exc:
        raise _fail(str(exc), UNANSWERED_REPO) from None
    if not plan:
        try:
            repokit.write_kit(made)
        except repokit.KitError as exc:
            raise _fail(str(exc), UNANSWERED_WRITE) from None
    if context.json_mode:
        emit_json(payload(made, planned=plan, path=path))
    else:
        print_plan(made, planned=plan, path=path)
    # A file left for the person to read is a finding: exit 1 (#275).
    found = any(row.attention for row in made.files)
    raise typer.Exit(EXIT_FINDINGS if found else EXIT_CLEAN)
