"""`fs logs` — the merged activity log (ADR 0001 §6).

One table, `fs`-exact rows beside `external` rows reconstructed from tenant
metadata. `SOURCE` says which is which, and an inferred row always renders
`⚠ inferred`: it is an approximation and the operator has to be able to see
that at a glance.

Exit codes follow ADR §4, read against what the caller asked for:

- `0` — the table printed. A cell nobody asked about being unknown is still
  `0`, and so is a *partial* sweep: some workspaces answered, and stderr says
  how many did not.
- `1` — a finding: a state filter (`--failed`) matched rows.
- `2` — a check the caller explicitly named could not be answered **at all**
  (no workspace answered a `--sweep`, or `--action views` with a closed usage
  source), or the arguments were invalid. The reason goes to stderr; stdout
  keeps its normal shape, and under `--json` it still carries an envelope
  naming what went unanswered.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any

import typer

from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    app_context,
)
from fabricsensei.cli.render import (
    UNANSWERED_COMMAND,
    console,
    emit_json,
    print_activity,
    safe_text,
    strip_control,
    unanswered,
)
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    NONE_DASH,
    OK_GREEN,
)
from fabricsensei.core import activity as journal
from fabricsensei.core import sweep as sweep_port
from fabricsensei.core.profiles import Profile, ProfileError

DEFAULT_LIMIT = 50

#: `fs logs` with no client to read and no `--all`.
NO_SCOPE = "name a client or pass --all — no client is set for this folder."


def workspace_names(profile: Profile) -> dict[str, str]:
    """`workspace_id` → the name `workspace_map` gives it.

    Here, not in the Logs screen that reads it too: a sweep prints, and a
    command that prints loads no Textual.
    """
    # Imported here: `core.board` imports from `cli`, which imports this.
    from fabricsensei.core.board import fold

    names: dict[str, str] = {}
    for name in sorted(profile.workspace_map, key=fold, reverse=True):
        names[profile.workspace_map[name]] = strip_control(name)
    return names


def _fail(message: str, *, reason: str = UNANSWERED_COMMAND) -> typer.Exit:
    """Exit 2 with one line on stderr. `reason` is `unanswered` under `--json`:
    the root group writes the envelope (`render.end_run`)."""
    # Escaped: a message can quote a scope, and `[/<model>]` is markup to rich.
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(message)}")
    unanswered(reason, message)
    return typer.Exit(EXIT_ERROR)


def screen_guard(ctx: typer.Context) -> None:
    """The bare Logs screen takes the rule of plain `fs logs`: no client
    resolved, no screen. It opens on the resolved client."""
    if app_context(ctx).profile is None:
        raise _fail(NO_SCOPE, reason="profile")


def _unanswered(message: str, *, json_mode: bool, reason: str) -> typer.Exit:
    """Exit 2 on a question that could not be answered.

    Under `--json` stdout still carries an envelope: a machine caller that
    parses stdout must not be handed an empty stream and a number. The envelope
    names what went unanswered rather than pretending to zero rows of truth.
    """
    if json_mode:
        emit_json(
            {
                "error": message,
                "unanswered": [reason],
                "count": 0,
                "events": [],
                "usage_available": False,
            }
        )
        return typer.Exit(EXIT_ERROR)
    return _fail(message)


def _note(message: str) -> None:
    """A degradation note. Always stderr, so stdout stays a clean contract."""
    console(stderr=True).print(f"{GLYPH_WARN} {message}")


def _run_sweep(
    profile: Profile, *, action: str | None, json_mode: bool
) -> sweep_port.SweepResult:
    """Refresh external rows for one profile from its metadata source.

    Usage views are asked for when the caller names them, or when no action is
    named and the backend has a usage source. The REST backend has none, so a
    plain `--sweep` does not report a source nobody asked about.
    """
    sweeper = sweep_port.resolve_sweeper()
    reads_usage = getattr(sweeper, "reads_usage", True)
    include_usage = reads_usage and action in (None, journal.ACTION_VIEWS)
    if sweeper is not None and action == journal.ACTION_VIEWS and not reads_usage:
        # Refused before the first call: a sweep that spends the budget and
        # then says it cannot answer is the worst of both.
        raise _unanswered(
            "usage views unavailable — they need the Activity Events admin "
            "API, and this sweep has no access to it. No call was made.",
            json_mode=json_mode,
            reason="views",
        )
    if sweeper is None:
        raise _unanswered(
            "external sweep unavailable — no estate read backend is configured "
            "in this version; stored external rows are still shown without "
            "`--sweep`.",
            json_mode=json_mode,
            reason="sweep",
        )
    if not profile.workspace_map:
        raise _unanswered(
            f"profile {profile.name!r} has no linked workspaces to sweep — "
            "add one with `fs clients add --workspace name=id`.",
            json_mode=json_mode,
            reason="sweep",
        )
    # The id → name table the Logs screen reads too.
    names = workspace_names(profile)
    workspace_ids = sweep_port.linked_ids(profile)

    def label(workspace_id: str) -> str:
        # `<profile>/<workspace name>`, as Blip writes it. Never the raw id.
        return f"{profile.name}/{names.get(workspace_id, NONE_DASH)}"

    # A client that needs more calls than one hour's budget is read over
    # several runs: this one starts where the last one stopped (#184).
    order = sweep_port.resume_order(profile.name, workspace_ids)
    result = sweep_port.sweep_profile(
        profile=profile.name,
        tenant_id=profile.tenant_id,
        workspace_ids=order,
        sweeper=sweeper,
        include_usage=include_usage,
        account=profile,
        label=label,
    )
    sweep_port.keep_resume(profile.name, workspace_ids, order, result)
    resumed = sweep_port.resume_note(workspace_ids, order, label)
    if resumed:
        result = replace(result, notes=(*result.notes, resumed))
    # One guard per row: a name the secret guard refuses costs that row, never
    # the rows of the whole profile.
    wrote = journal.ingest_guarded(result.events)
    return replace(result, written=len(wrote.added), refused=len(wrote.refused))


def activity(  # noqa: PLR0913 - one parameter per flag
    ctx: typer.Context,
    scope: Annotated[
        str | None,
        # Rich parses square brackets as markup, so the grammar is spelled out
        # by example here rather than as `<client>[/<model>]`.
        typer.Argument(
            help="Client, or client/model — e.g. acme or acme/sales. "
            "Defaults to the resolved profile.",
        ),
    ] = None,
    action: Annotated[
        str | None,
        typer.Option(
            "--action",
            help="publish | refresh | schedule | permission | views",
        ),
    ] = None,
    source: Annotated[
        str | None, typer.Option("--source", help="fs | external")
    ] = None,
    since: Annotated[
        float | None, typer.Option("--since", help="Only events newer than N days.")
    ] = None,
    failed: Annotated[
        bool, typer.Option("--failed", help="Only events that record a failure.")
    ] = False,
    limit: Annotated[
        int, typer.Option("--limit", help="Maximum rows to render.")
    ] = DEFAULT_LIMIT,
    sweep: Annotated[
        bool,
        typer.Option(
            "--sweep",
            help="Refresh inferred rows from tenant metadata before rendering.",
        ),
    ] = False,
    export: Annotated[
        Path | None,
        typer.Option("--export", help="Write the matched rows to a portable file."),
    ] = None,
    all_profiles: Annotated[
        bool, typer.Option("--all", help="Every profile, not just the resolved one.")
    ] = False,
    wide: Annotated[
        bool, typer.Option("--wide", help="Add the TENANT and WORKSPACE columns.")
    ] = False,
) -> None:
    """Show what changed in an estate, and who changed it."""
    context = app_context(ctx)

    try:
        client, model = journal.parse_scope(scope)
    except journal.ActivityError as exc:
        raise _fail(str(exc), reason="scope") from None

    profile: Profile | None = context.profile
    if client:
        try:
            profile = context.store.get(client)
        except ProfileError as exc:
            raise _fail(str(exc), reason="profile") from None

    # A scope narrows; `--all` widens. Asking for both is contradictory, and
    # silently picking one would answer a question nobody asked.
    if all_profiles and client:
        raise _fail("`--all` and a client scope are contradictory — pass one.")
    # A sweep reads one client. With `--all` it would sweep the resolved client
    # and print every client's rows, as if all of them were fresh.
    if all_profiles and sweep:
        raise _fail(
            "`--all` and `--sweep` do not go together — a sweep reads one "
            "client. Name a client for the sweep, then run `fs logs --all`."
        )
    # No client and no `--all`: every client's rows would be a fleet answer to
    # a one-client question. The fleet is asked for by name.
    if not all_profiles and profile is None:
        raise _fail(NO_SCOPE, reason="profile")
    profile_filter = None if all_profiles else profile.name if profile else None
    tenant_filter = None if all_profiles or profile is None else profile.tenant_id

    # Every filter is checked before the sweep: a typo sends no request.
    try:
        journal.check_filters(action=action, source=source, limit=limit)
        cutoff = journal.since_days(since) if since is not None else None
    except journal.ActivityError as exc:
        raise _fail(str(exc)) from None
    # The same for `--export`: a folder, a path under a file, or a file that
    # is there (a symlink too) is refused here and not after the calls are
    # spent. The export makes a new file and never replaces one.
    if export is not None:
        target = export.expanduser()
        held = next((p for p in (target, *target.parents) if p.exists()), target)
        if target.is_dir() or (held != target and not held.is_dir()):
            raise _fail(f"export failed: no file can be written at {target}")
        if target.is_symlink() or target.exists():
            raise _fail(
                f"export failed: {target} is there — fs never replaces a file. "
                "Name a new path."
            )

    swept: sweep_port.SweepResult | None = None
    if sweep:
        if profile is None:
            raise _fail(
                "`--sweep` needs a profile — run `fs connect`, or name a client.",
                reason="profile",
            )
        swept = _run_sweep(
            profile,
            action=action,
            json_mode=context.json_mode,
        )

    try:
        events = journal.query(
            profile=profile_filter,
            tenant_id=tenant_filter,
            model=model,
            action=action,
            source=source,
            since=cutoff,
            failed_only=failed,
            limit=limit,
        )
    except journal.ActivityError as exc:
        raise _fail(str(exc)) from None

    exported: Path | None = None
    if export is not None:
        try:
            exported = journal.export(events, export)
        except (journal.ActivityError, OSError) as exc:
            raise _fail(f"export failed: {exc}") from None

    # Degradation (ADR §6): an unreadable usage source is a note and a `0`,
    # unless the caller explicitly asked for the views column — then the thing
    # they named could not be answered, which is a `2`. A *partial* answer is
    # still an answer, so it stays a `0` and says how much is missing.
    usage_status = swept.usage_status if swept else sweep_port.USAGE_NOT_REQUESTED
    partial_views = usage_status == sweep_port.USAGE_PARTIAL
    degraded_views = usage_status == sweep_port.USAGE_UNAVAILABLE
    # A sweep where no workspace answered produced nothing at all: the caller
    # asked for a refresh and got none, which is never a clean run.
    no_metadata = swept is not None and not swept.metadata_answered
    unanswerable = no_metadata or (degraded_views and action == journal.ACTION_VIEWS)

    if context.json_mode:
        payload: dict[str, Any] = {
            "scope": {
                "profile": profile_filter,
                "model": model,
                "all_profiles": all_profiles,
            },
            "filters": {
                "action": action,
                "source": source,
                "since_days": since,
                "failed": failed,
                "limit": limit,
            },
            "count": len(events),
            "events": [event.to_dict() for event in events],
            "usage_available": not (degraded_views or partial_views),
            "usage_status": usage_status,
        }
        if swept is not None:
            payload["sweep"] = {
                "asked": swept.asked,
                "read_nothing": no_metadata,
                "workspaces": list(swept.workspaces),
                "failed_workspaces": list(swept.failed_workspaces),
                "usage_failures": list(swept.usage_failures),
                "added": len(swept.events),
                "written": swept.written,
                "refused": swept.refused,
                "budget_spent": swept.budget_spent,
                "throttled": swept.throttled,
                "notes": list(swept.notes),
            }
            if unanswerable:
                payload["unanswered"] = (
                    ["sweep"] if no_metadata else ["views"]
                )
        if exported is not None:
            payload["export"] = str(exported)
        emit_json(payload)
    else:
        title = "activity"
        if profile_filter:
            title = f"{profile_filter} — activity"
        if model:
            title = f"{title} · {model}"
        print_activity(events, title=title, wide=wide)
        # A sweep that read nothing has no success line: its result line is
        # the `✗` line on stderr, below.
        if swept is not None and not no_metadata:
            read = len(swept.workspaces)
            of = f" of {swept.asked}" if read < swept.asked else ""
            console().print(
                f"{GLYPH_PASS} swept {read}{of} workspace(s); "
                f"{len(swept.events)} inferred row(s) read, "
                f"{swept.written} new"
                f"{f', {swept.refused} refused' if swept.refused else ''}.",
                style=OK_GREEN,
            )
        if exported is not None:
            console().print(f"{GLYPH_PASS} exported {len(events)} row(s) → {exported}")

    notes = list(swept.notes) if swept else []
    if no_metadata and swept is not None:
        # The result line of a sweep that read nothing. A stopped sweep already
        # says why in its own note, so that note is the line: one, not two.
        if swept.stopped and notes:
            headline = notes.pop()
        elif swept.cause == sweep_port.CAUSE_SIGN_IN and profile is not None:
            # Signed out is not a tenant that would not answer: name the step.
            headline = (
                "sweep read nothing — sign-in needed. "
                f"Run `fs auth login {profile.name}`."
            )
        else:
            headline = (
                f"sweep read nothing — none of the {len(swept.failed_workspaces)} "
                "workspace(s) gave a readable history"
                f"{f' ({swept.cause})' if swept.cause else ''}."
            )
        console(stderr=True).print(f"{GLYPH_FAIL} {headline}")
    for note in notes:
        _note(note)
    if degraded_views:
        _note(
            "usage views unavailable — the Activity Events admin API did not "
            "answer for this principal."
        )
    elif partial_views and swept is not None:
        _note(
            f"usage views partial — {len(swept.usage_failures)} of "
            f"{len(swept.workspaces)} workspace(s) did not answer the Activity "
            "Events admin API; the rest are complete."
        )
    if swept is not None and swept.refused:
        _note(
            f"{swept.refused} row(s) not stored — a name or a value looks like "
            "credential material."
        )
    if unanswerable:
        raise typer.Exit(EXIT_ERROR)
    if failed and events:
        raise typer.Exit(EXIT_FINDINGS)
    raise typer.Exit(EXIT_CLEAN)
