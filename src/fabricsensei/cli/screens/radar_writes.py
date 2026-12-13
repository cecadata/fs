"""The v0.5 write actions of the Radar pane, as locked on #146 (2026-10-14).

ADR 0003 §4, amended 2026-10-14. This module holds what the pane draws for
the writes; `radar.py` wires it in. It never sends: every write goes through
`cli/gate.run_write`, which `radar.py` calls in a worker.

**Four fixed rows.** Every item shows the same four rows, in this order, where
the locked list had `Refresh now`: `Why it failed` · `Refresh now` (a model) or
`Run now` (a run item) · `Cancel` · `Refresh SQL endpoint`. A row with nothing
to do stays in place, dim, with the reason (`no failure`, `nothing running`,
`no endpoint`, the v0.6 words of #149: they fit the 44-column pane). Nothing
moves when the item changes. v0.6 adds two rows under them
(`radar_space.item_rows`).

**`Why it failed`** is a read, no gate: `core.why.explain` on the newest
failure, and the pattern of the last five runs. The raw text is redacted
(`core.redact`) before `explain` hands it back.

**The confirm** takes the place of the action list, under the facts. The plan
(the `does` line, the `⚠` warnings, before → after) sits above the fields.
Field 1: the workspace name. Field 2, on a `prod` workspace only: `prod`. The
match is exact and case-sensitive, and only `⏎` moves on. A single key never
confirms. `esc` leaves. The match the gate trusts is its own
(`gate.confirm_typed`): this one only decides when the pane hands over.
"""

from __future__ import annotations

import queue
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from fabricsensei.cli.screens.brand import cut, pill
from fabricsensei.cli.tokens import (
    GLYPH_WARN,
    KPI_BAD,
    MENU_FG,
    OK_GREEN,
    TEAL,
    WARN_AMBER,
)
from fabricsensei.core import gate, radar, why
from fabricsensei.core.profiles import STAGE_PROD, Profile
from fabricsensei.core.refresh import STATE_FAILED
from fabricsensei.core.writes.cancel import CancelRefresh, CancelRun
from fabricsensei.core.writes.refresh import RefreshModel
from fabricsensei.core.writes.run import RunItem
from fabricsensei.core.writes.sql_sync import (
    Lakehouse,
    ModelSource,
    SqlSync,
    lakehouse_to_sync,
)

#: The kinds of the four rows. `WHY` is a read; the rest write.
WHY, REFRESH, RUN, CANCEL, SQL = "why", "refresh", "run", "cancel", "sql"
WRITES = frozenset({REFRESH, RUN, CANCEL, SQL})

#: A row that is drawn and cannot be picked: a dim row with its reason, or a
#: blank row that holds a place.
IDLE = ""

#: The labels and the reasons of the four rows (the lock of #146).
LABEL_WHY = "Why it failed"
LABEL_REFRESH = "Refresh now"
LABEL_RUN = "Run now"
LABEL_CANCEL = "Cancel"
LABEL_SQL = "Refresh SQL endpoint"
NO_FAILURE = "no failure"
NOTHING_RUNNING = "nothing running"
NO_SQL_ENDPOINT = "no endpoint"

#: The cell where the command column starts. The label column is never cut;
#: a command that does not fit whole in the rest of the row is not drawn.
COMMAND_AT = 23

#: The words above the fields, and the line under them.
ASK_WORKSPACE = "type the workspace name"
ASK_PROD = "type prod"
CONFIRM_KEYS = "⏎ when it matches · esc leaves"
NO_MATCH = "does not match"
MATCHES = "matches"
UNKNOWN_ERROR = "unknown error"

#: The plan lines of the pane. The value is cut to the row, never wrapped.
PLAN_HEAD = "plan · stage {stage}"


Row = tuple[str, str, str]


def scope(model: radar.Model) -> str:
    """`client/name`: the scope of the write commands (#76, #147, #77)."""
    return f"{model.client}/{model.row.name}"


def source_of(model: radar.Model) -> ModelSource | None:
    """The source of a model, for `Refresh SQL endpoint`. No read of fs gives
    a model's source yet, so it is `None`, and the row is dim with its
    reason."""
    return None


def lakehouse_of(model: radar.Model) -> Lakehouse | None:
    """The lakehouse whose SQL endpoint a Direct Lake model reads, or `None`."""
    if model.is_run:
        return None
    return lakehouse_to_sync(source_of(model))


def write_rows(model: radar.Model) -> list[Row]:
    """(label, command, kind) of the four fixed rows. A row with nothing to do
    has the kind `IDLE`, and its reason in the place of the command."""
    path = scope(model)
    if model.failed:
        failed = (LABEL_WHY, f"fs why {path}", WHY)
    else:
        failed = (LABEL_WHY, NO_FAILURE, IDLE)
    if model.is_run:
        start = (LABEL_RUN, f"fs run {path}", RUN)
    else:
        start = (LABEL_REFRESH, f"fs refresh run {path}", REFRESH)
    if model.state == radar.RUNNING:
        stop = (LABEL_CANCEL, f"fs cancel {path}", CANCEL)
    else:
        stop = (LABEL_CANCEL, NOTHING_RUNNING, IDLE)
    lakehouse = lakehouse_of(model)
    if lakehouse is not None:
        sync = (LABEL_SQL, f"fs sql-sync {model.client}/{lakehouse.name}", SQL)
    else:
        sync = (LABEL_SQL, NO_SQL_ENDPOINT, IDLE)
    return [failed, start, stop, sync]


def pickable(kind: str) -> bool:
    return kind != IDLE


def action_line(label: str, command: str, kind: str, on: bool, width: int) -> Text:
    """One row of the action list. The label is whole; the command is whole
    or not drawn. A dim row draws its reason where the command goes.

    The command column starts at `COMMAND_AT` on every row, always. A label
    whose pill reaches into that column (the pill of `Refresh SQL endpoint`
    when it is picked) draws no command; the hint line shows it."""
    if not label:
        return Text()
    if kind == IDLE:
        left, right = Text(f"  {label}", style="dim"), Text(command, style="dim")
    else:
        left = pill(label, on, 15)
        right = Text(command, style=TEAL if on else "dim")
    # The pad of an unpicked pill is spaces: only the drawn part counts.
    drawn = cell_len(left.plain.rstrip())
    if drawn >= COMMAND_AT or not command:
        return left
    if COMMAND_AT + cell_len(command) > width:
        return left
    size = cell_len(left.plain)
    if size > COMMAND_AT:
        left.right_crop(size - COMMAND_AT)
    left.append(" " * (COMMAND_AT - cell_len(left.plain)))
    left.append_text(right)
    return left


# -- the target and the write ----------------------------------------------


def linked_name(profile: Profile, workspace_id: str) -> str | None:
    """The linked name of a workspace, by its id: the name the gate checks."""
    return next(
        (name for name, wid in profile.workspace_map.items() if wid == workspace_id),
        None,
    )


def write_for(
    model: radar.Model, kind: str, profile: Profile
) -> tuple[gate.WriteType, gate.Target] | None:
    """The write type of one pane row, and its target. `None` when the
    workspace is not linked: the pane says so, and nothing is planned."""
    workspace_id = model.row.workspace_id
    lakehouse = lakehouse_of(model) if kind == SQL else None
    if lakehouse is not None:
        workspace_id = lakehouse.workspace_id
    name = linked_name(profile, workspace_id)
    if name is None:
        return None
    row = model.row
    write: gate.WriteType
    if kind == REFRESH:
        write = RefreshModel(dataset_id=row.item_id, model=row.name, scope=scope(model))
    elif kind == RUN:
        write = RunItem(
            item_id=row.item_id, item=row.name, item_type=row.type, scope=scope(model)
        )
    elif kind == CANCEL and model.is_run:
        write = CancelRun(item_id=row.item_id, item=row.name, item_type=row.type)
    elif kind == CANCEL:
        write = CancelRefresh(dataset_id=row.item_id, model=row.name)
    elif kind == SQL and lakehouse is not None:
        write = SqlSync(lakehouse.name)
    else:
        return None
    return write, gate.Target(profile, name)


# -- why it failed ----------------------------------------------------------


@dataclass(frozen=True)
class Why:
    """What `Why it failed` shows for one item."""

    match: why.WhyMatch
    pattern: str


def explain(model: radar.Model) -> Why | None:
    """The newest failure explained, and the last-5 pattern. `None` when the
    item did not fail."""
    health = model.health
    if not model.failed or health is None or health.latest is None:
        return None
    kind = model.type_word if model.type_word in why.KINDS else None
    match = why.explain(health.latest.error, kind=kind, scope=scope(model))
    last = health.states[-why.PATTERN_RUNS :] or (health.latest.state,)
    failed = sum(1 for state in last if state == STATE_FAILED)
    return Why(match, f"{failed} of last {len(last)} failed")


#: The raw lines an unknown error shows, at most.
RAW_LINES = 4


def why_view(found: Why, width: int) -> RenderableType:
    """Title, cause, fix, command and pattern, in the place of the actions."""
    match = found.match
    rows = Table.grid(padding=(0, 1))
    rows.add_column(style="dim", width=5, no_wrap=True)
    rows.add_column(width=max(width - 6, 10))
    known = match.error_class
    if known is not None:
        head = Text(known.title, style=f"bold {MENU_FG}")
        rows.add_row(Text("cause"), Text(known.cause))
        rows.add_row(Text("fix"), Text(known.fix))
        if match.command:
            rows.add_row(Text("run"), Text(match.command, style=TEAL))
    else:
        head = Text(UNKNOWN_ERROR, style=f"bold {MENU_FG}")
        raw = match.raw.splitlines()[:RAW_LINES] or [""]
        for n, line in enumerate(raw):
            cell = Text(cut(line, width - 6), style="dim", no_wrap=True)
            rows.add_row(Text("raw" if n == 0 else ""), cell)
        rows.add_row(Text("add"), Text(why.CONTRIBUTE, style="dim"))
    return Group(
        head,
        rows,
        Text(found.pattern, style="dim"),
    )


# -- the confirm ------------------------------------------------------------

DONE, LEFT = "done", "left"

#: The line of a confirm nobody answered in time.
TIMED_OUT = "confirm timed out — nothing was sent."

#: The rows of the block the confirm takes: the action list (12 rows since
#: v0.6, #149; 14 since v0.7, #154) and the result line it replaces. The
#: fields and the key line take `FIELD_ROWS` of them, the plan the rest; a
#: longer plan scrolls inside its rows (`↑↓`). The workspace plan of v0.6
#: and the v0.7 forms keep to the same block.
BLOCK_ROWS = 15
FIELD_ROWS = 6
PLAN_MORE = " · ↑↓ more"

#: The pinned line of a plan that names who it reaches (#154, v0.7).
PLAN_REACHES = "reaches  "


def plan_room(plan: gate.Plan) -> int:
    """The plan rows in view under the head line, and under the pinned
    `reaches` line when the plan has one."""
    return BLOCK_ROWS - FIELD_ROWS - 1 - (1 if plan.draft.reaches else 0)


#: An answer queue: the typed words, or `None` for a confirm that was left.
Answer = queue.Queue[list[str] | None]


@dataclass(frozen=True)
class PaneConfirm:
    """The typed confirm of the Radar pane, the one screen confirm
    `cli/gate.run_write` takes (#146). It runs in the write's worker: `show`
    opens the plan in the pane with a queue for the typed words, and the
    worker waits on that queue. No answer within `wait` seconds is
    `TIMED_OUT`: `forget` closes the pane's confirm, so words typed after it
    go nowhere, and nothing is sent.

    Only `cli/screens/radar.py` builds one (`test_run_items.py` holds it)."""

    show: Callable[[gate.Plan, Answer], None]
    forget: Callable[[Answer], None]
    wait: float

    def __call__(self, plan: gate.Plan) -> list[str] | None:
        answer: Answer = queue.Queue(maxsize=1)
        self.show(plan, answer)
        try:
            return answer.get(timeout=self.wait)
        except queue.Empty:
            self.forget(answer)
            raise gate.GateRefused(gate.REFUSED_CONFIRM, TIMED_OUT) from None


@dataclass
class Confirm:
    """One open confirm: the plan a person reads, and what they typed."""

    key_of: str
    plan: gate.Plan
    typed: list[str] = field(default_factory=list)
    at: int = 0
    wrong: bool = False
    #: The first plan row in view, when the plan is longer than its rows.
    top: int = 0

    def __post_init__(self) -> None:
        self.typed = ["" for _ in self.words]

    @property
    def words(self) -> tuple[str, ...]:
        """The workspace name, then `prod` on a `prod` workspace."""
        return gate.confirm_words(self.plan)

    def key(self, key: str, character: str | None) -> str:
        """One key. `DONE` when every field matched on `⏎`, `LEFT` on `esc`,
        else an empty string. Only `⏎` on an exact match moves on. `↑↓`
        scroll the plan."""
        if key == "escape":
            return LEFT
        if key in ("up", "down"):
            room = plan_room(self.plan)
            last = max(len(plan_rows(self.plan)) - room, 0)
            self.top = min(max(self.top + (1 if key == "down" else -1), 0), last)
            return ""
        if key == "enter":
            if self.typed[self.at] == self.words[self.at]:
                self.wrong = False
                if self.at + 1 == len(self.words):
                    return DONE
                self.at += 1
            else:
                self.wrong = True
            return ""
        if key == "backspace":
            self.typed[self.at] = self.typed[self.at][:-1]
        elif character and len(character) == 1 and character.isprintable():
            self.typed[self.at] = (self.typed[self.at] + character)[:80]
        self.wrong = False
        return ""


def _value(value: object) -> str:
    """One plan value on one row: the first line of a block, marked cut."""
    lines = str(value).splitlines() or [""]
    return lines[0] + (" …" if len(lines) > 1 else "")


def plan_rows(plan: gate.Plan) -> list[Text]:
    """The plan under its head line: the `does` line, each `⚠` warning, and
    a row each for what, before and after of each change."""
    rows = [Text.assemble(("does   ", "dim"), plan.draft.does)]
    for warning in plan.draft.warnings:
        rows.append(Text(f"{GLYPH_WARN} {warning}", style=WARN_AMBER))
    for change in plan.changes:
        rows.append(Text(str(change.what), style="dim"))
        rows.append(Text(f"  {_value(change.before)}"))
        rows.append(Text.assemble(("→ ", "dim"), _value(change.after)))
    return rows


def confirm_view(c: Confirm, width: int) -> RenderableType:
    """The plan above the fields, in exactly `BLOCK_ROWS` rows: the block it
    replaces, so nothing under or above it moves and the fields are never
    cut off. Values are cut to the row, never wrapped."""
    plan = c.plan
    stage = plan.target.stage
    room = plan_room(plan)
    rows = plan_rows(plan)
    head = PLAN_HEAD.format(stage=stage) + (PLAN_MORE if len(rows) > room else "")

    def line(text: Text) -> Text:
        text.no_wrap, text.overflow = True, "ellipsis"
        text.truncate(width, overflow="ellipsis")
        return text

    out: list[Text] = [
        Text(head, style=WARN_AMBER if stage == STAGE_PROD else "dim"),
    ]
    if plan.draft.reaches:
        # Pinned: the plan scrolls under it, and it never leaves the view.
        reaches = Text(PLAN_REACHES, style="dim")
        reaches.append(plan.draft.reaches, style=f"bold {MENU_FG}")
        out.append(line(reaches))
    shown = rows[c.top : c.top + room]
    out += [line(row) for row in shown]
    out += [Text() for _ in range(room - len(shown))]
    out.append(Text())
    for n in range(len(c.words)):
        out.append(line(Text(ASK_PROD if n else ASK_WORKSPACE, style="dim")))
        box = Text("› ", style=TEAL)
        if n < c.at:
            box.append(c.typed[n], style="dim")
            box.append(f"  {MATCHES}", style="dim")
        elif n == c.at:
            box.append(c.typed[n], style=f"bold {TEAL}")
            box.append("▌", style=TEAL)
            if c.wrong:
                box.append(f"  {NO_MATCH}", style=WARN_AMBER)
        out.append(line(box))
    # A workspace with one field keeps the rows of the second, blank.
    out += [Text(), Text()] * (2 - len(c.words))
    out.append(Text(CONFIRM_KEYS, style="dim"))
    return Group(*out)


def result_line(lines: Sequence[str], code: int) -> Text:
    """The last line a write said, in the colour of its end."""
    text = lines[-1] if lines else ""
    style = OK_GREEN if code == 0 else KPI_BAD
    return Text(text, style=style, no_wrap=True, overflow="ellipsis")
