"""The watch tree logic — scopes, rows and panes, without a screen (ADR 0002 §6).

Pure logic (ADR 0001 §2): nothing here opens a socket, reads a file, or draws a
terminal. `cli/watch.py` reads the estate and drives Textual; this module
decides what a row *says*. Everything the operator will actually read — the
glyphs, the sort order, the portal URL — is therefore provable offline, with no
tenant and no running app, which is the only way a TUI stays testable.

**The tree mirrors the portal.** One flat list of items per workspace, sorted by
name, with a type glyph. No folders per type, no grouping, no invented
hierarchy: an operator who knows where a thing sits in `app.powerbi.com` knows
where it sits here, and a second taxonomy would have to be learned and kept
true. The `t` key filters that one list instead (`TYPE_CYCLE`).

**A row's state is a glyph, not a colour** (ADR 0001 §5). A monochrome screen
and `NO_COLOR` lose nothing: `✓ ✗ ⚠ ○` carry the state on their own.

**Only a semantic model has a refresh state.** A report has no refresh history,
so its state cell is *blank* rather than `⚠`. An unknown is a claim about a
question somebody asked, and nobody asked a report when it last refreshed. The
blank is exactly one cell, so the name column still lines up with the models
above and below it.

**The detail pane is a value, not a widget.** `ItemDetail` is six `(label,
Text)` pairs and a `to_dict()`, built here and merely *drawn* by `cli/watch.py`.
That is what lets the pane's content be proved without a terminal, and it is
what `fs show --json` will return in v0.6 (ADR 0002 §7) — one object, rendered
two ways, so the screen and the agent lane cannot disagree about a model.

**The palette is imported, never re-declared.** The glyph vocabulary lives in
`cli/tokens.py` (`docs/design.md`), and the neutralising of tenant text lives in
`cli/render.py`. Both are leaves — no I/O, no command imports — so drawing on
them here does not put a front door underneath the core. A second copy of `✓`
in this module is precisely the drift the palette module exists to stop.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

from rich.text import Text

from fabricsensei.cli.render import safe_text, short_actor
from fabricsensei.cli.tokens import (
    DETAIL_LABEL_WIDTH,
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_RUNNING,
    GLYPH_WARN,
    HEADER_LIVE,
    HEADER_PAUSED,
    MODEL_MAX,
    NONE_DASH,
    TYPE_GLYPH,
    TYPE_GLYPH_OTHER,
    UNKNOWN,
    WORKSPACE_MAX,
    duration,
    short_account,
    sparkline,
    truncate_middle,
)
from fabricsensei.core.inventory import normalize_name
from fabricsensei.core.redact import redact_text
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_NO_RUNS,
    STATE_OK,
    STATE_RUNNING,
    STATE_UNKNOWN,
    RefreshHealth,
    describe_error,
    next_scheduled,
)
from fabricsensei.core.runs import describe_failure, next_run, schedule_enabled


class BoardError(ValueError):
    """A question about the watch tree that cannot be answered as asked."""


def fold(value: Any) -> str:
    """The comparison key for a tenant name.

    NFC-normalized, trimmed and case-folded — the same key `core.inventory`
    matches items on. A name typed on macOS arrives decomposed and the same
    name from the tenant arrives composed; they render identically and compare
    unequal, which is how a scope silently selects nothing.
    """
    return normalize_name(value).casefold()


# -- scope --------------------------------------------------------------


@dataclass(frozen=True)
class WatchScope:
    """`client/workspace/item`, every part optional (ADR 0002 §3)."""

    client: str | None = None
    workspace: str | None = None
    item: str | None = None

    @property
    def any(self) -> bool:
        return any((self.client, self.workspace, self.item))

    def matches_workspace(self, name: Any) -> bool:
        """Whether a linked workspace name is the one this scope named."""
        return bool(self.workspace) and fold(name) == fold(self.workspace)

    def matches_item(self, name: Any) -> bool:
        """Whether an item name is the one this scope named."""
        return bool(self.item) and fold(name) == fold(self.item)


#: How many segments the grammar has. A fourth is not a deeper scope, it is a
#: typo — there is nothing below an item.
_MAX_SEGMENTS = 3


def parse_watch_scope(text: str | None) -> WatchScope:
    """`client[/workspace[/item]]` (ADR 0002 §3).

    Strict about empty segments, for the same reason `activity.parse_scope` is:
    `acme/` and `/prod` read as "everything under acme" and "prod in every
    client", and both are a slip of the finger rather than a wildcard anybody
    typed on purpose. A scope that means something the operator did not ask for
    is worse than an error, because it still puts a screen up.
    """
    if text is None or not text.strip():
        return WatchScope()
    segments = text.split("/")
    if len(segments) > _MAX_SEGMENTS:
        raise BoardError(
            f"invalid scope {text!r}: expected client, client/workspace, or "
            "client/workspace/item"
        )
    cleaned = [segment.strip() for segment in segments]
    if not all(cleaned):
        raise BoardError(
            f"invalid scope {text!r}: an empty name is not a wildcard — "
            "expected client, client/workspace, or client/workspace/item"
        )
    padded = [*cleaned, None, None][:_MAX_SEGMENTS]
    return WatchScope(client=padded[0], workspace=padded[1], item=padded[2])


# -- item types ---------------------------------------------------------

TYPE_SEMANTIC_MODEL = "SemanticModel"
TYPE_REPORT = "Report"
TYPE_PAGINATED_REPORT = "PaginatedReport"
TYPE_DASHBOARD = "Dashboard"
TYPE_DATAFLOW = "Dataflow"

#: What `t` cycles through, in order, `None` being "all". Locked (roadmap #2):
#: the order is the order an operator thinks about an estate — the model first,
#: then the things that read from it — and it wraps so `t` is the only key
#: needed to get back to where it started.
TYPE_CYCLE: tuple[str | None, ...] = (
    None,
    TYPE_SEMANTIC_MODEL,
    TYPE_REPORT,
    TYPE_PAGINATED_REPORT,
    TYPE_DASHBOARD,
    TYPE_DATAFLOW,
)

_TYPE_GLYPH_FOLDED = {fold(name): glyph for name, glyph in TYPE_GLYPH.items()}


def next_type(current: str | None) -> str | None:
    """The next step of the `t` cycle, wrapping at the end.

    A value that is not in the cycle restarts it rather than raising: `t` is a
    key on a screen, and a screen has nowhere to put a traceback.
    """
    try:
        index = TYPE_CYCLE.index(current)
    except ValueError:
        return TYPE_CYCLE[0]
    return TYPE_CYCLE[(index + 1) % len(TYPE_CYCLE)]


def type_glyph(item_type: Any) -> str:
    """The one-cell mark for an item type, `·` for anything unmapped."""
    return _TYPE_GLYPH_FOLDED.get(fold(item_type), TYPE_GLYPH_OTHER)


def is_model(item_type: Any) -> bool:
    """Whether a type is the one type that has a refresh history."""
    return fold(item_type) == fold(TYPE_SEMANTIC_MODEL)


def is_report(item_type: Any) -> bool:
    """Whether a type is the one type that reads a model.

    Paginated reports are deliberately not included. They have their own item
    type, they are frequently backed by a SQL endpoint rather than a semantic
    model, and a `model` line saying `⚠ unknown` on every one of them would be a
    column of noise about a question that does not apply.
    """
    return fold(item_type) == fold(TYPE_REPORT)


# -- rows ---------------------------------------------------------------

#: Normalized refresh state → its glyph. `unknown` is `⚠` and never blank: a
#: state this version cannot read is a state an operator should look at.
STATE_GLYPH = {
    STATE_OK: GLYPH_PASS,
    STATE_FAILED: GLYPH_FAIL,
    STATE_RUNNING: GLYPH_RUNNING,
    STATE_DISABLED: GLYPH_OFF,
    STATE_UNKNOWN: GLYPH_WARN,
}

#: The state cell of a row that has no refresh state. One cell, so the type
#: glyph and the name of a report line up with the model above it.
BLANK_STATE = " "


@dataclass(frozen=True)
class ItemRow:
    """One item in one workspace, as the tree lists it.

    `ago` arrives pre-rendered rather than computed here, and that is
    deliberate: it is `cli/status.ago` — the same phrasing the board prints —
    handed in by the caller. Reaching up into the CLI to compute it would put a
    renderer under the model for a string the model does not otherwise need.

    `state` is `None` for anything that is not a semantic model, and also for a
    model whose history is empty. The two are different facts and the second
    one is a `⚠`: an item that has never refreshed has an answer, and the
    answer is worth looking at.
    """

    name: str
    type: str
    item_id: str
    workspace: str
    workspace_id: str
    profile: str = ""
    state: str | None = None
    #: Whether the refresh history could be read at all. `False` is the `401`
    #: on the refresh endpoint — unknown, never healthy (ADR 0001 §6).
    state_read: bool = True
    #: Refreshed-ago for a model, modified-ago for everything else.
    ago: str = ""
    owner: str | None = None
    modified_utc: datetime | None = None
    #: For a report, the id of the model it reads (`datasetId`). Empty for a
    #: model, and empty for a report whose join could not be read — the two are
    #: told apart by `is_report`, never by the emptiness of this field, because
    #: "reads nothing" and "we did not ask" render differently (ADR 0001 §6).
    dataset_id: str = ""
    #: The workspace is the account's own "My workspace": the portal names it
    #: `groups/me`, never by its id (dogfood gap 19).
    personal: bool = False

    @property
    def is_model(self) -> bool:
        return is_model(self.type)

    @property
    def is_report(self) -> bool:
        return is_report(self.type)

    @property
    def failed(self) -> bool:
        """Whether this row is one the workspace count should report."""
        return self.is_model and self.state_read and self.state == STATE_FAILED

    @property
    def unread(self) -> bool:
        """Whether this row's refresh history could not be read."""
        return self.is_model and not self.state_read

    @property
    def url(self) -> str:
        return portal_url(
            self.workspace_id, self.type, self.item_id, personal=self.personal
        )


def state_glyph(row: ItemRow) -> str:
    """The state cell for a row: a glyph, or one blank cell.

    Three different silences, and only one of them is blank:

    - not a semantic model — nothing was asked, so nothing is claimed,
    - a history that would not read — `⚠`, because the question failed,
    - a history that read and is empty — `⚠`, because never refreshed is a
      finding an operator wants, not an absence.
    """
    if not row.is_model:
        return BLANK_STATE
    if not row.state_read:
        return GLYPH_WARN
    return STATE_GLYPH.get(row.state or STATE_UNKNOWN, GLYPH_WARN)


def row_parts(row: ItemRow) -> tuple[str, str, str]:
    """One item row, split where the hyperlink starts and stops.

    The name is the middle part because the name is the only part that becomes
    an OSC 8 link (ADR 0002 §6). A glyph inside a hyperlink is a glyph that
    opens a browser when somebody clicks near it, and an age is not a thing to
    click at all.
    """
    prefix = f"{state_glyph(row)} {type_glyph(row.type)} "
    name = safe_text(truncate_middle(row.name, MODEL_MAX))
    suffix = ""
    if row.ago:
        suffix += f"  {safe_text(row.ago)}"
    owner = short_actor(row.owner) if row.owner else ""
    if owner:
        suffix += f"  {safe_text(owner)}"
    return prefix, name, suffix


def row_text(row: ItemRow) -> str:
    """One item row as a single line of plain text."""
    return "".join(row_parts(row))


def failed_models(rows: Iterable[ItemRow]) -> int:
    """How many models in a workspace failed their latest refresh."""
    return sum(1 for row in rows if row.failed)


def unread_models(rows: Iterable[ItemRow]) -> int:
    """How many models in a workspace would not answer their history."""
    return sum(1 for row in rows if row.unread)


def workspace_text(name: Any, *, failed: int = 0, unread: int = 0) -> str:
    """A workspace row: its name, and only the counts it has earned.

    A collapsed workspace has made no calls, so it has no counts and shows
    nothing but its name. Zero is not printed either: `0 ✗` beside every
    healthy workspace is a column of noise that buries the one that is not.
    """
    text = safe_text(truncate_middle(str(name), WORKSPACE_MAX))
    if failed > 0:
        text += f"  {failed} {GLYPH_FAIL}"
    if unread > 0:
        text += f"  {GLYPH_WARN} {unread} unread"
    return text


def watch_map(
    watch: Mapping[str, str] | None, linked: Mapping[str, str] | None
) -> dict[str, str]:
    """Which workspaces the board polls: the watch set, or every linked one.

    An empty watch set is **not** "watch nothing" (ADR 0002 §4). It is a profile
    that has never been through the picker — every profile written before #100 —
    and the board keeps behaving for it exactly as it did: it polls what is
    linked. A watch set that means "nothing" would turn a schema addition into a
    silent feature removal for every existing config.
    """
    return dict(watch) if watch else dict(linked or {})


def unwatch_leaves_none(watched: Mapping[str, str], dropped: Collection[str]) -> bool:
    """Whether an unwatch of the ids in `dropped` would empty the watch set.

    `watched` is what the board polls today (`watch_map`). An empty watch set
    means every linked workspace, so an unwatch of the last watched one would
    turn every row to watched. The callers refuse it.
    """
    ids = set(watched.values())
    return bool(ids) and ids <= set(dropped)


def watch_text(
    watch: Mapping[str, str] | None, linked: Mapping[str, str] | None
) -> str:
    """The header's watch-set summary: `watch: 3 of 8`, or `watch: linked`.

    Counted over **ids**, not names: `watch` and `workspace_map` are both keyed
    by a display name, and one workspace linked under two names is one workspace.

    The denominator is what this profile knows about locally — everything linked,
    plus anything watched that is not — so the header costs nothing to draw. It
    is deliberately not "every workspace the account can see": that is a tenant
    call, and a header that spends one on every repaint is the shape of cost this
    whole surface exists to avoid.
    """
    if not watch:
        return "watch: linked"
    watched = {str(value) for value in watch.values()}
    known = watched | {str(value) for value in (linked or {}).values()}
    return f"watch: {len(watched)} of {len(known)}"


# -- the poll clock -----------------------------------------------------

#: What the right half of the header is saying, most urgent first. Stable
#: strings: they are asserted on, and v0.6's `fs show --json` will return them.
POLL_SIGN_IN = "sign-in"
POLL_THROTTLED = "throttled"
POLL_BUDGET = "budget"
POLL_LIVE = "live"

SIGN_IN_TEXT = f"{GLYPH_WARN} sign-in needed"


def _clock(moment: datetime | None) -> str:
    """One moment as the header writes it: local, to the minute."""
    return moment.astimezone().strftime("%H:%M") if moment else NONE_DASH


@dataclass(frozen=True)
class PollStatus:
    """What the poll clock says — one state at a time, in priority order.

    A screen with three things wrong shows the one an operator can act on, and
    the order is not a preference: a signed-out session makes the throttle
    irrelevant, and a throttle makes the local budget irrelevant. Rendering them
    together would put three explanations in a corner sized for one, and the
    operator would read none of them.

    Pure, and a value rather than a widget method, for the same reason
    `ItemDetail` is: what an operator reads off the header is then provable with
    no terminal attached.
    """

    auth_required: bool = False
    #: When the tenant said it would answer again. `Retry-After`, honoured as
    #: given (`fabric.client.ThrottledError.retry_after`) — never shortened.
    throttled_until: datetime | None = None
    #: When the local rate budget's window frees up enough to poll again.
    budget_until: datetime | None = None
    polled: datetime | None = None
    #: The soonest timer still pending. `None` when nothing is scheduled, which
    #: is what a board with every workspace collapsed looks like.
    next_poll: datetime | None = None

    @property
    def state(self) -> str:
        if self.auth_required:
            return POLL_SIGN_IN
        if self.throttled_until is not None:
            return POLL_THROTTLED
        if self.budget_until is not None:
            return POLL_BUDGET
        return POLL_LIVE

    @property
    def paused(self) -> bool:
        """Whether the timers may reach a tenant at all right now."""
        return self.state != POLL_LIVE

    @property
    def text(self) -> str:
        state = self.state
        if state == POLL_SIGN_IN:
            return SIGN_IN_TEXT
        if state == POLL_THROTTLED:
            return f"{HEADER_PAUSED} throttled · retry {_clock(self.throttled_until)}"
        if state == POLL_BUDGET:
            return f"{HEADER_PAUSED} budget · resumes {_clock(self.budget_until)}"
        return (
            f"{HEADER_LIVE} live · polled {_clock(self.polled)} "
            f"· next {_clock(self.next_poll)}"
        )


def profile_text(name: Any, account: Any = "") -> str:
    """A profile row: the client, and which account is reading it.

    The account is on screen because a consultant signs into several tenants
    and the answer to "why can I not see that workspace" is usually "you are
    this account here".
    """
    return f"{safe_text(name)}  ·  {safe_text(short_account(account))}"


# -- filters ------------------------------------------------------------


def name_filter(rows: Sequence[ItemRow], text: str | None) -> list[ItemRow]:
    """Rows whose name contains `text`, case- and accent-insensitively.

    Substring rather than prefix: an operator remembers a fragment from the
    middle of a name far more often than its first letters.
    """
    wanted = fold(text or "")
    if not wanted:
        return list(rows)
    return [row for row in rows if wanted in fold(row.name)]


def type_filter(rows: Sequence[ItemRow], item_type: str | None) -> list[ItemRow]:
    """Rows of one type. `None` is the whole list, which is `t`'s first step."""
    if not item_type:
        return list(rows)
    wanted = fold(item_type)
    return [row for row in rows if fold(row.type) == wanted]


def sort_rows(rows: Iterable[ItemRow]) -> list[ItemRow]:
    """Every item of a workspace in one flat run, by name.

    Not grouped by type. The portal does not group them, and a tree that does
    moves a report the operator was looking at the moment its type filter
    changes.

    The id breaks a tie so the order is stable across reads: two items in one
    workspace may legitimately share a name and a different type, and a list
    that reorders itself between paints is a list nobody can point at.
    """
    return sorted(rows, key=lambda row: (fold(row.name), row.item_id))


# -- the item ↔ model join ----------------------------------------------


def reports_on(rows: Iterable[ItemRow], model_id: Any) -> list[ItemRow]:
    """Every report in this workspace that reads one model, in name order.

    Matched on the id and never on the name: two items in one workspace may
    legitimately share a name (`sort_rows`), and a join on a display name is a
    join that silently attributes one team's report to another team's model.
    """
    wanted = str(model_id or "")
    if not wanted:
        return []
    return sort_rows(row for row in rows if row.dataset_id == wanted)


def parent_model(rows: Iterable[ItemRow], report: ItemRow) -> ItemRow | None:
    """The model a report reads, or `None` when this workspace cannot say.

    `None` covers three different silences — the reports read failed, the report
    reads no model, and the model lives in another workspace — and the pane
    renders all three as `⚠ unknown`. They are the same claim to an operator:
    this version cannot name it.
    """
    if not report.dataset_id:
        return None
    for row in rows:
        if row.item_id == report.dataset_id and row.is_model:
            return row
    return None


# -- portal links -------------------------------------------------------

#: The portal's own base. Every link in the tree is built from this and the map
#: below, in one place, so a path Microsoft changes is a one-line fix rather
#: than a hunt through five call sites.
PORTAL_BASE = "https://app.powerbi.com/groups"

#: Item type → its path under the workspace. A type that is not here links to
#: the workspace: a wrong deep link lands an operator on an error page, while
#: the workspace page is always somewhere they can carry on from.
PORTAL_PATHS = {
    fold(TYPE_SEMANTIC_MODEL): "datasets/{item}/details",
    fold(TYPE_REPORT): "reports/{item}",
    fold(TYPE_PAGINATED_REPORT): "rdlreports/{item}",
    fold(TYPE_DASHBOARD): "dashboards/{item}",
    fold(TYPE_DATAFLOW): "dataflows/{item}",
}


def _escaped(value: Any) -> str:
    """One path segment, with nothing in it that can leave the segment.

    `safe=""` on purpose: the default keeps `/`, and a tenant string carrying a
    slash would then rewrite the path it was supposed to sit inside.
    """
    return quote(str(value or ""), safe="")


#: The segment the portal uses for the account's own "My workspace".
PORTAL_PERSONAL = "me"


def portal_url(
    workspace_id: Any,
    item_type: Any = None,
    item_id: Any = None,
    *,
    personal: bool = False,
) -> str:
    """The `app.powerbi.com` page for a workspace, or for one item in it.

    A personal workspace is `groups/me`: the portal does not take its id."""
    segment = PORTAL_PERSONAL if personal else _escaped(workspace_id)
    workspace = f"{PORTAL_BASE}/{segment}"
    if not item_type or not item_id:
        return workspace
    path = PORTAL_PATHS.get(fold(item_type))
    if path is None:
        return workspace
    return f"{workspace}/{path.format(item=_escaped(item_id))}"


# -- the detail pane ----------------------------------------------------

#: The eight labels of the model pane, in the one order they are ever drawn in
#: (ADR 0003 §4). The order changed once, from ADR 0002 §7's six, before any
#: JSON consumer existed. It froze when `fs show` shipped (v0.7, #103): rows
#: are appended below `portal` and nothing above them moves. The whole
#: value of a pane that never moves is that the eye learns where a fact sits and
#: stops reading the labels.
LABEL_STATE = "state"
LABEL_STARTED = "started"
LABEL_RUNS = "runs"
LABEL_NEXT = "next"
LABEL_OWNER = "owner"
LABEL_REPORTS = "reports"
LABEL_FAILURE = "failure"
LABEL_PORTAL = "portal"

MODEL_LABELS: tuple[str, ...] = (
    LABEL_STATE,
    LABEL_STARTED,
    LABEL_RUNS,
    LABEL_NEXT,
    LABEL_OWNER,
    LABEL_REPORTS,
    LABEL_FAILURE,
    LABEL_PORTAL,
)

#: The tenant's `refreshType` → the word the `started` row says (ADR 0003 §4).
#: A type this version does not know is shown as the tenant wrote it, folded to
#: lower case: a word we cannot map is still a fact worth reading.
STARTED_BY = {
    "scheduled": "schedule",
    "viaapi": "api",
    "viaenhancedapi": "api",
    "ondemand": "on demand",
    "ondemandtraining": "on demand",
    "viaxmlaendpoint": "xmla",
}

#: The report pane. Three lines, and two for everything else: a dashboard has no
#: model to name, and a label whose value is always `⚠ unknown` teaches an
#: operator to stop reading the column.
LABEL_MODEL = "model"
LABEL_MODIFIED = "modified"
LABEL_LINK = "link"

REPORT_LABELS: tuple[str, ...] = (LABEL_MODEL, LABEL_MODIFIED, LABEL_LINK)
OTHER_LABELS: tuple[str, ...] = (LABEL_MODIFIED, LABEL_LINK)

#: A history that read and holds nothing. Not `⚠ unknown`: the question was
#: answered, and the answer is that this model has never run.
NEVER_REFRESHED = "never refreshed"
NEVER_STATE = f"{GLYPH_WARN} never"

#: The schedule is off — an answer, and never a warning (`cli/tokens.py`).
SCHEDULE_OFF = f"{GLYPH_OFF} schedule off"

#: Zero reports read this model. Known and empty, so it is a word rather than
#: `⚠ unknown` and rather than a blank line.
NO_REPORTS = "none"

#: The latest run failed and carried no reason with it. Not `—`, which would
#: read as "nothing went wrong", and not `⚠ unknown`, which would read as a
#: failed read: the tenant answered, and said nothing about why.
NO_REASON = f"{GLYPH_WARN} no reason recorded"

#: What the pane says before anything is selected.
EMPTY_PANE = "select an item with ⏎"


def _tenant(value: Any, *, url: str = "") -> Text:
    """One tenant-written string as renderable `Text`.

    Escaped by `safe_text` at this boundary and parsed straight back by
    `Text.from_markup`: the pair is what leaves `[red]` in a model name as the
    five characters somebody typed and never as a style, while control
    characters are gone for good. A `url` puts an OSC 8 hyperlink over exactly
    this span and no more.
    """
    return Text.from_markup(safe_text(value), style=f"link {url}" if url else "")


def when_text(moment: datetime | None, *, now: datetime) -> str:
    """A moment as a clock time, carrying its date only when it is not today.

    Local, not UTC: the operator is reading it against their own morning. The
    date is dropped for today because `06:02` is the whole question when the
    answer is "this morning", and re-adding `2026-09-08` to every line would
    push the duration off the pane.
    """
    if moment is None:
        return ""
    local = moment.astimezone()
    if local.date() == now.astimezone().date():
        return local.strftime("%H:%M")
    return local.strftime("%m-%d %H:%M")


def _runs_line(item: ItemRow, health: RefreshHealth | None) -> Text:
    """Row 3: how long the successful runs took, oldest to newest.

    The same sparkline `fs blip` draws, so the pane and the board plot one
    series. Successful runs only (`docs/design.md`): a failure that stopped after
    ten seconds is not a fast refresh. A history with runs but no success is the
    em dash — read, and nothing to plot — while no runs at all say so in words.
    """
    if not item.state_read or health is None:
        return Text(UNKNOWN)
    if not health.runs:
        return Text(NEVER_REFRESHED)
    return Text(sparkline(health.durations) or NONE_DASH)


def _started_line(health: RefreshHealth | None) -> Text:
    """Row 2: what started the latest run — schedule, api, on demand."""
    if health is None:
        return Text(UNKNOWN)
    latest = health.latest
    if latest is None:
        return Text(NONE_DASH)
    kind = fold(latest.refresh_type)
    if not kind:
        return Text(UNKNOWN)
    return _tenant(STARTED_BY.get(kind, kind))


@dataclass(frozen=True)
class ItemDetail:
    """One item as the pane draws it, and as `fs show --json` returns it.

    The lines are `(label, Text)` pairs rather than strings because line five is
    a run of hyperlinks: a report list rendered as a string could not be clicked
    and would need a second, parallel structure to carry the URLs.

    `to_dict()` exists **now**, before v0.6 needs it, so the JSON contract is
    written by the same function that renders the screen. A contract added later
    is a contract that starts by guessing what the screen meant (ADR 0002 §7).
    """

    name: str
    type: str
    workspace: str
    url: str
    lines: tuple[tuple[str, Text], ...] = ()
    #: The refresh state this pane is claiming, straight from the same
    #: `core.refresh.summarize` the board row used. Carried explicitly so the
    #: two surfaces can be *asserted* equal rather than assumed equal.
    state: str | None = None
    state_read: bool = True

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(label for label, _ in self.lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "workspace": self.workspace,
            "url": self.url,
            "state": self.state,
            "state_read": self.state_read,
            "lines": [
                {"label": label, "value": value.plain} for label, value in self.lines
            ],
        }


def _state_line(
    item: ItemRow, health: RefreshHealth | None, *, now: datetime
) -> Text:
    """Line 1: what the latest run did, when, and for how long."""
    if not item.state_read or health is None:
        return Text(UNKNOWN)
    if health.latest is None:
        return Text(NEVER_STATE)
    state = health.state
    if state == STATE_DISABLED:
        return Text(SCHEDULE_OFF)
    parts = [f"{STATE_GLYPH.get(state, GLYPH_WARN)} {state}"]
    stamp = when_text(health.when, now=now)
    # `ago` is the board's own phrasing, handed in pre-rendered by the caller
    # (`ItemRow`), so the pane and `fs blip` say "2h ago" the same way.
    if stamp:
        parts.append(f"{stamp} ({item.ago})" if item.ago else stamp)
    parts.append(duration(health.duration_seconds))
    return Text(" · ".join(parts))


def _next_line(
    schedule: Sequence[Mapping[str, Any]] | None,
    health: RefreshHealth | None,
    *,
    now: datetime,
) -> Text:
    """Line 3: when this model is next due, or why nothing can be said.

    Three outcomes and they are not interchangeable. The endpoint that would not
    answer is `⚠ unknown`; a schedule the tenant reports as off is `○ schedule
    off`; and a schedule that is on but whose next slot cannot be computed is
    unknown again, because a next-run time is something an operator plans around
    and a guessed one is worse than none.
    """
    if schedule is None:
        return Text(UNKNOWN)
    if health is not None and health.state == STATE_DISABLED:
        return Text(SCHEDULE_OFF)
    row = next(iter(schedule), None)
    if row is None or not row.get("enabled", False):
        return Text(SCHEDULE_OFF)
    moment = next_scheduled(schedule, now=now)
    if moment is None:
        return Text(UNKNOWN)
    return Text(moment.strftime("%Y-%m-%d %H:%M %Z").strip())


def _reports_line(reports: Sequence[ItemRow] | None) -> Text:
    """Line 5: every report that reads this model, each one a portal link."""
    if reports is None:
        return Text(UNKNOWN)
    if not reports:
        return Text(NO_REPORTS)
    line = Text()
    for index, report in enumerate(reports):
        if index:
            line.append(", ")
        line.append_text(_tenant(report.name, url=report.url))
    return line


def _failure_line(health: RefreshHealth | None) -> Text:
    """Line 6: why the latest run failed, in the tenant's own words.

    `—` when the latest run did not fail. The line stays on screen either way,
    because a pane whose length depends on whether something is broken is a pane
    that moves the five lines above it (ADR 0002 §7).
    """
    if health is None:
        return Text(UNKNOWN)
    latest = health.latest
    if latest is None or latest.state != STATE_FAILED:
        return Text(NONE_DASH)
    reason = model_failure(latest.error)
    return _tenant(reason) if reason else Text(NO_REASON)


def model_failure(error: Any) -> str:
    """The failure of a model's refresh as one line for a screen or a print:
    the tenant's words with every secret, URL, email and host cut
    (`core.redact.redact_text`, #103). Ids stay."""
    return redact_text(describe_error(error))


#: The owner row of an item whose owner is not the account of the client
#: (ADR 0003 §4): `⚠ owner drift · <handle>`. The words come first, and the
#: handle is cut to the cells the pane has left, so the finding is never cut.
OWNER_DRIFT = f"{GLYPH_WARN} owner drift"

#: The cells the Radar pane has left for the handle after `OWNER_DRIFT · `.
DRIFT_HANDLE_MAX = 11


def _owner_line(item: ItemRow, *, drift: bool, absent: str) -> Text:
    """The owner row: who owns the item, and owner drift when there is one.

    With no drift it is the full UPN, unlike the board's OWNER column: this is
    a pane, and a pane has room for the domain that tells two `sarah`s apart.
    With drift it is the handle the board's OWNER column shows (`short_actor`:
    the part before `@`), cut in the middle when it is longer than the room.
    """
    if not item.owner:
        return Text(absent)
    if drift:
        handle = truncate_middle(short_actor(item.owner), DRIFT_HANDLE_MAX)
        return Text.assemble(f"{OWNER_DRIFT} · ", _tenant(handle))
    return _tenant(item.owner)


def build_model_detail(
    item: ItemRow,
    health: RefreshHealth | None,
    schedule: Sequence[Mapping[str, Any]] | None,
    reports_on_model: Sequence[ItemRow] | None,
    now: datetime,
    *,
    owner_drift: bool = False,
) -> ItemDetail:
    """The eight rows of a semantic model (ADR 0003 §4).

    Every argument that can be `None` means the same thing — *this could not be
    read* — and every one of them degrades exactly one line to `⚠ unknown`
    rather than emptying the pane (ADR 0001 §6). A model whose schedule endpoint
    is closed still shows its refresh state, its runs, its owner and its
    reports.

    `health` is the `core.refresh.summarize` of the same `list_refreshes` read
    the tree row came from, which is what makes the pane and `fs blip` two
    renderings of one fact rather than two opinions.
    """
    return ItemDetail(
        name=item.name,
        type=item.type,
        workspace=item.workspace,
        url=item.url,
        state=health.state if health is not None and health.latest else item.state,
        state_read=item.state_read,
        lines=(
            (LABEL_STATE, _state_line(item, health, now=now)),
            (LABEL_STARTED, _started_line(health if item.state_read else None)),
            (LABEL_RUNS, _runs_line(item, health)),
            (LABEL_NEXT, _next_line(schedule, health, now=now)),
            (LABEL_OWNER, _owner_line(item, drift=owner_drift, absent=UNKNOWN)),
            (LABEL_REPORTS, _reports_line(reports_on_model)),
            (LABEL_FAILURE, _failure_line(health)),
            (LABEL_PORTAL, Text(item.url, style=f"link {item.url}")),
        ),
    )


#: The six labels of the run item pane, in the one order they are drawn in
#: (ADR 0003 §4, the lock of #140). One fact a row, in the words of a run.
LABEL_LAST_RUN = "last run"
LABEL_TOOK = "took"
LABEL_NEXT_RUN = "next run"

RUN_LABELS: tuple[str, ...] = (
    LABEL_STATE,
    LABEL_LAST_RUN,
    LABEL_TOOK,
    LABEL_NEXT_RUN,
    LABEL_FAILURE,
    LABEL_OWNER,
)

#: A run item whose job history was read and holds no run. An answer, and
#: never `✓` (ADR 0003 §4).
NEVER_RUN = f"{GLYPH_OFF} never run"

#: The `took` row of a run that has not ended.
STILL_RUNNING = "running"


def _run_state_line(item: ItemRow, health: RefreshHealth | None) -> Text:
    """Row 1 of a run item: the glyph and one word. The time has its own row."""
    if not item.state_read or health is None:
        return Text(UNKNOWN)
    if health.latest is None:
        return Text(NEVER_RUN if health.state == STATE_NO_RUNS else UNKNOWN)
    state = health.state
    return Text(f"{STATE_GLYPH.get(state, GLYPH_WARN)} {state}")


def _last_run_line(
    item: ItemRow, health: RefreshHealth | None, *, now: datetime
) -> Text:
    """Row 2 of a run item: when the latest run ended, or started if it has
    not ended. The em dash for an item that never ran."""
    if not item.state_read or health is None:
        return Text(UNKNOWN)
    if health.latest is None:
        return Text(NONE_DASH)
    stamp = when_text(health.when, now=now)
    if not stamp:
        return Text(UNKNOWN)
    return Text(f"{stamp} ({item.ago})" if item.ago else stamp)


def _took_line(item: ItemRow, health: RefreshHealth | None) -> Text:
    """Row 3 of a run item: how long the latest run took."""
    if not item.state_read or health is None:
        return Text(UNKNOWN)
    latest = health.latest
    if latest is None:
        return Text(NONE_DASH)
    if latest.state == STATE_RUNNING:
        return Text(STILL_RUNNING)
    return Text(duration(latest.duration_seconds))


def _next_run_line(
    schedules: Sequence[Mapping[str, Any]] | None, *, now: datetime
) -> Text:
    """Row 4 of a run item: when it is next due, or why nothing can be said.

    A schedule that was not read is `⚠ unknown`, and so is a schedule that is
    on with no slot this version can work out. Never a wrong time."""
    if schedules is None:
        return Text(UNKNOWN)
    if not schedule_enabled(schedules):
        return Text(SCHEDULE_OFF)
    moment = next_run(schedules, now=now)
    if moment is None:
        return Text(UNKNOWN)
    return Text(moment.strftime("%Y-%m-%d %H:%M %Z").strip())


def run_failure(error: Any, shorten: Callable[[str], str] | None = None) -> str:
    """The failure of a run as one line for a screen.

    The tenant writes the reason, and it can name a URL or an id. `shorten`
    cuts those: the screen hands in `fabric.client.short_failure`, which this
    module does not import (ADR 0001 §2). Then every secret, URL, email and
    host left is cut (`core.redact.redact_text`, #103). Ids stay.
    """
    reason = describe_failure(error)
    if shorten and reason:
        reason = shorten(reason)
    return redact_text(reason)


def _run_failure_line(
    health: RefreshHealth | None, shorten: Callable[[str], str] | None
) -> Text:
    """Row 5 of a run item: why the latest run failed, in the tenant's words."""
    if health is None:
        return Text(UNKNOWN)
    latest = health.latest
    if latest is None or latest.state != STATE_FAILED:
        return Text(NONE_DASH)
    reason = run_failure(latest.error, shorten)
    return _tenant(reason) if reason else Text(NO_REASON)


def build_run_detail(
    item: ItemRow,
    health: RefreshHealth | None,
    schedules: Sequence[Mapping[str, Any]] | None,
    now: datetime,
    *,
    owner_drift: bool = False,
    shorten: Callable[[str], str] | None = None,
) -> ItemDetail:
    """The six rows of a run item (ADR 0003 §4): `RUN_LABELS`, in that order.

    `shorten` cuts a URL and an id out of the failure text (`run_failure`).

    `health` is `core.runs.summarize_runs` of the job history, and `schedules`
    the rows of the job schedules. `None` for either means it was not read:
    the budget kept the call, or the tenant refused it. A run item has no
    owner this version reads, so the owner row holds the em dash.
    """
    read = health if item.state_read else None
    return ItemDetail(
        name=item.name,
        type=item.type,
        workspace=item.workspace,
        url=item.url,
        state=read.state if read is not None else item.state,
        state_read=item.state_read,
        lines=(
            (LABEL_STATE, _run_state_line(item, health)),
            (LABEL_LAST_RUN, _last_run_line(item, health, now=now)),
            (LABEL_TOOK, _took_line(item, health)),
            (LABEL_NEXT_RUN, _next_run_line(schedules, now=now)),
            (LABEL_FAILURE, _run_failure_line(read, shorten)),
            (LABEL_OWNER, _owner_line(item, drift=owner_drift, absent=NONE_DASH)),
        ),
    )


def build_report_detail(
    item: ItemRow, parent: ItemRow | None, now: datetime
) -> ItemDetail:
    """A report's pane: its model, when it changed, and where it lives.

    The same function serves a paginated report, a dashboard, a dataflow and a
    lakehouse, minus the `model` line. One builder rather than five: the two
    lines they share are the two lines this version can honestly fill for any of
    them, and a per-type builder would be five places to fix one date format.
    """
    stamp = when_text(item.modified_utc, now=now)
    modified = Text()
    if stamp:
        modified.append(f"{stamp} ({item.ago})" if item.ago else stamp)
    else:
        modified.append(UNKNOWN)
    modified.append(" · by ")
    modified.append_text(_tenant(item.owner) if item.owner else Text(UNKNOWN))

    lines: list[tuple[str, Text]] = []
    if item.is_report:
        lines.append(
            (
                LABEL_MODEL,
                _tenant(parent.name, url=parent.url)
                if parent is not None
                else Text(UNKNOWN),
            )
        )
    lines.append((LABEL_MODIFIED, modified))
    lines.append((LABEL_LINK, Text(item.url)))
    return ItemDetail(
        name=item.name,
        type=item.type,
        workspace=item.workspace,
        url=item.url,
        lines=tuple(lines),
    )


def detail_text(detail: ItemDetail | None) -> Text:
    """The whole pane body: a linked title, a subtitle, then the fixed lines.

    Rendered here rather than in the widget so that what an operator reads is
    provable with no terminal attached. The labels sit in a fixed
    `DETAIL_LABEL_WIDTH` column, which is what makes the values line up into one
    column the eye can run down.
    """
    if detail is None:
        return Text(EMPTY_PANE, style="dim")
    # An empty `Text` to start, never the title itself: a `Text`'s own style
    # applies to everything appended to it, so building on the linked title
    # would put the OSC 8 hyperlink over the whole pane.
    body = Text()
    body.append_text(_tenant(detail.name, url=detail.url))
    body.append("\n")
    body.append_text(
        _tenant(f"{type_glyph(detail.type)} {detail.type} · {detail.workspace}")
    )
    for label, value in detail.lines:
        body.append("\n")
        body.append(f"{label:<{DETAIL_LABEL_WIDTH}}")
        body.append_text(value)
    return body
