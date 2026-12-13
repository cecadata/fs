"""`fs show` without the command: the Radar pane as an object (#103).

Pure logic (ADR 0001 §2): nothing here reads a tenant, a file or a terminal.
`cli/show.py` loads the workspace as Radar does and prints; this module
picks the item and decides what the object holds.

**One function, two renderers.** The fact rows of an item are
`radar.item_detail`, the builder the Radar pane draws. `fs show` adds the
place of the item and its findings around them, and changes no row.

**The row order is frozen** (ADR 0003 §4, amended 2026-10-14): a model has the
eight rows of `board.MODEL_LABELS`, a run item the six of `board.RUN_LABELS`.
A new row is appended under the last one. Nothing above it moves.

**A finding** is what makes `fs show` exit `1`: the newest run failed, or the
owner is not the account of the client (owner drift). An unknown is not a
finding (ADR 0001 §6). A model with no recent run is not one either: the only
rule of age is `fs blip --stale <days>`, a number the person types.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from rich.text import Text

from fabricsensei.cli.render import short_actor
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_RUNNING,
    GLYPH_WARN,
    NONE_DASH,
    duration,
)
from fabricsensei.core import contract, radar
from fabricsensei.core.board import (
    LABEL_OWNER,
    LABEL_STATE,
    OWNER_DRIFT,
    ItemDetail,
    fold,
)
from fabricsensei.core.redact import redact_text
from fabricsensei.core.refresh import STATE_UNKNOWN

#: The `--json` version of `fs show`: the one number of every payload (#104).
SCHEMA_VERSION = contract.SCHEMA_VERSION

#: The findings of one item, in the words of `--json`.
FINDING_FAILED = "failed"
FINDING_OWNER_DRIFT = "owner drift"

#: Where the rows came from.
SOURCE_SNAPSHOT = "snapshot"
SOURCE_TENANT = "tenant"
SOURCE_FICTIONAL = "fictional"

#: The rows of a workspace (`fs show <client>/<workspace>`), in this order.
#: `stage` and `items` are the two rows of the workspace card of the v0.6
#: lock (#149) that fs can fill from what it holds today. The rest of that
#: card needs reads of v0.6 and later.
LABEL_STAGE = "stage"
LABEL_ITEMS = "items"
LABEL_FAILED = "failed"
LABEL_REPORTS = "reports"
LABEL_CHECKED = "checked"
WORKSPACE_LABELS: tuple[str, ...] = (
    LABEL_STAGE,
    LABEL_ITEMS,
    LABEL_FAILED,
    LABEL_REPORTS,
    LABEL_CHECKED,
)

#: The `items` row: one number over models and run items (the lock of #140).
ITEMS_LINE = "{count} items · {healthy} healthy"


#: Why the state row reads `⚠ unknown` (dogfood gap 13): the print says it
#: under the rows, so `⚠ unknown` is never a word with no reason.
UNKNOWN_MODEL = "the refresh history of this model could not be read"
UNKNOWN_RUN = "the run history of this item could not be read"
UNKNOWN_TAIL = " · --fresh reads the tenant"


def unknown_reason(model: radar.Model) -> str:
    """The reason line of an item whose state row is `⚠ unknown`: its
    history did not read. Empty for every other item."""
    if model.row.state_read and model.health is not None:
        return ""
    return (UNKNOWN_RUN if model.is_run else UNKNOWN_MODEL) + UNKNOWN_TAIL


def findings(model: radar.Model) -> list[str]:
    """What is wrong with this item, in the words of `--json`."""
    found = []
    if model.failed:
        found.append(FINDING_FAILED)
    if model.owner_drift:
        found.append(FINDING_OWNER_DRIFT)
    return found


def candidates(
    items: Sequence[radar.Model], name: str, kind: str | None = None
) -> list[radar.Model]:
    """The items of one workspace that `name` names, without case, of the
    type word `kind` when one is given. More than one is an ambiguity."""
    return [
        model
        for model in items
        if fold(model.row.name) == fold(name)
        and (kind is None or model.type_word == kind)
    ]


def public_lines(detail: ItemDetail) -> list[tuple[str, Text]]:
    """The pane's rows as `fs show` prints them. One row differs: the owner is
    a handle, the part before `@`, as on the owner-drift row of the pane, and
    redacted (`core.redact`). A print and a JSON object travel further than a
    screen, so no full UPN leaves this way."""
    out = []
    for label, value in detail.lines:
        if label == LABEL_OWNER and "@" in value.plain:
            handle = value.plain
            if not handle.startswith(OWNER_DRIFT):
                handle = short_actor(handle)
            value = Text(redact_text(handle))
        out.append((label, value))
    return out


#: The glyphs a pane row can start with. `--json` drops them (#87).
GLYPHS = (GLYPH_PASS, GLYPH_FAIL, GLYPH_WARN, GLYPH_OFF, GLYPH_RUNNING)

#: The blocks of a runs sparkline: a picture, never a value.
SPARK = frozenset("▁▂▃▄▅▆▇█")


def state_word(model: radar.Model) -> str:
    """The state of one item in the words of `fs blip`
    (`rows[].refresh.state`): `ok`, `failed`, `running`, `disabled`,
    `unknown` or `no_runs`. A history that was not read is `unknown`."""
    health = model.health
    if not model.row.state_read or health is None:
        return STATE_UNKNOWN
    return health.state


def plain_value(label: str, value: Any, model: radar.Model | None = None) -> Any:
    """One row as `--json` gives it (#87): no glyph, no sparkline, and the
    state in the words of `fs blip`. The em dash, "nothing to show", is
    `null`. The print and the pane keep their own text."""
    text = getattr(value, "plain", str(value))
    if model is not None and label == LABEL_STATE:
        # The pane's first word (`⚠ never`, `○ schedule off`) → blip's word.
        return " · ".join([state_word(model), *text.split(" · ")[1:]])
    health = model.health if model is not None else None
    if text and set(text) <= SPARK and health is not None:
        return ", ".join(duration(seconds) for seconds in health.durations)
    for glyph in GLYPHS:
        if text.startswith(f"{glyph} "):
            text = text[len(glyph) + 1 :]
            break
    return None if text == NONE_DASH else text


def _lines(
    rows: Sequence[tuple[str, Any]], model: radar.Model | None = None
) -> list[dict[str, Any]]:
    return [
        {"label": label, "value": plain_value(label, value, model)}
        for label, value in rows
    ]


def item_payload(
    model: radar.Model,
    detail: ItemDetail,
    *,
    source: str,
    checked: datetime | None,
    note: str = "",
) -> dict[str, Any]:
    """The `--json` object of one item: the pane's own `to_dict`, its place,
    its type word, its Radar state and its findings.

    No `url`: an agent has `workspace_id` and `item_id`, as in `fs blip`. The
    lines are `public_lines`: the owner is a handle."""
    pane = detail.to_dict()
    del pane["url"]
    pane["lines"] = _lines(public_lines(detail), model)
    # The words of `fs blip`, never `null` (#87).
    pane["state"] = state_word(model)
    return {
        "schema_version": SCHEMA_VERSION,
        "profile": model.client,
        "workspace_id": model.row.workspace_id,
        "item_id": model.row.item_id,
        "kind": model.type_word,
        "radar_state": model.state,
        "findings": findings(model),
        "source": source,
        "checked": checked.isoformat() if checked is not None else None,
        "note": note or None,
        **pane,
    }


def workspace_rows(space: radar.Space, stage: str) -> list[tuple[str, str]]:
    """The rows of one workspace, `WORKSPACE_LABELS` in that order.

    `healthy` is `radar.healthy`, the number of the Radar frame and the start
    screen: only a failed item is not healthy.
    """
    items = space.items
    checked = NONE_DASH
    if space.checked is not None:
        checked = space.checked.astimezone().strftime("%Y-%m-%d %H:%M")
    count = ITEMS_LINE.format(count=len(items), healthy=radar.healthy(items))
    return [
        (LABEL_STAGE, stage or NONE_DASH),
        (LABEL_ITEMS, count),
        (LABEL_FAILED, str(radar.failed(items))),
        (LABEL_REPORTS, str(space.reports)),
        (LABEL_CHECKED, checked),
    ]


def item_lines(space: radar.Space) -> list[str]:
    """One line for each item of a workspace, failed first as Radar orders
    the table: `<glyph> <name> · <kind>`, then its findings."""
    out = []
    for model in radar.Estate().default_order(space.items):
        line = f"{model.glyph} {model.row.name} · {model.type_word}"
        found = findings(model)
        out.append(f"{line} · {', '.join(found)}" if found else line)
    return out


def workspace_payload(
    client: str,
    space: radar.Space,
    stage: str,
    *,
    source: str,
    note: str = "",
) -> dict[str, Any]:
    """The `--json` object of one workspace: its rows, and each item with its
    Radar state and findings, failed first as Radar orders them."""
    ordered = radar.Estate().default_order(space.items)
    return {
        "schema_version": SCHEMA_VERSION,
        "profile": client,
        "workspace": space.name,
        "workspace_id": space.id,
        "source": source,
        "checked": space.checked.isoformat() if space.checked else None,
        "note": note or None,
        "lines": _lines(workspace_rows(space, stage)),
        "items": [
            {
                "name": model.row.name,
                "type": model.row.type,
                "kind": model.type_word,
                "radar_state": model.state,
                "findings": findings(model),
            }
            for model in ordered
        ],
    }
