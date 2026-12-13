"""The fictional fleet — an estate that belongs to nobody.

Four invented clients with workspaces, models, run items and reports, for the
screenshots, the demo and the design rounds. Every name here is made up, and
every account ends in `.invalid`, a domain that can never resolve. `acme` and
`beta` match `tests/fixtures`.

`FS_PROTOTYPE_FICTIONAL=1` makes the start screen count this fleet in place of
the operator's own clients, and the screen says so in words. Radar opens on
this fleet too, with no profile and no read (`cli/screens/fictional.py`), and
its scope line says `fictional`. The other screens of the menu still open on
the real clients. The variable keeps the name it had while the screens were a
prototype. Pure data (ADR 0001 §2): nothing here reads a tenant, a file or the
keychain.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

#: Set to `1` to show the fleet below. No other value turns it on.
FICTIONAL_ENV = "FS_PROTOTYPE_FICTIONAL"

OK, FAIL, WARN, OFF = "ok", "fail", "warn", "off"
#: Two more states for the run items (ADR 0004 §4): a run that has not ended,
#: and an item with no run history at all.
RUNNING, NEVER = "running", "never"

#: The five item types that run, as the tenant names them.
NOTEBOOK, PIPELINE, DATAFLOW = "Notebook", "DataPipeline", "Dataflow"
SPARK, COPY = "SparkJobDefinition", "CopyJob"
RUN_TYPES = (NOTEBOOK, PIPELINE, DATAFLOW, SPARK, COPY)


def wanted() -> bool:
    """Whether this run shows the fictional fleet.

    Only the value `1`. `0`, `false`, `no` and a space all mean off: a
    variable that reads as "off" must never swap an operator's numbers for
    invented ones.
    """
    return os.environ.get(FICTIONAL_ENV, "").strip() == "1"


@dataclass(frozen=True)
class Item:
    name: str
    type: str
    state: str = ""  # models and run items only
    when: str = ""  # last refresh, or last run
    took: str = ""
    runs: str = ""  # duration trend, oldest → newest
    next: str = ""
    owner: str = ""
    reports: int = 0
    failure: str = ""
    #: The owner is not the account of the client.
    owner_drift: bool = False

    @property
    def is_model(self) -> bool:
        return self.type == "SemanticModel"

    @property
    def is_run(self) -> bool:
        return self.type in RUN_TYPES


@dataclass(frozen=True)
class Workspace:
    name: str
    items: list[Item] = field(default_factory=list)

    @property
    def models(self) -> list[Item]:
        return [item for item in self.items if item.is_model]


@dataclass(frozen=True)
class Client:
    name: str
    account: str
    signed_in: bool
    expires: str
    watch: str
    read_only: bool
    workspaces: list[Workspace] = field(default_factory=list)

    @property
    def models(self) -> list[Item]:
        return [model for space in self.workspaces for model in space.models]


def _m(
    name: str,
    state: str,
    when: str,
    took: str,
    runs: str,
    nxt: str,
    owner: str,
    reports: int = 1,
    failure: str = "",
    drift: bool = False,
) -> Item:
    return Item(
        name,
        "SemanticModel",
        state,
        when,
        took,
        runs,
        nxt,
        owner,
        reports,
        failure,
        drift,
    )


def _r(
    kind: str,
    name: str,
    state: str,
    when: str,
    took: str,
    runs: str,
    nxt: str,
    owner: str,
    failure: str = "",
    drift: bool = False,
) -> Item:
    """One run item: a notebook, a pipeline, a dataflow, a Spark job, a copy job."""
    return Item(name, kind, state, when, took, runs, nxt, owner, 0, failure, drift)


# fmt: off
FLEET = [
    Client("acme", "operator@example.invalid", True, "in 52 min", "2 of 5", True, [
        Workspace("dev", [
            _m("Finance", OK, "06:02", "4m 12s", "▂▃▂▃▂▃▃", "12:00", "dana@acme", 2),
            Item("Finance", "Report"),
            _m("Sandbox", OFF, "—", "—", "", "schedule off", "dana@acme", 0),
            _r(NOTEBOOK, "Clean Ledger", OK, "05:40", "2m 05s", "▃▃▂▃▃▃▃", "11:40",
               "dana@acme"),
            _r(NOTEBOOK, "Scratch", NEVER, "—", "—", "", "no schedule", "dana@acme"),
        ]),
        Workspace("prod", [
            _m("Finance", OK, "06:05", "4m 40s", "▃▃▂▃▃▃▃", "12:00", "dana@acme", 3),
            _m("Inventory", FAIL, "07:30", "0m 51s", "▃▃▃▂▃▃▁", "08:30", "lee@acme",
               2, "Data source credentials expired (Sql)"),
            _m("Sales", OK, "07:10", "9m 03s", "▂▂▃▃▃▅▇", "13:00", "lee@acme", 4),
            _m("Sales Legacy", WARN, "yesterday", "12m 20s", "▃▃▃▃▃▃▃", "unknown",
               "—"),
            Item("Finance", "Report"),
            Item("Sales", "Report"),
            Item("Ops", "Dashboard"),
            _r(PIPELINE, "Nightly Load", FAIL, "02:10", "6m 48s", "▃▃▃▃▅▃▁",
               "tomorrow 02:00", "lee@acme",
               "Copy step failed: the source table was not found"),
            _r(DATAFLOW, "Customer Prep", OK, "05:15", "3m 20s", "▃▂▃▃▃▃▃", "11:15",
               "lee@acme"),
            _r(COPY, "CRM Copy", RUNNING, "07:42", "running", "▃▃▃▃▃▃", "09:42",
               "dana@acme"),
        ]),
    ]),
    Client("beta", "other.operator@example.invalid", False, "—", "linked", True, []),
    Client("globex", "ops@globex.invalid", True, "in 3 h", "3 of 3", False, [
        Workspace("Analytics", [
            _m("Churn", OK, "05:00", "2m 30s", "▃▃▃▃▂▃▃", "tomorrow 05:00",
               "kim@globex"),
            _m("Web Traffic", WARN, "06:45", "18m 02s", "▂▂▂▂▂▃█", "10:45",
               "kim@globex", 2, drift=True),
            _r(SPARK, "Sessionize", OK, "03:00", "14m 10s", "▃▃▃▃▃▅▃",
               "tomorrow 03:00", "kim@globex"),
            _r(NOTEBOOK, "Churn Features", FAIL, "04:30", "0m 38s", "▃▃▃▃▃▃▁",
               "tomorrow 04:30", "kim@globex",
               "Cell 7 stopped: division by zero"),
        ]),
        Workspace("Finance", [
            _m("GL", FAIL, "07:15", "1m 02s", "▃▂▃▃▃▃▁", "09:15", "raj@globex", 3,
               "Refresh timed out after 2 h (capacity throttled)"),
            _r(PIPELINE, "GL Close", OK, "06:50", "11m 30s", "▃▃▃▅▃▃▃", "18:50",
               "temp@globex", drift=True),
        ]),
        Workspace("HR", [
            _m("Headcount", OK, "04:00", "0m 44s", "▃▃▃▃▃▃▃", "tomorrow 04:00",
               "ana@globex"),
            _m("Payroll", OFF, "—", "—", "", "schedule off", "ana@globex", 0),
            _r(COPY, "HR Extract", NEVER, "—", "—", "", "tomorrow 01:00",
               "ana@globex"),
        ]),
    ]),
    Client("initech", "consult@initech.invalid", False, "expired", "2 of 9", True, [
        Workspace("BI Prod", [
            _m("Orders", OK, "06:30", "3m 10s", "▃▃▂▃▃▂▃", "12:30", "pat@initech", 2),
            _m("Returns", WARN, "02:00", "7m 55s", "▃▃▃▄▅▆▇", "14:00", "pat@initech"),
            _r(DATAFLOW, "Orders Prep", RUNNING, "07:55", "running", "▃▃▂▃▃▃",
               "13:55", "pat@initech"),
            _r(SPARK, "Returns Score", FAIL, "01:20", "22m 04s", "▃▃▃▅▇▇█",
               "tomorrow 01:20", "pat@initech",
               "Spark job ran out of memory (executor lost)"),
        ]),
        Workspace("Supply", [
            _m("Vendors", OK, "05:20", "1m 40s", "▃▃▃▃▃▃▃", "tomorrow 05:20",
               "sam@initech"),
            _m("Forecast", OFF, "—", "—", "", "schedule off", "sam@initech", 0),
            _r(COPY, "Vendor Feed", OK, "05:05", "1m 12s", "▃▃▃▃▃▃▃", "13:20",
               "old.admin@initech", drift=True),
            # A run item has no "off" state: the last run was good, and the
            # schedule is off.
            _r(PIPELINE, "Forecast Build", OK, "3 d ago", "8m 02s", "▃▃▃▃▃▃▃",
               "schedule off", "sam@initech"),
        ]),
    ]),
]
# fmt: on


# -- the v0.6 workspace card (#149) --------------------------------------
#
# What a deploy, a Git sync and a deployment pipeline would plan on the fleet
# above, for the workspace card of Radar. Pure data: nothing here was read,
# and the screen sends nothing on this fleet.


@dataclass(frozen=True)
class Step:
    """One item row of a workspace plan."""

    #: `create`, `update`, `skip` for a deploy or a pipeline; `added`,
    #: `modified`, `deleted` for a Git sync.
    action: str
    item: str
    #: `held` (the item keeps its id), `new`, or blank.
    held: str = ""
    #: The preflight finding, or blank when it passed.
    check: str = ""


@dataclass(frozen=True)
class SpaceWrites:
    """What the card knows of one workspace."""

    #: The stage mark (#145): `dev`, `test`, or blank. Blank is `prod`.
    mark: str = ""
    #: The local repo, or blank when no repo is linked.
    repo: str = ""
    head: str = "aaaaaaa"
    pushed: bool = True
    #: The Git branch the workspace is linked to, or blank.
    branch: str = ""
    #: The deployment pipeline, and the stage it deploys from (blank: the
    #: workspace is the first stage).
    pipeline: str = ""
    source: str = ""
    last_deploy: str = "never by fs"
    deploy: tuple[Step, ...] = ()
    #: Portal changes after the last `fs` deploy: (item, who, when).
    portal: tuple[tuple[str, str, str], ...] = ()
    #: Item folders with changes in the working tree.
    dirty: tuple[str, ...] = ()
    commit: tuple[Step, ...] = ()
    update: tuple[Step, ...] = ()
    #: An item changed on both sides: Update from Git refuses.
    conflict: str = ""
    moves: tuple[Step, ...] = ()


# fmt: off
WRITES = {
    # Prod, unmarked: two fields, a HEAD not pushed, a plan that scrolls, and
    # a Git conflict on update.
    ("globex", "Finance"): SpaceWrites(
        repo="globex-bi", pushed=False, branch="main", pipeline="Globex Release",
        source="Analytics", last_deploy="2 d ago · fs · aaaaaaa",
        deploy=(
            Step("update", "GL", "held"),
            Step("update", "GL Budget", "held"),
            Step("update", "GL Forecast", "held"),
            Step("skip", "GL Legacy", "held"),
            Step("update", "GL Overview", "held"),
            Step("update", "GL Detail", "held"),
            Step("create", "GL Margin", "new"),
            Step("update", "GL Close", "held"),
            Step("update", "GL Prep", "held"),
            Step("skip", "GL Copy", "held"),
            Step("create", "GL Checks", "new"),
        ),
        commit=(Step("modified", "GL Overview"), Step("modified", "GL Close")),
        update=(Step("modified", "GL"),),
        conflict="GL",
        moves=(
            Step("update", "Churn", "held"),
            Step("update", "Web Traffic", "held"),
            Step("create", "Churn Board", "new"),
            Step("skip", "Sessionize", "held"),
        ),
    ),
    # Test: a portal change the screen never takes over.
    ("globex", "Analytics"): SpaceWrites(
        mark="test", repo="globex-bi", branch="main", pipeline="Globex Release",
        last_deploy="5 d ago · fs · aaaaaaa",
        deploy=(
            Step("update", "Churn", "held"),
            Step("update", "Web Traffic", "held"),
        ),
        portal=(("Churn", "kim@globex", "3 h ago"),),
        commit=(Step("modified", "Web Traffic"),),
        update=(
            Step("modified", "Sessionize"),
            Step("added", "Churn Board"),
            Step("deleted", "Churn Draft"),
        ),
    ),
    # Dev: a preflight failure and local changes; no Git link, no pipeline.
    ("globex", "HR"): SpaceWrites(
        mark="dev", repo="globex-bi",
        deploy=(
            Step("update", "Headcount", "held", "dynamic source"),
            Step("update", "Payroll", "held"),
        ),
        dirty=("Payroll.SemanticModel",),
    ),
    # acme is read-only: the gate refuses before any plan.
    ("acme", "prod"): SpaceWrites(
        repo="acme-bi", branch="main", deploy=(Step("update", "Sales", "held"),),
    ),
}
# fmt: on


def writes_of(client: str, workspace: str) -> SpaceWrites:
    """What the card knows of a workspace; empty when nothing."""
    return WRITES.get((client, workspace), SpaceWrites())


def models() -> list[Item]:
    """Every model of the fleet, in the order the clients list them."""
    return [model for client in FLEET for model in client.models]


def items() -> list[Item]:
    """Every model and run item of the fleet: what Radar lists."""
    return [
        item
        for client in FLEET
        for space in client.workspaces
        for item in space.items
        if item.is_model or item.is_run
    ]


def workspaces() -> int:
    return sum(len(client.workspaces) for client in FLEET)


def failed() -> int:
    """How many models and run items failed their last run. Only a failure
    is not healthy."""
    return sum(1 for item in items() if item.state == FAIL)


def known() -> int:
    """How many models and run items have a known outcome (not `⚠`, not
    running, not never run): the healthy share is over these."""
    return sum(1 for item in items() if item.state not in {WARN, RUNNING, NEVER})
