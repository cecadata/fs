"""Radar's estate — what `fs radar` shows, without the screen (ADR 0003 §4).

Pure logic (ADR 0001 §2): nothing here reads a tenant, a file or a terminal.
`cli/screens/radar.py` loads the workspaces and draws; this module decides what
is in scope, what counts, and in which order the models come.

**The scopes come from local config, never from a read.** All clients, each
client, each watched workspace: the list is fixed for the session, so the scope
list under the mini frame never grows or shrinks while the operator reads it
(ADR 0003 §2, "nothing moves"). A workspace nobody has checked yet is still a
scope, with no models in it.

**"Healthy" is "did not fail"** (ADR 0003 §3). An unknown model is not a failed
one, so an all-unknown client reads 100%: an unknown is not a finding.

**An item is a semantic model or a run item** (ADR 0003 §4). A workspace keeps
the two apart (`Space.models`, `Space.runs`), because a check reads them from
two APIs. The table, the counts and "healthy" take them as one list
(`Space.items`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_RUNNING,
    GLYPH_WARN,
    NONE_DASH,
)
from fabricsensei.core.board import (
    TYPE_SEMANTIC_MODEL,
    ItemDetail,
    ItemRow,
    build_model_detail,
    build_run_detail,
    fold,
)
from fabricsensei.core.fleet import owner_drifted
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_NO_RUNS,
    STATE_OK,
    STATE_RUNNING,
    RefreshHealth,
)
from fabricsensei.core.runs import MODEL_WORD, TYPE_WORDS, is_run_item

#: An item's state on Radar. `warn` covers every way the answer is missing: a
#: history that would not read, one that is empty, a word this version cannot
#: map. All of them are `⚠`, never `✓` (ADR 0001 §6). `never` is a run item
#: whose job history was read and holds no run: an answer, and never `✓`.
OK, FAIL, WARN, OFF, RUNNING = "ok", "fail", "warn", "off", "running"
NEVER = "never"

#: No new glyph for a run item (ADR 0003 §4): `never` takes the glyph of `off`.
GLYPH = {
    OK: GLYPH_PASS,
    FAIL: GLYPH_FAIL,
    WARN: GLYPH_WARN,
    OFF: GLYPH_OFF,
    RUNNING: GLYPH_RUNNING,
    NEVER: GLYPH_OFF,
}

#: Attention order: what failed first, what nobody knows next, what is fine
#: last. The table's default order (ADR 0003 §4).
RANK = {FAIL: 0, WARN: 1, RUNNING: 2, OFF: 3, NEVER: 3, OK: 4}

#: The word of the table's `type` column, for each item type Radar lists. The
#: words are the ones of `core.runs`: Blip prints the same six.
TYPE_WORD = {
    fold(TYPE_SEMANTIC_MODEL): MODEL_WORD,
    **{fold(kind): word for kind, word in TYPE_WORDS.items()},
}

_FROM_REFRESH = {
    STATE_OK: OK,
    STATE_FAILED: FAIL,
    STATE_DISABLED: OFF,
    STATE_RUNNING: RUNNING,
}

#: How a workspace's last load ended. `uncached` is "never checked on this
#: machine", which is not the same as a workspace that would not answer.
LOADED, UNCACHED, UNREADABLE = "loaded", "uncached", "unreadable"

#: A scope is (client index, workspace index); `None` widens it.
Scope = tuple[int | None, int | None]
ALL: Scope = (None, None)


@dataclass(frozen=True)
class Model:
    """One item of the table, where it lives, and what its history said.

    A semantic model, or a run item (`is_run`). The health of a run item is
    its job history (`core.runs.summarize_runs`), in the type a model has.
    """

    client: str
    row: ItemRow
    health: RefreshHealth | None = None
    #: Every report that reads this model. `None` is a join that could not be
    #: read, which the pane says as `⚠ unknown` — never as "none".
    reports: tuple[ItemRow, ...] | None = None
    #: The account that is expected to own the item: the account of the client.
    expected_owner: str = ""

    @property
    def is_run(self) -> bool:
        return is_run_item(self.row.type)

    @property
    def type_word(self) -> str:
        """The item type as the table's `type` column says it."""
        return TYPE_WORD.get(fold(self.row.type), "item")

    @property
    def state(self) -> str:
        if not self.row.state_read or self.health is None:
            return WARN
        if self.health.latest is None:
            # Only a run item has this state: a model with no run is `⚠`.
            return NEVER if self.health.state == STATE_NO_RUNS else WARN
        return _FROM_REFRESH.get(self.health.state, WARN)

    @property
    def owner_drift(self) -> bool | None:
        """Whether the owner is not the account of the client. `None` when
        the tenant did not say who owns the item."""
        return owner_drifted(self.row.owner, self.expected_owner)

    @property
    def glyph(self) -> str:
        return GLYPH[self.state]

    @property
    def failed(self) -> bool:
        return self.state == FAIL

    @property
    def key(self) -> str:
        """One stable id per row, so the cursor survives a re-fill."""
        return f"{self.client}/{self.row.workspace_id}/{self.row.item_id}"

    @property
    def ended_utc(self) -> datetime | None:
        return self.health.when if self.health is not None else None


def item_detail(
    model: Model,
    schedule: Sequence[Mapping[str, Any]] | None,
    now: datetime,
    *,
    shorten: Callable[[str], str] | None = None,
) -> ItemDetail:
    """The fact rows of one item: what the Radar pane draws and what
    `fs show` prints (#103). The one builder of both, so they cannot differ.

    A model has the eight rows of `board.MODEL_LABELS`, a run item the six of
    `board.RUN_LABELS` (ADR 0003 §4). `schedule` is `None` when it was not
    read. `shorten` cuts a URL and an id out of the failure text of a run
    item: the caller hands in `fabric.client.short_failure` (ADR 0001 §2).
    """
    drift = bool(model.owner_drift)
    if model.is_run:
        return build_run_detail(
            model.row,
            model.health,
            schedule,
            now,
            owner_drift=drift,
            shorten=shorten,
        )
    return build_model_detail(
        model.row,
        model.health,
        schedule,
        model.reports,
        now,
        owner_drift=drift,
    )


@dataclass(frozen=True)
class Space:
    """One watched workspace and what its last load brought back."""

    name: str
    id: str
    models: tuple[Model, ...] = ()
    reports: int = 0
    status: str = UNCACHED
    #: When the tenant answered the read this is built on.
    checked: datetime | None = None
    error: str = ""
    #: Models with no refresh-history snapshot on this machine yet. A run item
    #: is never counted, so it never makes an open a live read.
    unseen: int = 0
    #: The run items: notebooks, pipelines, Dataflows Gen2, Spark job
    #: definitions and copy jobs.
    runs: tuple[Model, ...] = ()

    @property
    def items(self) -> tuple[Model, ...]:
        """Every item of the table: the models, then the run items."""
        return self.models + self.runs

    @property
    def needs_read(self) -> bool:
        """Whether this machine has never seen part of this workspace.

        What was never read has no snapshot to paint, so opening a screen reads
        it from the tenant. Everything else waits for the next check.
        """
        return self.status == UNCACHED or self.unseen > 0


@dataclass(frozen=True)
class Client:
    """One profile: its account and its watched workspaces, in config order."""

    name: str
    account: str = ""
    read_only: bool = True
    spaces: tuple[Space, ...] = ()

    @property
    def models(self) -> list[Model]:
        return [model for space in self.spaces for model in space.models]

    @property
    def items(self) -> list[Model]:
        return [item for space in self.spaces for item in space.items]


@dataclass(frozen=True)
class Facts:
    """What the mini frame says about one scope."""

    title: str
    sub: str
    items: list[Model] = field(default_factory=list)
    kpis: list[tuple[str, str]] = field(default_factory=list)


def spaced(word: str) -> str:
    """`acme-corp` → `A C M E   C O R P`: the frame's title lettering."""
    return "   ".join(" ".join(part.upper()) for part in word.split("-"))


def failed(items: Sequence[Model]) -> int:
    """How many models and run items failed their last run."""
    return sum(1 for item in items if item.failed)


def healthy_percent(total: int, bad: int) -> str:
    """The healthy share of `total` as a percent, or the dash for nothing.

    The one place the number is made: Radar, Blip and the start screen all call
    it. A rounded number must not say more than the count does, so one failure
    never reads `100%` (the cap is 99) and one healthy model never reads `0%`
    (the floor is 1).
    """
    if total <= 0:
        return NONE_DASH
    # A count from outside is held in range, so the answer is `0%` to `100%`.
    bad = min(max(bad, 0), total)
    good = total - bad
    share = round(100 * good / total)
    if bad > 0:
        share = min(share, 99)
    if good > 0:
        share = max(share, 1)
    return f"{share}%"


#: The states that say nothing about health: not read (`⚠`), a run with no
#: outcome yet, and no run at all. Blip counts them the same way.
NOT_KNOWN = frozenset({WARN, RUNNING, NEVER})


def known(items: Sequence[Model]) -> int:
    """How many models and run items have a known outcome: the healthy share
    and the meter are over these."""
    return sum(1 for item in items if item.state not in NOT_KNOWN)


def unknown(items: Sequence[Model]) -> int:
    """How many models and run items have no known outcome."""
    return len(items) - known(items)


def healthy(items: Sequence[Model]) -> str:
    """The healthy share as a percent, or the dash when nothing is known.

    One number over models and run items (ADR 0003 §4): only a failed item is
    not healthy. The share is over the items with a known state: an item
    whose state could not be read is no evidence of health, so nine unknown
    items read `—`, never `100%`.
    """
    return healthy_percent(known(items), failed(items))


def failed_share(items: Sequence[Model]) -> float:
    """The failed share, 0–1, for the meter under the frame: over the items
    with a known outcome, as the healthy share is."""
    count = known(items)
    return min(failed(items) / count, 1.0) if count else 0.0


def build_space(
    name: str,
    workspace_id: str,
    client: str,
    rows: Sequence[ItemRow],
    health: dict[str, RefreshHealth],
    *,
    reports_read: bool,
    checked: datetime | None,
    unseen: int = 0,
    expected_owner: str = "",
) -> Space:
    """One loaded workspace: its models, each with its health and reports,
    and its run items, each with its job history.

    The report join is the tenant's own `datasetId`, never a name match: two
    reports called `Sales` over two different models are two different facts.
    """
    reports = [row for row in rows if row.is_report]
    models = tuple(
        Model(
            client=client,
            row=row,
            health=health.get(row.item_id),
            reports=(
                tuple(r for r in reports if r.dataset_id == row.item_id)
                if reports_read
                else None
            ),
            expected_owner=expected_owner,
        )
        for row in rows
        if row.is_model
    )
    runs = tuple(
        Model(
            client=client,
            row=row,
            health=health.get(row.item_id),
            reports=(),
            expected_owner=expected_owner,
        )
        for row in rows
        if is_run_item(row.type)
    )
    return Space(
        name=name,
        id=workspace_id,
        models=models,
        reports=len(reports),
        status=LOADED,
        checked=checked,
        unseen=unseen,
        runs=runs,
    )


@dataclass(frozen=True)
class Estate:
    """Every client on Radar, in the order the scope list draws them."""

    clients: tuple[Client, ...] = ()

    @property
    def models(self) -> list[Model]:
        return [model for client in self.clients for model in client.models]

    @property
    def items(self) -> list[Model]:
        """Every model and run item, in the order the clients list them."""
        return [item for client in self.clients for item in client.items]

    @property
    def workspaces(self) -> int:
        return sum(len(client.spaces) for client in self.clients)

    def scopes(self) -> list[Scope]:
        """All clients, then each client followed by its workspaces."""
        out: list[Scope] = [ALL]
        for ci, client in enumerate(self.clients):
            out.append((ci, None))
            out += [(ci, wi) for wi in range(len(client.spaces))]
        return out

    def with_space(self, ci: int, wi: int, space: Space) -> Estate:
        """This estate with one workspace replaced, the rest as they were."""
        client = self.clients[ci]
        spaces = client.spaces[:wi] + (space,) + client.spaces[wi + 1 :]
        clients = list(self.clients)
        clients[ci] = replace(client, spaces=spaces)
        return Estate(tuple(clients))

    def with_health(self, key: str, health: RefreshHealth | None) -> Estate:
        """This estate with one item's history replaced, the rest as they were.

        `None` is a history that would not read: the row turns `⚠`, never `✓`.
        """
        for ci, client in enumerate(self.clients):
            for wi, space in enumerate(client.spaces):
                for part in ("models", "runs"):
                    held: tuple[Model, ...] = getattr(space, part)
                    for mi, model in enumerate(held):
                        if model.key != key:
                            continue
                        row = replace(
                            model.row,
                            state_read=health is not None,
                            state=health.state if health and health.latest else None,
                        )
                        fresh = replace(model, row=row, health=health)
                        swapped = held[:mi] + (fresh,) + held[mi + 1 :]
                        return self.with_space(
                            ci, wi, replace(space, **{part: swapped})
                        )
        return self

    def space(self, scope: Scope) -> Space | None:
        ci, wi = scope
        if ci is None or wi is None:
            return None
        return self.clients[ci].spaces[wi]

    def items_in(self, scope: Scope) -> list[Model]:
        """The models and the run items of one scope, as one list."""
        ci, wi = scope
        if ci is None:
            return self.items
        client = self.clients[ci]
        if wi is None:
            return client.items
        return list(client.spaces[wi].items)

    def facts(self, scope: Scope) -> Facts:
        """The title, the line under it, and the numbers, for one scope.

        `N items · X% healthy` is one number over models and run items
        (ADR 0003 §4).
        """
        ci, wi = scope
        items = self.items_in(scope)
        if ci is None:
            return Facts(
                "R A D A R",
                "every client",
                items,
                [
                    (str(len(self.clients)), "clients"),
                    (str(self.workspaces), "workspaces"),
                    (str(len(items)), "items"),
                    (healthy(items), "healthy"),
                ],
            )
        client = self.clients[ci]
        if wi is None:
            return Facts(
                spaced(client.name),
                "every workspace",
                items,
                [
                    (str(len(client.spaces)), "workspaces"),
                    (str(len(items)), "items"),
                    (healthy(items), "healthy"),
                ],
            )
        space = client.spaces[wi]
        return Facts(
            spaced(client.name),
            space.name,
            items,
            [
                (str(len(items)), "items"),
                (str(space.reports), "reports"),
                (healthy(items), "healthy"),
            ],
        )

    def default_order(self, items: Sequence[Model]) -> list[Model]:
        """What failed first, then client, workspace and item name."""
        order = {client.name: n for n, client in enumerate(self.clients)}
        return sorted(
            items,
            key=lambda m: (
                RANK[m.state],
                order.get(m.client, len(order)),
                fold(m.row.workspace),
                fold(m.row.name),
            ),
        )

    def find(self, client: str, workspace: str = "") -> Scope:
        """The scope a `client[/workspace]` argument names.

        An item in the argument narrows no further: the screen puts the cursor
        on its row. Names compare folded, as the board does.
        """
        for ci, c in enumerate(self.clients):
            if fold(c.name) != fold(client):
                continue
            if not workspace:
                return (ci, None)
            for wi, space in enumerate(c.spaces):
                if fold(space.name) == fold(workspace):
                    return (ci, wi)
            return (ci, None)
        return ALL
