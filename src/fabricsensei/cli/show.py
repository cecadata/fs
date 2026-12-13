"""`fs show <client>/<workspace>[/<item>]` (#103): the Radar pane as print.

A read: no gate, no write. The fact rows of one item are the rows the Radar
pane draws, from the same builder (`core.radar.item_detail`). `--json` prints
them as one object with `schema_version` (`core/show.py`).

**The scope** is the one of `fs radar`: `client/workspace/item`, every part
matched without case. The workspace is one Radar watches. A name that is more
than one item of the workspace exits `2` and lists the candidates: `--type`
picks one. `client/workspace` prints the workspace: its rows, and each item.

**The reads are Radar's.** The workspace comes from the snapshot, with zero
tenant calls. Only a workspace this machine never read is read from the
tenant, as when Radar opens. A snapshot that lacks the report join reads the
join, one call (#87). `--fresh` reads the tenant, and spends budget. A
schedule this machine never saw is read as the pane reads it: one call, inside
the budget.

**The fictional fleet** (`FS_PROTOTYPE_FICTIONAL=1`) answers from
`core/demo.py`, with no profile and no read, as Radar does.

**Exit codes:** `0` no finding · `1` a finding (the newest run failed, or
owner drift; for a workspace, any item with one) · `2` the scope, the client,
the workspace or the item could not be found, or the workspace not read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any

import typer
from rich.text import Text

from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    AppContext,
    app_context,
)
from fabricsensei.cli.lookup import (
    BAD_TYPE,
    TYPE_CHOICES,
    UNANSWERED_AMBIGUOUS,
    UNANSWERED_ITEM,
    UNANSWERED_PROFILE,
    UNANSWERED_READ,
    UNANSWERED_SCOPE,
    UNANSWERED_WORKSPACE,
    TypeOption,
)
from fabricsensei.cli.render import console, emit_json, safe_text, unanswered
from fabricsensei.cli.tokens import DETAIL_LABEL_WIDTH, GLYPH_FAIL, GLYPH_WARN
from fabricsensei.core import board, checks, demo, radar, show
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.fabric.client import short_failure

#: Every line a person sees from `fs show`, besides the rows.
NO_WORKSPACE_PART = (
    "name a workspace or an item: `fs show <client>/<workspace>[/<item>]`."
)
TYPE_ON_WORKSPACE = "--type picks an item: add the item to the scope."
NO_WORKSPACE = "{client} watches no workspace named {workspace!r}."
NO_CLIENT = "the fictional fleet has no client named {client!r}."
NOT_READ = "{client}/{workspace} could not be read: {why}."
NOT_FOUND = "{client}/{workspace} has no model or run item named {name!r}."
AMBIGUOUS = "{name!r} is more than one item in {client}/{workspace}: {places}{tail}."
AMBIGUOUS_TYPE = " — pass --type <word>"
HEAD_ITEM = "{client}/{workspace}/{name} · {kind}"
HEAD_WORKSPACE = "{client}/{workspace} · workspace"
#: The one provenance line of an item and of a workspace (#87): where the rows
#: came from, in the word of `source`, and when the tenant answered.
PROVENANCE = "source {source} · checked {checked}"
FRESH_HINT = " · --fresh reads the tenant"
FICTIONAL = "source fictional · not your data"
STILL_OLD = "could not check now: {why} · the rows are the last read"
SCHEDULE_HELD = "{why} · next unknown"

ScopeArgument = Annotated[
    str,
    typer.Argument(
        help="client/workspace/item, or client/workspace — e.g. acme/prod/Sales.",
    ),
]


class Stop(Exception):
    """No answer: exit 2, with what `unanswered` names."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _stop(exc: Stop) -> typer.Exit:
    unanswered(exc.reason, exc.message)
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(exc.message)}")
    return typer.Exit(EXIT_ERROR)


def _clock(moment: datetime | None) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else "—"


class Loaded:
    """One workspace as `fs show` read it, and how to read a schedule."""

    def __init__(
        self,
        client: radar.Client,
        space: radar.Space,
        *,
        source: str,
        stage: str,
        profile: Profile | None = None,
        note: str = "",
        schedules: Mapping[str, Sequence[Any] | None] | None = None,
    ) -> None:
        self.client = client
        self.space = space
        self.source = source
        self.stage = stage
        self.profile = profile
        self.note = note
        self.schedules = schedules

    def schedule(self, model: radar.Model, *, fresh: bool) -> Sequence[Any] | None:
        """The schedule the pane would show: the snapshot, else one read."""
        if self.schedules is not None:
            return self.schedules.get(model.key)
        from fabricsensei.cli.screens import radar as screen
        from fabricsensei.cli.watch import load_schedule

        profile, row = self.profile, model.row
        if profile is None:
            return None
        rows = None
        if not fresh:
            rows = load_schedule(
                profile,
                row.workspace_id,
                row.item_id,
                cached_only=True,
                item_type=row.type,
            )
        now = datetime.now().astimezone()
        known_none = (row.workspace_id, row.item_id) in checks.unscheduled(
            profile.name, now
        )
        if rows is None and (fresh or not known_none):
            rows, pause, _ = screen.read_schedule(
                profile,
                row.workspace_id,
                row.item_id,
                now,
                row.type,
                screen.keep_for(self.client),
            )
            if pause.any and not self.note:
                # Radar's words for a poll break: the `next` row is unknown,
                # and the note says why.
                self.note = SCHEDULE_HELD.format(why=screen.pause_word(pause))
        return rows


def _find_space(client: radar.Client, workspace: str) -> radar.Space:
    for space in client.spaces:
        if board.fold(space.name) == board.fold(workspace):
            return space
    message = NO_WORKSPACE.format(client=client.name, workspace=workspace)
    raise Stop(UNANSWERED_WORKSPACE, message)


def _fictional(scope: board.WatchScope) -> Loaded:
    from fabricsensei.cli.screens.fictional import fictional_fleet

    estate, schedules = fictional_fleet(datetime.now().astimezone())
    for client in estate.clients:
        if board.fold(client.name) == board.fold(scope.client):
            space = _find_space(client, scope.workspace or "")
            return Loaded(
                client,
                space,
                source=show.SOURCE_FICTIONAL,
                stage="",
                schedules=schedules,
            )
    raise Stop(UNANSWERED_PROFILE, NO_CLIENT.format(client=scope.client))


def _load(context: AppContext, scope: board.WatchScope) -> Loaded:
    """The workspace of the scope, read as Radar reads it on open."""
    from fabricsensei.cli.screens import radar as screen

    try:
        profile = context.store.get(scope.client or "")
    except ProfileError as exc:
        raise Stop(UNANSWERED_PROFILE, str(exc)) from None
    client = screen.skeleton([profile]).clients[0]
    space = _find_space(client, scope.workspace or "")
    stage = profile.stage_of(space.name)
    source, note = show.SOURCE_SNAPSHOT, ""
    if not context.fresh:
        # The report join is one call when the snapshot lacks it (#87): else
        # each item's `reports` row is unknown while the workspace counts them.
        space, _ = screen.load_space(
            profile, space, cached_only=True, reports_live=True
        )
    if context.fresh or space.needs_read:
        read, pause = screen.load_space(
            profile,
            space,
            cached_only=False,
            fresh=context.fresh,
            keep=screen.keep_for(client),
        )
        if read.status == radar.LOADED and read is not space:
            space, source = read, show.SOURCE_TENANT
        else:
            why = read.error or (screen.pause_word(pause) if pause.any else "no answer")
            if space.status != radar.LOADED:
                raise Stop(
                    UNANSWERED_READ,
                    NOT_READ.format(client=client.name, workspace=space.name, why=why),
                )
            note = STILL_OLD.format(why=why)
    return Loaded(client, space, source=source, stage=stage, profile=profile, note=note)


def _pick(loaded: Loaded, name: str, kind: str | None) -> radar.Model:
    client, space = loaded.client.name, loaded.space.name
    found = show.candidates(loaded.space.items, name, kind)
    if not found:
        raise Stop(
            UNANSWERED_ITEM,
            NOT_FOUND.format(client=client, workspace=space, name=name),
        )
    if len(found) > 1:
        words = [model.type_word for model in found]
        places = ", ".join(f"{model.row.name} ({model.type_word})" for model in found)
        raise Stop(
            UNANSWERED_AMBIGUOUS,
            AMBIGUOUS.format(
                name=name,
                client=client,
                workspace=space,
                places=places,
                tail=AMBIGUOUS_TYPE if len(set(words)) > 1 else "",
            ),
        )
    return found[0]


def _source_line(loaded: Loaded) -> str:
    """One format for an item and a workspace, from any source."""
    if loaded.source == show.SOURCE_FICTIONAL:
        return FICTIONAL
    line = PROVENANCE.format(
        source=loaded.source, checked=_clock(loaded.space.checked)
    )
    return line + FRESH_HINT if loaded.source == show.SOURCE_SNAPSHOT else line


def _print(
    head: str,
    rows: Sequence[tuple[str, Any]],
    loaded: Loaded,
    items: Sequence[str] = (),
    reason: str = "",
) -> None:
    out = console()
    out.print(safe_text(head))
    for label, value in rows:
        line = Text(f"{label:<{DETAIL_LABEL_WIDTH}}")
        line.append_text(value if isinstance(value, Text) else Text(str(value)))
        out.print(line)
    if reason:
        out.print(Text(f"{GLYPH_WARN} {reason}"))
    for item in items:
        out.print(safe_text(item))
    out.print(Text(_source_line(loaded), style="dim"))
    if loaded.note:
        out.print(Text(f"{GLYPH_WARN} {loaded.note}"))


def show_command(
    ctx: typer.Context,
    scope: ScopeArgument,
    kind: TypeOption = None,
) -> None:
    """One item as the Radar pane shows it, or one workspace. A read."""
    context = app_context(ctx)
    try:
        try:
            target = board.parse_watch_scope(scope)
        except board.BoardError as exc:
            raise Stop(UNANSWERED_SCOPE, str(exc)) from None
        if not target.workspace:
            raise Stop(UNANSWERED_SCOPE, NO_WORKSPACE_PART)
        if kind is not None and kind not in TYPE_CHOICES:
            raise Stop(UNANSWERED_SCOPE, BAD_TYPE.format(words=", ".join(TYPE_CHOICES)))
        if kind is not None and not target.item:
            raise Stop(UNANSWERED_SCOPE, TYPE_ON_WORKSPACE)
        loaded = _fictional(target) if demo.wanted() else _load(context, target)
        model = _pick(loaded, target.item, kind) if target.item else None
    except Stop as exc:
        raise _stop(exc) from None

    client, space = loaded.client.name, loaded.space
    if model is None:
        bad = any(show.findings(item) for item in space.items)
        code = EXIT_FINDINGS if bad else EXIT_CLEAN
        if context.json_mode:
            emit_json(
                show.workspace_payload(
                    client, space, loaded.stage, source=loaded.source, note=loaded.note
                )
            )
            raise typer.Exit(code)
        rows = show.workspace_rows(space, loaded.stage)
        head = HEAD_WORKSPACE.format(client=client, workspace=space.name)
        _print(head, rows, loaded, show.item_lines(space))
        raise typer.Exit(code)

    schedule = loaded.schedule(model, fresh=context.fresh)
    now = datetime.now().astimezone()
    detail = radar.item_detail(model, schedule, now, shorten=short_failure)
    code = EXIT_FINDINGS if show.findings(model) else EXIT_CLEAN
    if context.json_mode:
        emit_json(
            show.item_payload(
                model,
                detail,
                source=loaded.source,
                checked=space.checked,
                note=loaded.note,
            )
        )
        raise typer.Exit(code)
    head = HEAD_ITEM.format(
        client=client, workspace=space.name, name=model.row.name, kind=model.type_word
    )
    _print(head, show.public_lines(detail), loaded, reason=show.unknown_reason(model))
    raise typer.Exit(code)
