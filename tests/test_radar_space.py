"""The v0.6 Radar screen, as locked on #149 (2026-10-14).

The workspace card, its plan in the pane, the two new item rows and the
model picker of a rebind. On the fictional fleet nothing is read or sent. On
a real profile the writes reach a recorder in the place of
`cli/gate.run_write` and `cli/deploy.confirm_deploy`: it proves the screen
hands every write to the gate with its pane confirm, and that the typed words
reach the gate and nothing else. The gate itself is held by `test_gate.py`.

A plan holds its worker open on purpose while it waits for the typed words,
so the keys typed into it settle with `workers=False`.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import screen_text, settle, tap, until
from fabricsensei.cli import deploy as cli_deploy
from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import pipeline as cli_pipeline
from fabricsensei.cli.screens import radar as screen
from fabricsensei.cli.screens import radar_space as space_ui
from fabricsensei.cli.screens import radar_writes as writes
from fabricsensei.cli.screens.fictional import fictional_fleet
from fabricsensei.core import gate
from fabricsensei.core.deploy import preflight
from fabricsensei.core.deploy.git import GitState
from fabricsensei.core.deploy.plan import DeployPlan
from fabricsensei.core.writes import deploy as deploy_write
from fabricsensei.core.writes import git as git_write
from fabricsensei.core.writes import rebind as rebind_write
from fabricsensei.core.writes.stage_deploy import StageDeploy
from test_gate import REAL_LOOKING
from test_radar_writes import (
    HEIGHT,
    Bench,
    app,
    bench,  # noqa: F401 - the fixture
    fleet,
    go_to,
    pane_lines,
    pick,
    row_of,
)
from test_writes import DEV_ID, PROD_ID, make_profile

NOW = datetime(2026, 10, 15, 9, 0, tzinfo=UTC)
SIZE = (120, HEIGHT)
#: One width for each shape of the width rule's tests (#274): narrow, medium, wide.
WIDTHS = (80, 120, 160)
LABELS = [
    "Deploy from local",
    "Commit to Git",
    "Update from Git",
    "Run pipeline",
    "Change access",  # v0.7 (#154): above `Copy link`
    "Copy link",
    "Back",
]


def hint(pilot: Any) -> str:
    return str(pilot.app.screen.query_one("#r-hint").render())


async def open_card(pilot: Any, client: str, workspace: str) -> space_ui.Card:
    """The scope list on `client/workspace`, then `⏎`: the card."""
    s = pilot.app.screen
    scopes = s.query_one(screen.ScopeList)
    scopes.focus()
    scopes.s = scopes.scopes.index(s.estate.find(client, workspace))
    s.scope_changed()
    await settle(pilot)
    await tap(pilot, "enter")
    card = s.query_one(screen.FocusView).card
    assert card is not None and card.name == workspace
    return card


def aim(pilot: Any, kind: str) -> None:
    """The card's cursor on the row of `kind`."""
    pane = pilot.app.screen.query_one(screen.FocusView)
    rows = screen.card_actions(pane.card)
    pane.k = next(n for n, row in enumerate(rows) if row[2] == kind)


async def type_words(pilot: Any, *words: str) -> None:
    for word in words:
        for char in word:
            await pilot.press(char)
        await pilot.press("enter")
        await settle(pilot, workers=False)


# -- the card -----------------------------------------------------------------


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A local repo of `acme`, pushed, with no deploy in the journal."""
    repo = tmp_path / "acme-bi"
    repo.mkdir()
    pushed = GitState(repo=True, head="a" * 40, upstream="origin/main", pushed=True)
    monkeypatch.setattr(space_ui, "read_git", lambda folder: pushed)
    monkeypatch.setattr(space_ui, "read_journal", lambda profile, workspace: [])
    return repo


def test_the_card_has_eight_facts_and_seven_actions_in_the_locked_order(
    local: Path,
) -> None:
    """Every card: the eight fact rows, then the seven action rows (with
    `Change access` of #154), in the locked order. A row with nothing to do
    is dim with its reason, and
    cannot be picked. The card reads no tenant: `git` and `pipeline` say so."""
    estate, _ = fictional_fleet(NOW)
    real = fleet()
    acme = real.clients[0]
    profile = make_profile()
    two = {str(local): "acme", str(local.parent / "other"): "acme"}
    table: list[tuple[space_ui.Card, dict[str, str | None], dict[str, str]]] = [
        # (card, label → reason or None, fact → its words)
        (space_ui.fictional_card(estate.clients[2], estate.clients[2].spaces[1]),
         dict.fromkeys(LABELS), {"stage": "prod · unmarked", "HEAD": "⚠ not pushed"}),
        (space_ui.fictional_card(estate.clients[2], estate.clients[2].spaces[0]),
         {**dict.fromkeys(LABELS), "Run pipeline": "first stage"},
         {"stage": "test", "pipeline": "Globex Release · first stage"}),
        (space_ui.fictional_card(estate.clients[2], estate.clients[2].spaces[2]),
         {**dict.fromkeys(LABELS), "Commit to Git": "no Git link",
          "Update from Git": "no Git link", "Run pipeline": "no pipeline"},
         {"stage": "dev", "git": "no Git link"}),
        (space_ui.fictional_card(estate.clients[0], estate.clients[0].spaces[0]),
         {**dict.fromkeys(LABELS), "Deploy from local": "no local repo",
          "Commit to Git": "no Git link", "Update from Git": "no Git link",
          "Run pipeline": "no pipeline"},
         {"local": "—", "HEAD": "—", "params": "—"}),
        (space_ui.real_card(acme, acme.spaces[1], profile, {str(local): "acme"}),
         dict.fromkeys(LABELS),
         {"stage": "prod · unmarked", "items": "3 items · 33% healthy",
          "HEAD": "✓ pushed · aaaaaaa", "git": "read when planned",
          "pipeline": "read when planned", "deployed": "never by fs",
          "params": "no parameter.yml"}),
        (space_ui.real_card(acme, acme.spaces[0], profile, two),
         {**dict.fromkeys(LABELS), "Deploy from local": "2 local repos"},
         {"stage": "dev", "local": "2 local repos", "HEAD": "—"}),
        (space_ui.real_card(acme, acme.spaces[0], profile, {}),
         {**dict.fromkeys(LABELS), "Deploy from local": "no local repo"},
         {"local": "—"}),
    ]  # fmt: skip
    for card, rows, facts in table:
        got = dict(space_ui.card_facts(card))
        assert list(got) == list(space_ui.FACT_LABELS), card.scope
        for label, words in facts.items():
            assert got[label].plain.startswith(words), (card.scope, label)
        # The rows the pane draws: `Change access` of v0.7 (#154) included.
        drawn = [row for row in screen.card_actions(card) if row[0]]
        assert [label for label, _, _ in drawn] == LABELS, card.scope
        for label, command, kind in drawn:
            reason = rows[label]
            assert writes.pickable(kind) is (reason is None), (card.scope, label)
            if reason is not None:
                assert command == reason, (card.scope, label)


@pytest.mark.parametrize("width", WIDTHS)
async def test_the_card_opens_on_enter_and_sits_in_the_rows_of_an_item(
    width: int,
) -> None:
    """`⏎` on a workspace puts its card in the pane: the facts on the rows of
    an item's facts, the actions on the rows of its actions. `⏎` on a client
    goes to the table. `esc` goes back to the list, and the card closes."""
    fictional = screen.RadarApp([], fictional=True)
    async with fictional.run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        await go_to(pilot, "Inventory")
        item = pane_lines(pilot)
        first, title = row_of(item, "state"), row_of(item, "actions")
        await open_card(pilot, "globex", "Finance")
        card = pane_lines(pilot)
        assert row_of(card, "stage") == first and row_of(card, "actions") == title
        for n, label in enumerate(LABELS):
            assert label in card[title + 1 + n], label
        # Moving through the card moves only its cursor.
        await tap(pilot, "down", "down")
        moved = pane_lines(pilot)
        assert moved[: title + 1] == card[: title + 1]
        assert "Update from Git" in hint(pilot)
        await tap(pilot, "escape")
        assert s.query_one(screen.ScopeList).has_focus
        assert s.query_one(screen.FocusView).card is None
        scopes = s.query_one(screen.ScopeList)
        scopes.s = scopes.scopes.index(s.estate.find("globex"))
        s.scope_changed()
        await tap(pilot, "enter")
        assert s.query_one(screen.ModelTable).has_focus


# -- the plan in the pane -----------------------------------------------------

PORTAL = (
    "⚠ portal changes — run fs deploy --plan globex/Analytics "
    "--take-over-portal-changes"
)
#: (workspace, kind, words to type, why it is refused or None).
PLANS = [
    ("Finance", space_ui.DEPLOY, ("Finance", "prod"), None),
    ("Finance", space_ui.PIPELINE, ("Finance", "prod"), None),
    ("Finance", space_ui.COMMIT, ("Finance", "prod"), None),
    ("Analytics", space_ui.COMMIT, ("Analytics",), None),
    ("HR", space_ui.DEPLOY, ("HR",), space_ui.PREFLIGHT.format(count=2)),
    ("Analytics", space_ui.DEPLOY, ("Analytics",), space_ui.PORTAL_CHANGES),
    ("Finance", space_ui.UPDATE, ("Finance", "prod"), space_ui.CONFLICT),
]


async def test_a_workspace_plan_keeps_the_rows_of_the_actions_it_replaces() -> None:
    """The plan takes the place of the action list, under the facts, which
    stay. The `⚠` rows lead a 9-row box, the item rows scroll in it, and the
    fields sit under it: nothing else moves. The words of the v0.5 confirm:
    the workspace name, then `prod` on a prod workspace, `⏎` on each. A
    preflight failure, a portal change or a Git conflict refuses the plan:
    no field shows, and typing does nothing."""
    async with screen.RadarApp([], fictional=True).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for workspace, kind, words, refused in PLANS:
            row = (workspace, kind)
            card = await open_card(pilot, "globex", workspace)
            before = pane_lines(pilot)
            title = row_of(before, "actions")
            aim(pilot, kind)
            await tap(pilot, "enter")
            box = s.box
            assert box is not None and box.words == words, row
            lines = pane_lines(pilot)
            assert lines[:title] == before[:title], row
            assert lines[title].strip().startswith("plan · stage"), row
            text = "\n".join(lines)
            assert "Deploy from local" not in text, row
            fields = title + 1 + space_ui.BOX_ROWS
            if refused is not None:
                assert box.plan.refused == refused, row
                assert lines[fields].strip().startswith("✗ refused"), row
                assert "type the workspace name" not in text, row
                await type_words(pilot, *words)
                assert s.box is box and box.typed == [""] * len(words), row
                await tap(pilot, "escape")
                assert s.box is None and card.key not in s.results, row
                continue
            warns = len(box.plan.warns)
            assert [line.strip()[:1] for line in lines[title + 1 :][:warns]] == [
                "⚠"
            ] * warns, row
            assert lines[fields].strip() == writes.ASK_WORKSPACE, row
            assert (writes.ASK_PROD in lines[fields + 2]) is (len(words) == 2), row
            if len(box.plan.rows) > box.room:
                await tap(pilot, "down", "down")
                scrolled = pane_lines(pilot)
                assert "rows 3–" in scrolled[title], row
                assert scrolled[fields:] == lines[fields:], row
                assert scrolled[:title] == lines[:title], row
            # One key, the wrong case, and `⏎` alone never confirm.
            await type_words(pilot, words[0].upper())
            assert s.box is box and writes.NO_MATCH in "\n".join(pane_lines(pilot))
            await pilot.press("backspace")
            for _ in words[0]:
                await pilot.press("backspace")
            await type_words(pilot, *words)
            assert s.box is None, row
            assert s.results[card.key].plain == screen.FICTIONAL_SENT, row
        # A read-only client is refused before any plan.
        card = await open_card(pilot, "acme", "prod")
        aim(pilot, space_ui.DEPLOY)
        await tap(pilot, "enter")
        assert s.box is None and "is read-only" in s.results[card.key].plain


def test_a_refused_deploy_shows_the_glyph_only_and_names_the_shell_flag() -> None:
    """The real path: the failures of the preflight become `✗` rows with
    the item only, and the refused line names the rule. A portal change
    leads with the `⚠` row of the lock: the screen never takes it over."""
    fail = preflight.Failure
    portal = fail(
        preflight.RULE_PORTAL_CHANGES, "Sales.SemanticModel", "changed",
        preflight.FIX_PORTAL_CHANGES.format(scope="acme/prod"),
    )  # fmt: skip
    local = fail(preflight.RULE_LOCAL_CHANGES, "Sales.Report", "2 files", "commit")
    dynamic = fail(preflight.RULE_DATASOURCE, "GL.SemanticModel", "dynamic", "fix")
    table = [
        # (failures, refused line, the first `⚠` row or "")
        ((portal,), space_ui.PORTAL_CHANGES,
         "⚠ portal changes — run fs deploy --plan acme/prod "
         "--take-over-portal-changes"),
        ((local,), space_ui.LOCAL_CHANGES, ""),
        ((local, dynamic), space_ui.PREFLIGHT.format(count=2), ""),
    ]  # fmt: skip
    for failures, why, warn in table:
        result = DeployPlan((), failures, ())
        plan = space_ui.refused_deploy(result, "prod", "prod")
        assert plan.refused == why, why
        assert [r.check for r in plan.rows] == ["✗"] * len(failures), why
        assert [r.name for r in plan.rows] == [f.item for f in failures], why
        assert (plan.warns[0][1] if plan.warns else "") == warn, why
        box = space_ui.Box("k", plan)
        for key in ("p", "r", "o", "d", "enter"):
            assert box.key(key, key if len(key) == 1 else None) == "", why
        assert box.typed == ["", ""], why


# -- the real path: every write through the gate -------------------------------


class Gate:
    """In the place of `cli/gate.run_write` and `cli/deploy.confirm_deploy`:
    it records each write and its target, makes a plan, and hands it to the
    pane confirm, as the gate does. The words come back here, never sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, str, list[str] | None]] = []
        self.said = "✓ done and verified · journal row 1"
        self.result: DeployPlan | None = None
        #: The fake tenant of the bench: nothing may reach it.
        self.tenant: Any = None

    def plan(self, target: gate.Target) -> gate.Plan:
        draft = gate.Draft(
            does="do one thing",
            changes=(gate.Change("Sales.Report", "a", "b"),),
            requests=(gate.WriteRequest("POST", f"/workspaces/{PROD_ID}/x"),),
            warnings=("one warning",),
        )
        return gate.Plan("x.y", target, {}, draft, "d")

    def run_write(self, write: Any, target: gate.Target, **kw: Any) -> int:
        assert type(kw["screen"]) is writes.PaneConfirm and not kw["json_mode"]
        if self.said.startswith("✗"):
            self.calls.append((write, target.workspace, None))
            kw["say"](self.said)
            return 2
        words = kw["screen"](self.plan(target))
        self.calls.append((write, target.workspace, words))
        if words is None:
            kw["say"](f"✗ {cli_gate.LEFT}")
            return 2
        kw["say"](self.said)
        return 0

    def confirm_deploy(self, write: Any, target: gate.Target, **kw: Any) -> int:
        assert kw["plan_hash"] is None
        write.result = self.result
        return self.run_write(write, target, **kw)


STAGES = (
    cli_pipeline.Stage("s0", 0, "Dev", DEV_ID, "dev", "dev"),
    cli_pipeline.Stage("s1", 1, "Prod", PROD_ID, "prod", "prod"),
)


@pytest.fixture
def recorder(
    bench: Bench, local: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> Gate:
    made = Gate()
    made.tenant = bench.tenant
    monkeypatch.setattr(cli_gate, "run_write", made.run_write)
    monkeypatch.setattr(cli_deploy, "confirm_deploy", made.confirm_deploy)

    @contextlib.contextmanager
    def staged(*args: Any, **kwargs: Any) -> Iterator[Path]:
        yield local

    monkeypatch.setattr(screen.stage_seam, "stage", staged)
    monkeypatch.setattr(
        cli_pipeline,
        "read_pipelines",
        lambda profile, name: [cli_pipeline.Pipeline("p1", "Release", STAGES)],
    )
    return made


def real_app(local: Path, profile: Any = None, estate: Any = None) -> Any:
    radar_app = app(profile or make_profile(), estate or fleet())
    radar_app._screen.repos = {str(local): "acme"}
    return radar_app


async def open_plan(pilot: Any, kind: str) -> space_ui.Box:
    s = pilot.app.screen
    aim(pilot, kind)
    await tap(pilot, "enter", workers=False)
    await until(pilot, lambda: s.box is not None or not s.writing)
    assert s.box is not None, s.results
    return s.box


#: (workspace, kind, the write type, the words typed). The last two leave.
WRITES = [
    ("prod", space_ui.DEPLOY, deploy_write.Deploy, ["prod", "prod"]),
    ("prod", space_ui.COMMIT, git_write.GitCommit, ["prod", "prod"]),
    ("dev", space_ui.UPDATE, git_write.GitUpdate, ["dev"]),
    ("prod", space_ui.PIPELINE, StageDeploy, ["prod", "prod"]),
    ("prod", space_ui.COMMIT, git_write.GitCommit, None),
]


# 40 too: under `layout.TINY` the frame is gone and the pane has less room.
@pytest.mark.parametrize("width", (40, *WIDTHS))
async def test_every_card_write_goes_through_the_gate_with_the_pane_confirm(
    recorder: Gate, local: Path, width: int
) -> None:
    """Each card write is the write type of its command, handed to
    `run_write` (a deploy through `confirm_deploy`, as `fs deploy --confirm`)
    with the pane confirm. The plan shows in the pane, and only the typed
    words go back to the gate. A deploy never takes over portal changes."""
    async with real_app(local).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for workspace, kind, kind_of, words in WRITES:
            row = (workspace, kind, words)
            card = await open_card(pilot, "acme", workspace)
            box = await open_plan(pilot, kind)
            text = "\n".join(pane_lines(pilot))
            assert "⚠ one warning" in text and "type the workspace name" in text, row
            if words is None:
                await pilot.press("escape")
            else:
                await type_words(pilot, *words)
            await settle(pilot)
            write, target, typed = recorder.calls[-1]
            assert isinstance(write, kind_of) and target == workspace, row
            assert typed == words and s.box is None and not s.writing, row
            result = s.results[card.key].plain
            assert result.startswith("✓ done" if words else "✗ left"), row
            assert box.key_of == card.key, row
            if isinstance(write, deploy_write.Deploy):
                assert write.take_over is False and write.root == local
                assert write.scope == f"acme/{workspace}", "profile/linked name"
            if isinstance(write, StageDeploy):
                assert (write.source_stage_id, write.target_stage_id) == ("s0", "s1")
    assert len(recorder.calls) == len(WRITES)
    assert recorder.tenant.reads == [] and recorder.tenant.sent == []


def test_the_real_confirm_deploy_says_every_line_to_the_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`cli/deploy.confirm_deploy` with `say`: a local failure and a deploy
    with nothing to send say their lines to the pane and print nothing. The
    local failure stays in `write.result` for the refused plan, and the gate
    is never reached for it."""
    empty = tmp_path / "empty"
    empty.mkdir()
    target = gate.Target(make_profile(), "prod")

    def never(*args: Any, **kwargs: Any) -> int:
        raise AssertionError("a local failure never reaches the gate")

    def nothing(*args: Any, **kwargs: Any) -> int:
        raise deploy_write.NothingToDeploy(DeployPlan((), (), ()))

    table = [
        # (run_write, a local plan or None for the real rules, code, first line)
        (never, None, 2, "✗ preflight failed · 1 failure(s)"),
        (nothing, DeployPlan((), (), ()), 0,
         cli_deploy.NOTHING.format(glyph="✓")),
    ]  # fmt: skip
    for run_write, local, code, first in table:
        monkeypatch.setattr(cli_gate, "run_write", run_write)
        write = deploy_write.Deploy(
            root=empty,
            scope="acme/prod",
            git=lambda root: GitState(repo=False, problem="not a git repo"),
        )
        if local is not None:
            monkeypatch.setattr(write, "local", lambda local=local: local)
        said: list[str] = []
        got = cli_deploy.confirm_deploy(
            write, target, json_mode=False, plan_hash=None, say=said.append
        )
        assert got == code and said and said[0].startswith(first), said
        assert bool(write.result and write.result.failures) is (code == 2), said
        assert capsys.readouterr() == ("", ""), first


#: (kind, what the gate says, the deploy plan, the refused line or None).
REFUSALS = [
    (space_ui.DEPLOY,
     "✗ preflight failed (portal-changes) — fix: portal changes — run fs "
     "deploy --plan acme/prod --take-over-portal-changes",
     DeployPlan((), (preflight.Failure(
         preflight.RULE_PORTAL_CHANGES, "Sales.SemanticModel", "changed",
         preflight.FIX_PORTAL_CHANGES.format(scope="acme/prod")),), ()),
     space_ui.PORTAL_CHANGES),
    (space_ui.UPDATE,
     "✗ 1 item(s) of acme/prod conflict with Git: Sales — nothing was sent.",
     None, space_ui.CONFLICT),
    (space_ui.COMMIT,
     "✗ writes are off for acme/prod — nothing was sent.", None, None),
]  # fmt: skip


async def test_a_refusal_of_the_gate_shows_no_field(
    recorder: Gate, local: Path
) -> None:
    """A preflight failure or a Git conflict refuses the plan in the pane,
    with no field to type, and the hint line says the whole refusal. Any
    other refusal is the `✗` line under the actions."""
    async with real_app(local).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for kind, said, result, refused in REFUSALS:
            recorder.said, recorder.result = said, result
            card = await open_card(pilot, "acme", "prod")
            aim(pilot, kind)
            await tap(pilot, "enter")
            text = "\n".join(pane_lines(pilot))
            assert "type the workspace name" not in text, kind
            if refused is None:
                assert s.box is None and s.results[card.key].plain == said, kind
                continue
            assert s.box is not None and s.box.plan.refused == refused, kind
            assert said in hint(pilot), kind
            await tap(pilot, "escape")
            assert s.box is None, kind
    assert recorder.tenant.sent == []


async def test_a_refused_client_gets_no_plan_and_no_picker(
    recorder: Gate, local: Path
) -> None:
    """The write opt-in, then the profile flag, before any plan, any model
    list and any shell: the gate is not called."""
    allow = "writes are not allowed for this client"
    table = [
        (make_profile(tenant_id=REAL_LOOKING), False, allow),
        (make_profile(writes_allowed_tenant=""), False, allow),
        (make_profile(read_only=True), True, "is read-only"),
        (make_profile(), True, "is read-only"),
        (make_profile(name="other"), False, "acme has no profile on this machine"),
    ]
    for profile, flag, words in table:
        async with real_app(local, profile, fleet(flag)).run_test(size=SIZE) as pilot:
            await settle(pilot)
            s = pilot.app.screen
            card = await open_card(pilot, "acme", "prod")
            for kind in sorted(space_ui.SPACE_WRITES):
                aim(pilot, kind)
                await tap(pilot, "enter")
                assert s.box is None and words in s.results[card.key].plain, kind
            model = await go_to(pilot, "Forecast")
            pick(pilot, space_ui.REBIND)
            await tap(pilot, "enter")
            assert s.picker is None and words in s.results[model.key].plain
    assert recorder.calls == []


# -- the item rows ------------------------------------------------------------

#: (keys in the picker, the model the rebind names, or None: nothing planned).
#: The picker opens with no row chosen: `⏎` alone picks nothing (#149).
PICKS = [
    (["escape"], None),
    (["enter", "enter", "escape"], None),
    (["down", "enter"], "Sales"),
    (["up", "enter"], "Sales"),
    (["down", "down", "enter"], "Inventory"),
    (["down", "down", "down", "down", "enter"], "Inventory"),
    (["down", "down", "up", "escape"], None),
]


@pytest.mark.parametrize("width", WIDTHS)
async def test_a_rebind_picks_its_model_from_a_list_before_any_plan(
    recorder: Gate, local: Path, width: int
) -> None:
    """`Rebind a report` opens the models of the client in the place of the
    actions, with no plan and no gate call, and no row chosen: `⏎` does
    nothing until `↑↓` picks a row. The rebind then names the model picked,
    in the report's workspace."""
    async with real_app(local).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for keys, name in PICKS:
            model = await go_to(pilot, "Forecast")
            before = pane_lines(pilot)
            title = row_of(before, "actions")
            pick(pilot, space_ui.REBIND)
            calls = len(recorder.calls)
            await tap(pilot, "enter")
            lines = pane_lines(pilot)
            assert s.picker is not None and len(recorder.calls) == calls, keys
            assert lines[:title] == before[:title], keys
            assert lines[title].strip() == "pick the model · Board", keys
            shown = lines[title + 1 : title + 3]
            assert "Sales · dev" in shown[0] and "Inventory · prod" in shown[1], keys
            assert s.picker.at is None and s.picker.chosen is None, keys
            assert "" not in "".join(shown), "no row is drawn as chosen"
            for key in keys[:-1]:
                await tap(pilot, key)
                assert s.picker is not None and len(recorder.calls) == calls
            await tap(pilot, keys[-1], workers=False)
            if name is None:
                await settle(pilot)
                assert s.picker is None and len(recorder.calls) == calls, keys
                continue
            await until(pilot, lambda: s.confirm is not None)
            assert s.confirm is not None and s.confirm.key_of == model.key, keys
            await type_words(pilot, "prod", "prod")
            await settle(pilot)
            write, target, typed = recorder.calls[-1]
            assert isinstance(write, rebind_write.Rebind), keys
            assert (write.model, write.report, target) == (name, "Board", "prod")
            assert typed == ["prod", "prod"], keys
    assert recorder.tenant.sent == []


async def test_change_parameters_runs_fs_params_in_the_shell(
    recorder: Gate, local: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pane takes no value: `fs params` prints the parameters, each
    `name=value` line becomes a `--set`, and `fs params --set` runs its own
    gate in the shell. No line: no write runs. The screen calls no gate."""
    ran: list[list[str]] = []
    monkeypatch.setattr(screen.subprocess, "run", lambda argv, **k: ran.append(argv))
    # An `fs` on PATH is never the one that runs.
    monkeypatch.setattr("shutil.which", lambda name: "/elsewhere/fs")
    table = [
        (["Server=sql-a", "Database=db-a", "", ""],
         [[], ["--set", "Server=sql-a", "--set", "Database=db-a"]]),
        (["", ""], [[]]),
    ]  # fmt: skip
    async with real_app(local).run_test(size=SIZE) as pilot:
        pilot.app.suspend = contextlib.nullcontext  # type: ignore[method-assign]
        await settle(pilot)
        for answers, sets in table:
            ran.clear()
            typed = iter(answers)
            monkeypatch.setattr(
                "builtins.input", lambda prompt="", typed=typed: next(typed)
            )
            await go_to(pilot, "Forecast")
            pick(pilot, space_ui.PARAMS)
            await tap(pilot, "enter")
            # This interpreter and its own package, never an `fs` on PATH;
            # the workspace is the linked name.
            base = [sys.executable, "-I", "-c", screen.OWN_FS, "params",
                    "acme/Forecast", "--workspace", "prod"]  # fmt: skip
            assert ran == [[*base, *s] for s in sets], answers
    assert recorder.calls == []


def test_own_fs_never_imports_a_fabricsensei_folder_where_the_person_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`own_fs()` runs isolated (`-I`): a planted `fabricsensei/` in the
    working directory is never imported in place of the installed package.
    `fs version` reads no tenant: the run needs no network."""
    planted = tmp_path / "fabricsensei"
    planted.mkdir()
    marker = tmp_path / "planted-was-imported"
    (planted / "__init__.py").write_text(
        f"open({str(marker)!r}, 'w').close()\nraise SystemExit(7)\n", "utf-8"
    )
    monkeypatch.chdir(tmp_path)
    argv = screen.own_fs()
    assert argv[:3] == [sys.executable, "-I", "-c"], argv
    done = subprocess.run(
        [*argv, "--json", "version"], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert not marker.exists(), "the planted package was imported"
    assert '"version"' in done.stdout


# -- nothing moves --------------------------------------------------------------


async def test_nothing_moves_when_the_selection_or_the_data_changes(
    recorder: Gate, local: Path
) -> None:
    """With the card and its plan open, new data never swaps the card for an
    item and never moves a row. A scope change closes the plan: the gate
    gets no words, and nothing is sent."""
    async with real_app(local).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        card = await open_card(pilot, "acme", "prod")
        before = pane_lines(pilot)
        moved = s.estate.with_health(s.estate.items[0].key, None)
        s.set_estate(moved)
        await settle(pilot)
        assert s.query_one(screen.FocusView).card == card
        assert pane_lines(pilot) == before
        await open_plan(pilot, space_ui.COMMIT)
        planned = pane_lines(pilot)
        s.set_estate(fleet())
        await settle(pilot, workers=False)
        assert pane_lines(pilot) == planned and s.box is not None
        await tap(pilot, "down", workers=False)
        assert pane_lines(pilot)[: row_of(planned, "plan")] == planned[
            : row_of(planned, "plan")
        ]
        scopes = s.query_one(screen.ScopeList)
        scopes.action_move(1)
        await settle(pilot)
        assert s.box is None and not s.writing
        assert recorder.calls[-1][2] is None
        assert "✓" not in s.results[card.key].plain
        assert PROD_ID not in screen_text(pilot.app), "the card never shows an id"
    assert recorder.tenant.sent == []


async def test_the_pane_paints_again_when_its_width_moves(
    recorder: Gate, local: Path
) -> None:
    """A paint before the pane gets its open width draws the actions with no
    command column. When the width arrives, the pane paints again: the
    commands show with no new data and no key. Without it, a busy machine
    painted the card before the open width and `nothing moves` flaked."""
    async with real_app(local).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        await open_card(pilot, "acme", "prod")
        command = "fs deploy acme/prod --plan"
        assert any(command in line for line in pane_lines(pilot))
        box = s.query_one("#r-pane")
        box.styles.width = 24
        await settle(pilot)
        s.query_one(screen.FocusView).paint()  # painted at the narrow width
        await settle(pilot)
        assert not any(command in line for line in pane_lines(pilot))
        box.styles.clear_rule("width")
        box.refresh(layout=True)
        await settle(pilot)
        assert any(command in line for line in pane_lines(pilot))


def test_the_clients_screen_has_no_write_action() -> None:
    """Clients holds config writes outside the gate (ADR 0003 §7.1): no
    v0.6 write reaches it."""
    source = Path(screen.__file__).with_name("clients.py").read_text("utf-8")
    for word in ("run_write", "PaneConfirm", "radar_space", "confirm_deploy"):
        assert word not in source, word
