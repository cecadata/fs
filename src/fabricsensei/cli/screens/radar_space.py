"""The v0.6 Radar screen, as locked on #149 (2026-10-14).

ADR 0003 §4, amended 2026-10-15. This module holds what the pane draws for
the v0.6 writes; `radar.py` wires it in. It never sends: every write goes
through `cli/gate.run_write` (or `cli/deploy.confirm_deploy`, which calls
it), in a worker of `radar.py`, with `radar_writes.PaneConfirm`.

**Two more item rows.** Under the four rows of #146: `Change parameters`
(a model) and `Rebind a report` (a model with a report). A row with nothing to
do stays in place, dim, with its reason (`models only`, `no report`).

**The workspace card.** `⏎` on a workspace in the scope list puts the card
in the pane: eight fact rows where an item has its facts (`stage` · `items` ·
`local` · `HEAD` · `git` · `pipeline` · `deployed` · `params`), then six
action rows (`Deploy from local` · `Commit to Git` · `Update from Git` ·
`Run pipeline` · `Copy link` · `Back`). The card reads no tenant: `git` and
`pipeline` say so until a plan reads them.

**The plan in the pane.** It takes the place of the action list, under the
facts, in the rows of the block it replaces. The `⚠` rows lead a 9-row box,
the item rows scroll under them with `↑↓`, and the fields of the v0.5 confirm
sit under the box: nothing else moves. A preflight failure, local changes or
a Git conflict refuses the plan: no field to type shows. The pane shows the
preflight glyph only; `fs deploy --plan` prints the words.

**Portal changes** are never taken over here: the `⚠` row names
`fs deploy --plan <scope> --take-over-portal-changes`, a typed shell flag the
plan digest binds (#113 decision 3).

**Rebind.** The person picks the model from a list (`↑↓`, `⏎`) before any
plan. There is never a default model.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.text import Text

from fabricsensei.cli import pipeline as cli_pipeline
from fabricsensei.cli.screens import radar_writes as writes
from fabricsensei.cli.screens.brand import cut, pill
from fabricsensei.cli.status import ago
from fabricsensei.cli.tokens import (
    FAIL_RED,
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    NONE_DASH,
    OK_GREEN,
    TEAL,
    WARN_AMBER,
)
from fabricsensei.core import board, demo, gate, radar
from fabricsensei.core.deploy import params as params_core
from fabricsensei.core.deploy import plan as plan_words
from fabricsensei.core.deploy import preflight
from fabricsensei.core.deploy.git import GitState, read_git_state
from fabricsensei.core.deploy.plan import ACTION_CREATE, ACTION_SKIP, DeployPlan
from fabricsensei.core.profiles import STAGE_PROD, Profile
from fabricsensei.core.writes import deploy as deploy_write
from fabricsensei.core.writes.stage_deploy import StageDeploy

IDLE = writes.IDLE
Row = writes.Row

# -- the two item rows --------------------------------------------------------

PARAMS, REBIND = "params", "rebind"
LABEL_PARAMS = "Change parameters"
LABEL_REBIND = "Rebind a report"
MODELS_ONLY = "models only"
NO_REPORT = "no report"
#: The reports of a model could not be read: never said as "none".
REPORTS_UNKNOWN = "reports unknown"


def first_report(model: radar.Model) -> board.ItemRow | None:
    """The report `Rebind a report` rebinds: the first by name."""
    if model.is_run or not model.reports:
        return None
    return sorted(model.reports, key=lambda r: board.fold(r.name))[0]


def item_rows(model: radar.Model) -> list[Row]:
    """(label, command, kind) of the two v0.6 item rows (#149), in place for
    every item. A row with nothing to do has the kind `IDLE` and its reason."""
    scope = writes.scope(model)
    if model.is_run:
        return [(LABEL_PARAMS, MODELS_ONLY, IDLE), (LABEL_REBIND, NO_REPORT, IDLE)]
    params = (LABEL_PARAMS, f"fs params {scope}", PARAMS)
    report = first_report(model)
    if model.reports is None:
        rebind = (LABEL_REBIND, REPORTS_UNKNOWN, IDLE)
    elif report is None:
        rebind = (LABEL_REBIND, NO_REPORT, IDLE)
    else:
        rebind = (LABEL_REBIND, f"fs rebind {model.client}/{report.name}", REBIND)
    return [params, rebind]


# -- the model picker of a rebind ---------------------------------------------

PICKED, LEFT = "picked", writes.LEFT
PICK_HEAD = "pick the model · {report}"
NO_CHOICE = "no other model of {client} in Radar"
PICK_KEYS = "↑↓ pick a model · ⏎ plans the rebind · esc leaves"


def choices_for(estate: radar.Estate, model: radar.Model) -> tuple[radar.Model, ...]:
    """The models a report of `model` can be rebound to: every other model of
    the same client that Radar shows, by workspace then name. Never a model of
    another client: a rebind never reaches another tenant."""
    found = [
        m
        for m in estate.models
        if m.client == model.client and m.key != model.key and not m.is_run
    ]
    found.sort(key=lambda m: (board.fold(m.row.workspace), board.fold(m.row.name)))
    return tuple(found)


@dataclass
class Picker:
    """An open model picker: the report, the models, the cursor. No row is
    picked until `⏎`."""

    key_of: str
    client: str
    report: board.ItemRow
    choices: tuple[radar.Model, ...]
    #: The row picked with `↑↓`. `None` until then: the picker opens with
    #: no row chosen, and `⏎` does nothing, so there is never a default.
    at: int | None = None
    top: int = 0

    def key(self, key: str) -> str:
        """`PICKED` on `⏎` with a row chosen, `LEFT` on `esc`."""
        if key == "escape":
            return LEFT
        if key == "enter":
            return PICKED if self.chosen is not None else ""
        if key in ("up", "down") and self.choices:
            if self.at is None:
                self.at = 0
            else:
                step = 1 if key == "down" else -1
                self.at = min(max(self.at + step, 0), len(self.choices) - 1)
            room = writes.BLOCK_ROWS - 1
            if self.at < self.top:
                self.top = self.at
            elif self.at >= self.top + room:
                self.top = self.at - room + 1
        return ""

    @property
    def chosen(self) -> radar.Model | None:
        if self.at is None or not self.choices:
            return None
        return self.choices[self.at]


def picker_view(p: Picker, width: int) -> RenderableType:
    """The models in the rows of the action list and its result line, then
    the key line. A longer list scrolls inside them."""
    room = writes.BLOCK_ROWS - 1
    out: list[Text] = []
    if not p.choices:
        out.append(Text(NO_CHOICE.format(client=p.client), style="dim"))
    for n, m in enumerate(p.choices[p.top : p.top + room], start=p.top):
        label = cut(f"{m.row.name} · {m.row.workspace}", max(width - 4, 4))
        out.append(pill(label, n == p.at))
    out += [Text() for _ in range(room - len(out))]
    out.append(Text(PICK_KEYS, style="dim", no_wrap=True, overflow="ellipsis"))
    return Group(*out)


# -- the workspace card -------------------------------------------------------

DEPLOY, COMMIT, UPDATE, PIPELINE = "deploy", "commit", "update", "pipeline"
SPACE_WRITES = frozenset({DEPLOY, COMMIT, UPDATE, PIPELINE})

LABEL_DEPLOY = "Deploy from local"
LABEL_COMMIT = "Commit to Git"
LABEL_UPDATE = "Update from Git"
LABEL_PIPELINE = "Run pipeline"
LABEL_COPY = "Copy link"
LABEL_BACK = "Back"
NO_REPO = "no local repo"
REPOS = "{count} local repos"
NO_GIT_LINK = "no Git link"
NO_PIPELINE = "no pipeline"
FIRST_STAGE = "first stage"

#: The card's fact rows, pinned: as many as a model has, so the action rows
#: sit where an item's do.
FACT_LABELS = (
    "stage",
    "items",
    "local",
    "HEAD",
    "git",
    "pipeline",
    "deployed",
    "params",
)

#: What `git` and `pipeline` say before a plan read them: the card reads no
#: tenant.
NOT_READ = "read when planned"
UNMARKED = "{stage} · unmarked"
ITEMS = "{count} items · {healthy} healthy"
PUSHED = "{glyph} pushed · {head}"
NOT_PUSHED = "{glyph} not pushed · {head}"
NO_UPSTREAM = "{glyph} no upstream · {head}"
NO_COMMIT = "{glyph} no commit yet"
NOT_A_REPO = "{glyph} not a git repo"
DEPLOYED = "{when} · fs · {commit}"
NEVER_DEPLOYED = "never by fs"
PARAMS_FILE = "parameter.yml · {stage}"
GIT_SIDES = "{branch} · {commit} to commit · {update} to update"
NO_PARAMS_FILE = "no parameter.yml"


@dataclass(frozen=True)
class Card:
    """One workspace as the card shows it. Built from local config, the
    snapshot, the repo and the journal: no tenant call."""

    client: str
    name: str
    workspace_id: str
    read_only: bool
    items: tuple[radar.Model, ...]
    stage: str
    marked: bool
    repos: tuple[Path, ...] = ()
    git: GitState | None = None
    deployed: str = NEVER_DEPLOYED
    params: str = NONE_DASH
    #: The fictional fleet's words for the workspace, or `None` for a real one.
    fictional: demo.SpaceWrites | None = None

    @property
    def key(self) -> str:
        return f"space:{self.client}/{self.workspace_id}"

    @property
    def scope(self) -> str:
        return f"{self.client}/{self.name}"

    @property
    def repo(self) -> Path | None:
        """The one local repo of the client, or `None` (none, or more than
        one: fs never guesses which one deploys)."""
        return self.repos[0] if len(self.repos) == 1 else None

    @property
    def url(self) -> str:
        return board.portal_url(self.workspace_id)


#: Reads the git state of a repo. Tests set their own.
read_git: Callable[[Path], GitState] = read_git_state

#: Reads the deploy rows of the write journal. Tests set their own.
read_journal: Callable[[str, str], Sequence[Mapping[str, Any]]] = (
    deploy_write.journal_rows
)


def _deployed(profile: Profile, workspace_id: str) -> str:
    """When `fs` last deployed this workspace, and from which commit."""
    try:
        rows = read_journal(profile.name, workspace_id)
    except Exception:  # noqa: BLE001 - a journal that will not read says never
        return NEVER_DEPLOYED
    for row in reversed(rows):
        if row.get("status") != gate.DONE:
            continue
        try:
            when = datetime.fromisoformat(str(row.get("finished_utc") or ""))
            new = json.loads(row.get("new_value") or "{}")
        except ValueError:
            continue
        commit = new.get(deploy_write.COMMIT) if isinstance(new, dict) else None
        commit = str(commit or deploy_write.NO_COMMIT)[:7]
        return DEPLOYED.format(when=ago(when), commit=commit)
    return NEVER_DEPLOYED


def real_card(
    client: radar.Client,
    space: radar.Space,
    profile: Profile | None,
    repos: Mapping[str, str],
) -> Card:
    """The card of one watched workspace. `repos` is the repo map of
    `profiles.yml` (folder → client): the client's local repo."""
    stage = profile.stage_of(space.name) if profile else STAGE_PROD
    marked = profile is not None and space.id in profile.stage
    folders = tuple(sorted(Path(f) for f, name in repos.items() if name == client.name))
    card = Card(
        client=client.name,
        name=space.name,
        workspace_id=space.id,
        read_only=client.read_only,
        items=space.items,
        stage=stage,
        marked=marked,
        repos=folders,
    )
    repo = card.repo
    git = read_git(repo) if repo is not None else None
    if repo is None:
        params = NONE_DASH
    elif params_core.parameter_path(repo) is not None:
        params = PARAMS_FILE.format(stage=stage)
    else:
        params = NO_PARAMS_FILE
    deployed = _deployed(profile, space.id) if profile else NEVER_DEPLOYED
    return Card(
        client=card.client,
        name=card.name,
        workspace_id=card.workspace_id,
        read_only=card.read_only,
        items=card.items,
        stage=stage,
        marked=marked,
        repos=folders,
        git=git,
        deployed=deployed,
        params=params,
    )


def fictional_card(client: radar.Client, space: radar.Space) -> Card:
    """The card of a workspace of the fictional fleet (`core/demo.py`)."""
    w = demo.writes_of(client.name, space.name)
    return Card(
        client=client.name,
        name=space.name,
        workspace_id=space.id,
        read_only=client.read_only,
        items=space.items,
        stage=w.mark or STAGE_PROD,
        marked=bool(w.mark),
        repos=(Path(w.repo),) if w.repo else (),
        deployed=w.last_deploy,
        params=PARAMS_FILE.format(stage=w.mark or STAGE_PROD) if w.repo else NONE_DASH,
        fictional=w,
    )


def _head(card: Card) -> Text:
    w = card.fictional
    if w is not None:
        if not w.repo:
            return Text(NONE_DASH, style="dim")
        if w.pushed:
            return Text(PUSHED.format(glyph=GLYPH_PASS, head=w.head), style=OK_GREEN)
        return Text(NOT_PUSHED.format(glyph=GLYPH_WARN, head=w.head), style=WARN_AMBER)
    git = card.git
    if git is None:
        return Text(NONE_DASH, style="dim")
    if not git.repo:
        return Text(NOT_A_REPO.format(glyph=GLYPH_WARN), style=WARN_AMBER)
    if not git.head:
        return Text(NO_COMMIT.format(glyph=GLYPH_WARN), style=WARN_AMBER)
    head = git.head[:7]
    if not git.upstream:
        return Text(NO_UPSTREAM.format(glyph=GLYPH_WARN, head=head), style=WARN_AMBER)
    if git.pushed:
        return Text(PUSHED.format(glyph=GLYPH_PASS, head=head), style=OK_GREEN)
    return Text(NOT_PUSHED.format(glyph=GLYPH_WARN, head=head), style=WARN_AMBER)


def _local(card: Card) -> Text:
    if card.fictional is not None:
        name = card.fictional.repo
        return Text(name or NONE_DASH, style="" if name else "dim")
    if not card.repos:
        return Text(NONE_DASH, style="dim")
    if card.repo is None:
        return Text(REPOS.format(count=len(card.repos)), style=WARN_AMBER)
    home = Path.home()
    repo = card.repo
    shown = f"~/{repo.relative_to(home)}" if repo.is_relative_to(home) else str(repo)
    return Text(shown)


def card_facts(card: Card) -> list[tuple[str, Text]]:
    """The eight fact rows, in the locked order."""
    stage = card.stage if card.marked else UNMARKED.format(stage=card.stage)
    items = list(card.items)
    w = card.fictional
    if w is not None:
        if w.branch:
            git = Text(GIT_SIDES.format(branch=w.branch, commit=len(w.commit),
                                        update=len(w.update)))  # fmt: skip
        else:
            git = Text(NO_GIT_LINK, style="dim")
        if w.pipeline and w.source:
            pipe = Text(f"{w.pipeline} · {w.source} → {card.name}")
        elif w.pipeline:
            pipe = Text(f"{w.pipeline} · {FIRST_STAGE}", style="dim")
        else:
            pipe = Text(NO_PIPELINE, style="dim")
    else:
        git = Text(NOT_READ, style="dim")
        pipe = Text(NOT_READ, style="dim")
    prod = card.stage == STAGE_PROD
    never = card.deployed == NEVER_DEPLOYED
    count = ITEMS.format(count=len(items), healthy=radar.healthy(items))
    values = [
        Text(stage, style=WARN_AMBER if prod else ""),
        Text(count),
        _local(card),
        _head(card),
        git,
        pipe,
        Text(card.deployed, style="dim" if never else ""),
        Text(card.params, style="dim" if card.params == NONE_DASH else ""),
    ]
    return list(zip(FACT_LABELS, values, strict=True))


def card_rows(card: Card) -> list[Row]:
    """(label, command, kind) of the six action rows, the same for every
    workspace. A row with nothing to do is dim, with its reason."""
    scope = card.scope
    if card.repo is not None:
        deploy = (LABEL_DEPLOY, f"fs deploy {scope} --plan", DEPLOY)
    elif card.repos:
        deploy = (LABEL_DEPLOY, REPOS.format(count=len(card.repos)), IDLE)
    else:
        deploy = (LABEL_DEPLOY, NO_REPO, IDLE)
    commit = (LABEL_COMMIT, f"fs git commit {scope}", COMMIT)
    update = (LABEL_UPDATE, f"fs git update {scope}", UPDATE)
    pipe = (LABEL_PIPELINE, f"fs pipeline {card.client}", PIPELINE)
    w = card.fictional
    if w is not None:
        if not w.branch:
            commit = (LABEL_COMMIT, NO_GIT_LINK, IDLE)
            update = (LABEL_UPDATE, NO_GIT_LINK, IDLE)
        if not w.pipeline:
            pipe = (LABEL_PIPELINE, NO_PIPELINE, IDLE)
        elif not w.source:
            pipe = (LABEL_PIPELINE, FIRST_STAGE, IDLE)
    return [
        deploy,
        commit,
        update,
        pipe,
        (LABEL_COPY, "c", "copy"),
        (LABEL_BACK, "esc", "back"),
    ]


# -- the pipeline of a workspace ---------------------------------------------

NO_STAGE_HERE = (
    "no pipeline of {client} has a stage on {workspace} — nothing was sent."
)
STAGES_HERE = (
    "{count} pipelines have a stage on {workspace} — run fs pipeline "
    "{client}/<pipeline> --to {workspace}. Nothing was sent."
)


class NoStage(Exception):
    """`Run pipeline` found no one stage to deploy to: nothing was sent."""


def stage_deploy_for(
    pipelines: Sequence[cli_pipeline.Pipeline], client: str, workspace: str
) -> StageDeploy:
    """The deploy of the one pipeline stage on `workspace` (its linked name),
    from the stage before it: the write `fs pipeline <client>/<pipeline> --to
    <stage>` makes. No stage, a first stage, or two pipelines: `NoStage`."""
    found = [
        (pipeline, stage)
        for pipeline in pipelines
        for stage in pipeline.stages
        if stage.linked == workspace
    ]
    if not found:
        raise NoStage(NO_STAGE_HERE.format(client=client, workspace=workspace))
    if len(found) > 1:
        raise NoStage(
            STAGES_HERE.format(count=len(found), client=client, workspace=workspace)
        )
    pipeline, stage = found[0]
    try:
        source = cli_pipeline.source_stage(pipeline, stage)
    except cli_pipeline.Stop as exc:
        raise NoStage(exc.message) from None
    return StageDeploy(
        pipeline_id=pipeline.pipeline_id,
        pipeline=pipeline.name,
        source_stage_id=source.stage_id,
        target_stage_id=stage.stage_id,
        target_stage=stage.name,
    )


# -- the plan in the pane -----------------------------------------------------

#: The rows of the box the `⚠` rows and the item rows share (#149).
BOX_ROWS = 9
#: The rows under the box: two per field, so a workspace with one field
#: keeps the rows of the second, blank. Box and fields make the block the
#: plan replaces (`radar_writes.BLOCK_ROWS`).
FIELD_ROWS = writes.BLOCK_ROWS - BOX_ROWS

TITLE = {
    DEPLOY: LABEL_DEPLOY,
    COMMIT: LABEL_COMMIT,
    UPDATE: LABEL_UPDATE,
    PIPELINE: LABEL_PIPELINE,
}
PLAN_HEAD = "plan · stage {stage}"
PLAN_ROWS = " · rows {first}–{last} of {count} · ↑↓"
NO_FIELD = "the gate stops here · no field to type"
PREFLIGHT = "{count} preflight failed · fs deploy --plan prints why"
LOCAL_CHANGES = "local changes · commit them, then plan again"
PORTAL_CHANGES = "portal changes"
CONFLICT = "conflict with Git · solve it in the portal"
NOTHING_TO_SYNC = "nothing to sync"
#: The `does` line of a fictional deploy: the words `core/writes/deploy.py`
#: says.
DEPLOY_DOES = "deploy {sending} of {count} item(s) from the repo to {scope}"
#: The words of a Git conflict refusal (`core/writes/git.py`).
CONFLICT_WORDS = " conflict with Git: "

#: The mark of each plan action, before its word.
MARK = {"create": "+", "update": "~", "skip": "·", "added": "+", "modified": "~",
        "deleted": "-"}  # fmt: skip


@dataclass(frozen=True)
class PlanRow:
    """One item row of a workspace plan. `check` is the preflight glyph."""

    action: str
    name: str
    held: str = ""
    check: str = GLYPH_PASS


@dataclass(frozen=True)
class SpacePlan:
    """What the pane shows of a workspace write: the `⚠` rows, the item rows,
    and the words to type, or why the gate refused it."""

    kind: str
    stage: str
    does: str
    warns: tuple[tuple[str, str], ...]
    rows: tuple[PlanRow, ...]
    words: tuple[str, ...]
    refused: str = ""
    #: The whole refusal, for the hint line.
    said: str = ""


def words_for(workspace: str, stage: str) -> tuple[str, ...]:
    """The workspace name, then `prod` on a `prod` workspace: the words of
    `gate.confirm_words`."""
    return (workspace, STAGE_PROD) if stage == STAGE_PROD else (workspace,)


def _warn(text: str) -> tuple[str, str]:
    return (WARN_AMBER, f"{GLYPH_WARN} {text}")


def deploy_plan(plan: gate.Plan, result: DeployPlan | None) -> SpacePlan:
    """The plan of a deploy the gate made: its `⚠` rows, then one row per
    item, with its action, whether its id is held, and `✓`."""
    rows = tuple(
        PlanRow(
            row.action,
            row.item.name,
            "new" if row.action == ACTION_CREATE else "held",
        )
        for row in (result.items if result else ())
    )
    return SpacePlan(
        DEPLOY,
        plan.target.stage,
        plan.draft.does,
        tuple(_warn(w) for w in plan.draft.warnings),
        rows,
        gate.confirm_words(plan),
    )


def change_plan(kind: str, plan: gate.Plan) -> SpacePlan:
    """The plan of a Git sync or a pipeline deploy: one row per change."""
    rows = tuple(
        PlanRow("", f"{c.what} → {writes._value(c.after)}", "", "")
        for c in plan.changes
    )
    return SpacePlan(
        kind,
        plan.target.stage,
        plan.draft.does,
        tuple(_warn(w) for w in plan.draft.warnings),
        rows,
        gate.confirm_words(plan),
    )


def refused_deploy(
    result: DeployPlan, workspace: str, stage: str, said: str = ""
) -> SpacePlan:
    """A deploy the preflight refused: the `⚠` rows (a portal change names
    the shell flag that takes it over), one `✗` row per failure, glyph only,
    and no field."""
    failures = result.failures
    warns = [_warn(w) for w in result.warnings]
    rules = {f.rule for f in failures}
    portal = [f for f in failures if f.rule == preflight.RULE_PORTAL_CHANGES]
    if portal:
        warns.insert(0, _warn(portal[0].fix))
    rows = tuple(
        PlanRow("", f.item or f.rule, "", GLYPH_FAIL) for f in failures
    )
    if portal:
        why = PORTAL_CHANGES
    elif rules == {preflight.RULE_LOCAL_CHANGES}:
        why = LOCAL_CHANGES
    else:
        why = PREFLIGHT.format(count=len(failures))
    return SpacePlan(
        DEPLOY, stage, "", tuple(warns), rows, words_for(workspace, stage), why, said
    )


def refused_plan(kind: str, workspace: str, stage: str, said: str) -> SpacePlan:
    """A plan the gate refused for a Git conflict: no row, no field."""
    return SpacePlan(
        kind, stage, "", (), (), words_for(workspace, stage), CONFLICT, said
    )


def fictional_plan(kind: str, card: Card) -> SpacePlan:
    """A plan of the fictional fleet, from `core/demo.py`: never read, never
    sent."""
    w = card.fictional or demo.SpaceWrites()
    words = words_for(card.name, card.stage)
    if kind == DEPLOY:
        failed = [s for s in w.deploy if s.check]
        warns = []
        if w.portal:
            warns.append(
                _warn(preflight.FIX_PORTAL_CHANGES.format(scope=card.scope))
            )
        if w.repo and not w.pushed:
            warns.append(_warn(plan_words.NOT_PUSHED.format(head=w.head)))
        if w.dirty or failed or w.portal:
            rows = [PlanRow("", s.item, "", GLYPH_FAIL) for s in failed]
            rows += [PlanRow("", folder, "", GLYPH_FAIL) for folder in w.dirty]
            rows += [PlanRow("", item, "", GLYPH_FAIL) for item, _, _ in w.portal]
            if w.portal:
                why = PORTAL_CHANGES
            elif w.dirty and not failed:
                why = LOCAL_CHANGES
            else:
                why = PREFLIGHT.format(count=len(rows))
            shown = (tuple(warns), tuple(rows))
            return SpacePlan(kind, card.stage, "", *shown, words, why)
        rows = [PlanRow(s.action, s.item, s.held) for s in w.deploy]
        sending = sum(1 for s in w.deploy if s.action != ACTION_SKIP)
        does = DEPLOY_DOES.format(
            sending=sending, count=len(w.deploy), scope=card.scope
        )
        return SpacePlan(kind, card.stage, does, tuple(warns), tuple(rows), words)
    if kind in (COMMIT, UPDATE):
        steps = w.commit if kind == COMMIT else w.update
        if kind == UPDATE and w.conflict:
            return SpacePlan(kind, card.stage, "", (), (), words, CONFLICT)
        if not steps:
            return SpacePlan(kind, card.stage, "", (), (), words, NOTHING_TO_SYNC)
        rows = tuple(PlanRow(s.action, s.item, "", "") for s in steps)
        where = "to Git" if kind == COMMIT else "from Git"
        does = f"{kind} {len(steps)} item(s) of {card.scope} {where}"
        return SpacePlan(kind, card.stage, does, (), rows, words)
    rows = tuple(PlanRow(s.action, s.item, s.held) for s in w.moves)
    does = f"deploy {w.source} to {card.name} in {w.pipeline}"
    return SpacePlan(kind, card.stage, does, (), rows, words)


@dataclass
class Box:
    """One open workspace plan: what was typed, and the first item row in
    view."""

    key_of: str
    plan: SpacePlan
    typed: list[str] = field(default_factory=list)
    at: int = 0
    wrong: bool = False
    top: int = 0

    def __post_init__(self) -> None:
        self.typed = ["" for _ in self.plan.words]

    @property
    def words(self) -> tuple[str, ...]:
        return self.plan.words

    @property
    def room(self) -> int:
        """The item rows in view: the box less the `⚠` rows."""
        return max(BOX_ROWS - len(self.plan.warns), 1)

    def key(self, key: str, character: str | None) -> str:
        """`DONE` when every field matched on `⏎`, `LEFT` on `esc`. `↑↓`
        scroll the item rows. A refused plan takes no typing."""
        if key == "escape":
            return writes.LEFT
        if key in ("up", "down"):
            last = max(len(self.plan.rows) - self.room, 0)
            self.top = min(max(self.top + (1 if key == "down" else -1), 0), last)
            return ""
        if self.plan.refused:
            return ""
        if key == "enter":
            if self.typed[self.at] == self.words[self.at]:
                self.wrong = False
                if self.at + 1 == len(self.words):
                    return writes.DONE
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


def box_head(box: Box) -> Text:
    """The line over the box, where the action list has its title: the stage,
    and the rows in view when the item rows scroll."""
    plan = box.plan
    head = PLAN_HEAD.format(stage=plan.stage)
    count = len(plan.rows)
    if count > box.room:
        last = min(box.top + box.room, count)
        head += PLAN_ROWS.format(first=box.top + 1, last=last, count=count)
    style = WARN_AMBER if plan.stage == STAGE_PROD else "dim"
    return Text(head, style=style, no_wrap=True, overflow="ellipsis")


def _row(row: PlanRow, width: int) -> Text:
    """`+ create  Name ……  new ✓`: the mark, the action, the item, held or
    new, and the preflight glyph. The name is cut, the rest never."""
    out = Text(no_wrap=True, overflow="ellipsis")
    if row.check == GLYPH_FAIL:
        out.append(f"{GLYPH_FAIL} ", style=FAIL_RED)
        out.append(cut(row.name, max(width - 2, 1)))
        return out
    tail = f" {row.held:>4} {row.check}" if (row.held or row.check) else ""
    lead = f"{MARK.get(row.action, ' ')} {row.action:<7}" if row.action else ""
    room = max(width - cell_len(lead) - cell_len(tail), 1)
    out.append(lead, style="dim")
    name = cut(row.name, room)
    out.append(name, style="dim" if row.action == ACTION_SKIP else "")
    out.append(" " * (room - cell_len(name)))
    if tail:
        out.append(f" {row.held:>4} ", style="dim")
        out.append(row.check, style=OK_GREEN)
    return out


def box_view(box: Box, width: int) -> RenderableType:
    """The plan in exactly `radar_writes.BLOCK_ROWS` rows: the box (`⚠` rows
    first, then the item rows in view), then the fields, or the refused line
    in their place. Nothing above or under it moves."""
    plan = box.plan
    out: list[Text] = []
    for style, words in plan.warns[:BOX_ROWS]:
        out.append(Text(words, style=style, no_wrap=True, overflow="ellipsis"))
    room = box.room
    shown = plan.rows[box.top : box.top + room]
    out += [_row(row, width) for row in shown]
    out += [Text() for _ in range(BOX_ROWS - len(out))]
    out = out[:BOX_ROWS]
    if plan.refused:
        out.append(
            Text.assemble(
                (f"{GLYPH_FAIL} refused ", FAIL_RED),
                (f"· {plan.refused}", "dim"),
                no_wrap=True,
                overflow="ellipsis",
            )
        )
        out.append(Text(NO_FIELD, style="dim", no_wrap=True, overflow="ellipsis"))
        out += [Text() for _ in range(FIELD_ROWS - 2)]
        return Group(*out)
    for n in range(len(box.words)):
        ask = writes.ASK_PROD if n else writes.ASK_WORKSPACE
        out.append(Text(ask, style="dim", no_wrap=True, overflow="ellipsis"))
        line = Text("› ", style=TEAL, no_wrap=True, overflow="ellipsis")
        if n < box.at:
            line.append(box.typed[n], style="dim")
            line.append(f"  {writes.MATCHES}", style="dim")
        elif n == box.at:
            line.append(box.typed[n], style=f"bold {TEAL}")
            line.append("▌", style=TEAL)
            if box.wrong:
                line.append(f"  {writes.NO_MATCH}", style=WARN_AMBER)
        out.append(line)
    out += [Text() for _ in range(FIELD_ROWS - 2 * len(box.words))]
    return Group(*out)
