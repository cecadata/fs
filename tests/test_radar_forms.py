"""The v0.7 writes of the Radar pane, as locked on #154 (2026-10-14): the
two item rows, the schedule form, the access picker and the gateway
correction.

The real screen on a fake tenant: every write goes through
`cli/gate.run_write` and the real send step, behind an `httpx.MockTransport`
that answers the documented shapes of "Datasets - Get / Update Refresh
Schedule In Group", "Datasets - Get Dataset / Get Datasources / Take Over In
Group" and the "Workspace Role Assignments" calls. The picker's own read goes
through the recorded transport of `conftest.estate_client`. Every name and id
here is fictional. Nothing here sends a request, and no wait sleeps.

A confirm holds its worker open on purpose while it waits for the typed
words, so the keys typed into it settle with `workers=False`.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from textual import events

from conftest import load_rest_fixture, screen_text, settle, tap, until
from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.screens import radar as screen
from fabricsensei.cli.screens import radar_forms as forms
from fabricsensei.cli.screens import radar_writes as writes
from fabricsensei.core import gate, radar, runs
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.refresh import STATE_FAILED, STATE_OK
from fabricsensei.core.writes import access as access_write
from fabricsensei.core.writes import schedule as schedule_write
from fabricsensei.core.writes.takeover import TakeOver
from fabricsensei.fabric.client import FabricClient, RateBudgetExceededError
from test_gate import ACCOUNT, REAL_LOOKING, token_for
from test_radar_writes import (
    confirm_rows,
    go_to,
    health,
    item,
    pane_lines,
    pick,
    row_of,
)

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
SALES = "aaaaaaaa-aaaa-aaaa-aaaa-000000000301"
FORECAST = "aaaaaaaa-aaaa-aaaa-aaaa-000000000302"
GATEWAY_ID = "aaaaaaaa-aaaa-aaaa-aaaa-000000000303"
BOOK = "aaaaaaaa-aaaa-aaaa-aaaa-000000000304"
CAPACITY = "aaaaaaaa-aaaa-aaaa-aaaa-000000000305"
ANA = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a001"
TEAM = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a002"
BEN = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a004"
NEW = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a005"
ZOE = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a006"
OLD_OWNER = "ana@acme.example"
HEIGHT = 44
#: One width for each shape of the width rule's tests (#274): narrow, medium, wide.
WIDTHS = (80, 120, 160)
ROLES = f"/workspaces/{DEV_ID}/roleAssignments"

#: The models of the fake tenant: workspace, id, name.
MODELS = ((DEV_ID, SALES, "Sales"), (PROD_ID, FORECAST, "Forecast"))

#: Two data sources: one on a gateway, one in the cloud (the documented shape).
SOURCES = [
    {"datasourceType": "Sql", "datasourceId": "a1", "gatewayId": GATEWAY_ID,
     "connectionDetails": {"server": "sql.example.invalid", "database": "db"}},
    {"datasourceType": "Web", "datasourceId": "a2",
     "connectionDetails": {"url": "https://data.example.invalid"}},
]  # fmt: skip


def model_schedule() -> dict[str, Any]:
    """The documented answer of "Get Refresh Schedule In Group"."""
    return {
        "days": ["Monday", "Wednesday"], "times": ["06:00"], "enabled": True,
        "localTimeZoneId": "Eastern Standard Time", "notifyOption": "MailOnFailure",
    }  # fmt: skip


def role_rows() -> list[dict[str, Any]]:
    return copy.deepcopy(load_rest_fixture("role_assignments")["value"])


def zoe_admin() -> dict[str, Any]:
    """A second Admin: the list the picker reads in a drift case."""
    return {
        "id": ZOE,
        "principal": {"id": ZOE, "displayName": "Zoe Admin", "type": "User",
                      "userDetails": {"userPrincipalName": "zoe@acme.example"}},
        "role": "Admin",
    }  # fmt: skip


def base(workspace_id: str, model_id: str) -> str:
    return f"/v1.0/myorg/groups/{workspace_id}/datasets/{model_id}"


@dataclass
class Tenant:
    """Two workspaces, one model each, and the role assignments of `dev`. A
    send changes what it names, as the documented answers say."""

    schedule: dict[str, Any] = field(default_factory=model_schedule)
    owner: str = OLD_OWNER
    roles: list[dict[str, Any]] = field(default_factory=role_rows)
    reads: list[str] = field(default_factory=list)
    sent: list[tuple[str, str, Any]] = field(default_factory=list)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        for workspace_id, model_id, name in MODELS:
            path_of = base(workspace_id, model_id)
            if path == f"{path_of}/refreshSchedule":
                return copy.deepcopy(self.schedule)
            if path == path_of:
                return {"id": model_id, "name": name, "configuredBy": self.owner,
                        "isRefreshable": True}  # fmt: skip
            if path == f"{path_of}/datasources":
                return {"value": copy.deepcopy(SOURCES)}
            if path == f"/workspaces/{workspace_id}":
                return {"id": workspace_id, "capacityId": CAPACITY}
            if path == f"/workspaces/{workspace_id}/items":
                return {"value": [{"id": model_id, "displayName": name,
                                   "type": "SemanticModel"}]}  # fmt: skip
        if path == ROLES:
            return {"value": copy.deepcopy(self.roles)}
        raise AssertionError(f"an unplanned read: {path}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        self.sent.append((method, path, body))
        if path.endswith("/refreshSchedule"):
            self.schedule.update(body["value"])
        elif path.endswith("/Default.TakeOver"):
            self.owner = ACCOUNT
        elif method == "POST":
            principal = body["principal"]
            self.roles.append({"id": principal["id"], "role": body["role"],
                               "principal": {**principal, "displayName": "New"}})
        else:
            wanted = path.rsplit("/", 1)[1]
            for row in list(self.roles):
                if row["id"] == wanted and method == "PATCH":
                    row["role"] = body["role"]
                elif row["id"] == wanted:
                    self.roles.remove(row)
        return httpx.Response(201 if method == "POST" and "/roleAssignments" in path
                              else 200)  # fmt: skip

    def session(self, profile: Profile) -> cli_gate.Session:
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


def make_profile(**overrides: Any) -> Profile:
    fields: dict[str, Any] = {
        "name": "acme",
        "tenant_id": gate.PLACEHOLDER_TENANT,
        "writes_allowed_tenant": gate.PLACEHOLDER_TENANT,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": ACCOUNT,
        "workspace_map": {"dev": DEV_ID, "prod": PROD_ID},
        "writes": {"dev": DEV_ID, "prod": PROD_ID},
        "stage": {DEV_ID: "dev"},
        "read_only": False,
        "time_zone": "America/New_York",
    }
    return Profile(**{**fields, **overrides})


def fleet(read_only: bool = False) -> radar.Estate:
    """`dev` (stage dev): the model Sales and the notebook Nightly Load.
    `prod` (unmarked, so prod): the model Forecast."""
    dev = radar.Space(
        name="dev", id=DEV_ID, status=radar.LOADED,
        models=(item("Sales", "dev", DEV_ID, item_id=SALES, health=health(STATE_OK)),),
        runs=(item("Nightly Load", "dev", DEV_ID, runs.TYPE_NOTEBOOK, item_id=BOOK,
                   health=health(STATE_OK)),),
    )  # fmt: skip
    prod = radar.Space(
        name="prod", id=PROD_ID, status=radar.LOADED,
        models=(item("Forecast", "prod", PROD_ID, item_id=FORECAST,
                     health=health(STATE_OK)),),
    )  # fmt: skip
    client = radar.Client(
        name="acme", account=ACCOUNT, read_only=read_only, spaces=(dev, prod)
    )
    return radar.Estate((client,))


def app(profile: Profile, estate: radar.Estate) -> screen.RadarApp:
    """The real Radar on a ready estate: no snapshot, no schedule read. The
    pane holds Sales' schedule as the tenant has it."""
    radar_app = screen.RadarApp([profile])
    s = screen.RadarScreen([profile], snapshot=False)
    s.estate = estate
    s.schedules = {m.key: None for m in estate.items}
    sales = next(m for m in estate.items if m.row.name == "Sales")
    s.schedules[sales.key] = [model_schedule()]
    radar_app._screen = s
    return radar_app


@dataclass
class Bench:
    tenant: Tenant
    rest: Any


@pytest.fixture(autouse=True)
def no_real_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """No interval and no schedule timer fires on its own in these tests."""
    monkeypatch.setattr(screen, "TICK", 3600)
    monkeypatch.setattr(screen, "SCHEDULE_DELAY", 3600)


@pytest.fixture
def bench(
    config_home: Any, estate_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Bench:
    config_home.mkdir(parents=True, exist_ok=True)
    store = ProfileStore()
    store.profiles["acme"] = make_profile()
    store.save()
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    made = Bench(Tenant(), estate_client)
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


#: The key names of the characters a test types.
KEY_NAMES = {":": "colon", ",": "comma", "-": "minus", " ": "space"}


#: The keys a test names, which carry no character.
NAMED = ("enter", "escape", "up", "down", "left", "right", "backspace", "space")


async def typed(pilot: Any, *keys: str, real: bool = False) -> None:
    """Each key, with its character: a word that is no key name is typed one
    character at a time. `real` uses `pilot.press` (one test per screen,
    `docs/testing.md`); else the key is posted and settled, as `tap` does."""
    for key in keys:
        chars = [key] if key in NAMED or len(key) == 1 else list(key)
        for char in chars:
            name = KEY_NAMES.get(char, char)
            if real:
                await pilot.press(name)
            else:
                character = " " if name == "space" else None
                if name not in NAMED:
                    character = char
                pilot.app.post_message(events.Key(name, character))
            await settle(pilot, workers=False)


async def opened(pilot: Any, name: str, kind: str) -> radar.Model:
    """`⏎` on the row `kind` of the item `name`."""
    model = await go_to(pilot, name)
    pick(pilot, kind)
    await tap(pilot, "enter", workers=False)
    return model


async def planned(pilot: Any) -> writes.Confirm | None:
    """Rest until the plan of the write that started is in the pane, or the
    write ended. The worker stays open while the confirm waits."""
    s = pilot.app.screen
    await until(pilot, lambda: s.confirm is not None or not s.writing)
    return s.confirm


async def picker(
    pilot: Any, scope: tuple[int, int] = (0, 0)
) -> forms.AccessForm | None:
    """`⏎` on a workspace of the scope list (its card), then `⏎` on the
    card's `Change access` row, and the members read."""
    s = pilot.app.screen
    scopes = s.query_one(screen.ScopeList)
    scopes.focus()
    scopes.s = scopes.scopes.index(scope) - 1
    scopes.action_move(1)
    await settle(pilot)
    await pilot.press("enter")
    await settle(pilot)
    pane = s.query_one(screen.FocusView)
    assert pane.card is not None, "the workspace card"
    pane.k = next(n for n, row in enumerate(pane.acts()) if row[2] == forms.ACCESS)
    await tap(pilot, "enter")
    return s.access


def text_of(pilot: Any) -> str:
    return "\n".join(pane_lines(pilot))


# -- the rows -----------------------------------------------------------------


async def test_the_two_v07_rows_sit_above_details_on_one_row_for_every_item(
    bench: Bench,
) -> None:
    """`Change schedule` and `Take over` sit under the four rows of v0.5,
    above `Details as JSON` and `Back`, on one screen row for every item. A
    run item shows `Take over` dim, `models only`, and it cannot be picked."""
    table = [
        # (item, the reason of `Take over`, or None when it can be picked)
        ("Sales", None),
        ("Nightly Load", forms.MODELS_ONLY),
        ("Forecast", None),
    ]
    async with app(make_profile(), fleet()).run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        placed: set[tuple[int, int]] = set()
        for name, reason in table:
            model = await go_to(pilot, name)
            rows = screen.actions_for(model)
            labels = [label for label, _, _ in rows]
            assert len(rows) == screen.ACTION_ROWS, name
            # Under the two rows of v0.6 (#149), above the tail.
            rebind = labels.index("Rebind a report")
            new = [forms.LABEL_SCHEDULE, forms.LABEL_TAKEOVER]
            assert labels[rebind + 1 : rebind + 3] == new, name
            tail = "Back" if model.is_run else "Details as JSON"
            assert labels[rebind + 3] == tail, name
            kinds = {label: kind for label, _, kind in rows}
            assert writes.pickable(kinds[forms.LABEL_SCHEDULE]), name
            assert writes.pickable(kinds[forms.LABEL_TAKEOVER]) is (reason is None)
            lines = pane_lines(pilot)
            ys = (
                row_of(lines, forms.LABEL_SCHEDULE),
                row_of(lines, forms.LABEL_TAKEOVER),
            )
            placed.add(ys)
            take = lines[ys[1]].split(forms.LABEL_TAKEOVER, 1)[1].strip()
            assert (take == reason) if reason else (take != forms.MODELS_ONLY), name
        assert len(placed) == 1, "the two rows sit on one screen row for every item"
    assert bench.tenant.reads == [] and bench.tenant.sent == []


# -- the schedule form --------------------------------------------------------


async def test_an_open_form_survives_a_resize(bench: Bench) -> None:
    """The width rule moves no widget (#274): the schedule form of an item
    that is not the first row stays open on it, with its rows, through
    wide → narrow → medium → wide. Nothing is read or sent."""
    async with app(make_profile(), fleet()).run_test(size=(160, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        table = s.query_one(screen.ModelTable)
        model = await opened(pilot, "Sales", forms.SCHEDULE)
        assert table.get_row_index(model.key) > 0, "the control: not the first row"
        form = s.form
        assert form is not None and form.key_of == model.key
        def words() -> list[str]:
            # The pane's rows with words, wherever the shape puts the pane.
            return [line.strip() for line in pane_lines(pilot) if line.strip()]

        def block() -> list[str]:
            # The form's rows: from its title to its key line.
            rows = words()
            top = next(n for n, row in enumerate(rows) if row == "change schedule")
            end = next(n for n, row in enumerate(rows) if row.startswith("↑↓ ←→ space"))
            return rows[top : end + 1]

        lines = block()
        assert any(row.startswith("times") for row in lines)
        for width in (60, 120, 160, 80):
            await pilot.resize_terminal(width, HEIGHT)
            await settle(pilot, workers=False)
            assert s.form is form, width
            assert block() == lines, width
    assert bench.tenant.reads == [] and bench.tenant.sent == []


async def test_the_schedule_form_takes_the_block_and_nothing_moves(
    bench: Bench,
) -> None:
    """The form takes the rows of the action block under the facts: on/off,
    the days, the times and the profile's zone, filled from the schedule the
    pane holds. New data keeps the form and every row where it was; another
    item closes it. Nothing is read or sent."""
    async with app(make_profile(), fleet()).run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for name, want in (
            ("Sales", ["› on     on", "days   Mo Tu We Th Fr Sa Su", "times  06:00",
                       "zone   America/New_York · profile"]),
            ("Nightly Load", ["› on     off · not read", "times  none"]),
        ):  # fmt: skip
            model = await go_to(pilot, name)
            before = pane_lines(pilot)
            title, owner = row_of(before, "actions"), row_of(before, "owner")
            await opened(pilot, name, forms.SCHEDULE)
            lines = pane_lines(pilot)
            assert s.form is not None and s.form.key_of == model.key, name
            assert row_of(lines, "change schedule") == title, name
            assert row_of(lines, "↑↓ ←→ space") == title + writes.BLOCK_ROWS, name
            assert lines[owner] == before[owner], "the facts stay"
            for word in want:
                assert any(line.strip().startswith(word) for line in lines), word
            assert forms.LABEL_SCHEDULE not in "\n".join(lines[title:]), name
            # New data: the form stays, every row of it where it was.
            s.set_estate(s.estate.with_health(model.key, health(STATE_FAILED)))
            await settle(pilot)
            again = pane_lines(pilot)
            assert s.form is not None and again[title:] == lines[title:], name
            # Another item: the form is for one item only.
            other = next(m for m in s.estate.items if m.key != model.key)
            table = s.query_one(screen.ModelTable)
            table.move_cursor(row=table.get_row_index(other.key))
            await settle(pilot)
            assert s.form is None and row_of(pane_lines(pilot), "actions") == title
    assert bench.tenant.reads == [] and bench.tenant.sent == []


async def test_the_form_says_what_keeps_it_from_a_plan(bench: Bench) -> None:
    """`⏎` plans nothing while the form is wrong: one `⚠` line on the
    form's note row says what to fix, and no write starts."""
    clear = ["down", "down", *["backspace"] * 5]
    table = [
        (["enter"], forms.NOTHING_CHANGED),
        ([*clear, "enter"], forms.TYPE_TIME),
        ([*clear, "7:15", "enter"], "7:15 · a time starts on :00 or :30"),
        ([*clear, "25:00", "enter"], "25:00 is not a time · type 06:00"),
        (["down", "space", "right", "right", "space", "enter"], forms.PICK_DAY),
    ]
    async with app(make_profile(), fleet()).run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for keys, note in table:
            await opened(pilot, "Sales", forms.SCHEDULE)
            await typed(pilot, *keys)
            assert s.form is not None and s.form.note == note, keys
            assert f"⚠ {note}" in text_of(pilot), keys
            assert not s.writing and s.confirm is None, keys
            await typed(pilot, "escape")
            assert s.form is None, keys
    assert bench.tenant.reads == [] and bench.tenant.sent == []


# -- the plan -----------------------------------------------------------------


REACHES_SCHEDULE = "ana: the model owner, who gets the refresh failure mail"
REACHES_TAKEOVER = "ana: no longer the owner"


# 40 too: under `layout.TINY` the frame is gone and the plan has less room.
@pytest.mark.parametrize("width", (40, *WIDTHS))
async def test_enter_plans_through_the_gate_with_the_reaches_line_pinned(
    bench: Bench, width: int
) -> None:
    """`⏎` swaps the form for the plan and the typed fields of v0.5. The
    `reaches` line sits under the head line and stays there while the plan
    scrolls. The typed words send the one request; the pane says the end.
    A schedule change that ended done reads that item's schedule once more:
    one fresh GET, which the pane then shows. A take over reads nothing."""
    after = {**model_schedule(), "times": ["18:30"]}
    table = [
        # (item, row, keys into the form, reaches, the plan scrolls, the
        # request sent, the reads after it)
        ("Sales", forms.SCHEDULE,
         ["down", "down", *["backspace"] * 5, "18:30", "enter"], REACHES_SCHEDULE,
         True,
         ("PATCH", f"{base(DEV_ID, SALES)}/refreshSchedule",
          {"value": {"days": ["Monday", "Wednesday"],
                     "times": ["18:30"],
                     "localTimeZoneId": "Eastern Standard Time"}}),
         [f"{base(DEV_ID, SALES)}/refreshSchedule"]),
        ("Sales", forms.TAKEOVER, [], REACHES_TAKEOVER, False,
         ("POST", f"{base(DEV_ID, SALES)}/Default.TakeOver", None), []),
    ]  # fmt: skip
    async with app(make_profile(), fleet()).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for name, kind, keys, reaches, scrolls, request, reads in table:
            bench.tenant = Tenant()
            bench.rest.requests.clear()
            bench.rest.queue(200, body=after)
            await opened(pilot, name, kind)
            await typed(pilot, *keys, real=True)
            confirm = await planned(pilot)
            assert confirm is not None, s.results
            lines = pane_lines(pilot)
            title = row_of(lines, "confirm")
            assert lines[title + 1].strip().startswith("plan · stage dev"), kind
            pinned = lines[title + 2]
            assert pinned.strip().startswith(f"reaches  {reaches[:20]}"), kind
            assert confirm.plan.draft.reaches.startswith(reaches), kind
            assert ("↑↓ more" in lines[title + 1]) is scrolls, kind
            await typed(pilot, *["down"] * len(writes.plan_rows(confirm.plan)))
            assert (confirm.top > 0) is scrolls, kind
            assert pane_lines(pilot)[title + 2] == pinned, "reaches stays pinned"
            assert bench.tenant.sent == [], kind
            await typed(pilot, "dev", "enter", real=True)
            await settle(pilot)
            assert bench.tenant.sent == [request], kind
            assert "✓ done and verified · journal row" in text_of(pilot), kind
            assert s.confirm is None and s.form is None and not s.writing
            assert [r.url.path for r in bench.rest.requests] == reads, kind
            # The schedule the pane holds is the tenant's now: read back after
            # the change, and kept as it is after a take over.
            sales = next(m for m in s.estate.items if m.row.name == name)
            held = s.schedules[sales.key]
            assert held is not None and list(held[0]["times"]) == ["18:30"], kind
            bench.rest.scripted.clear()


async def test_the_take_over_plan_says_to_check_the_gateway_binding(
    bench: Bench,
) -> None:
    """The correction of the #154 lock: a model on a gateway gets `⚠ check
    the gateway binding …`, never "the gateway unbinds"."""
    async with app(make_profile(), fleet()).run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        await opened(pilot, "Sales", forms.TAKEOVER)
        confirm = await planned(pilot)
        assert confirm is not None
        seen: list[str] = []
        for _ in range(len(writes.plan_rows(confirm.plan))):
            seen += pane_lines(pilot)
            await typed(pilot, "down")
        shown = "\n".join(seen)
        assert "⚠ check the gateway binding" in shown
        assert any("binding" in w for w in confirm.plan.draft.warnings)
        assert "unbind" not in shown and not any(
            "unbind" in w for w in confirm.plan.draft.warnings
        )
        await typed(pilot, "escape")
        await settle(pilot)
        assert s.confirm is None and bench.tenant.sent == []


# The plan that scrolls on a short terminal: `test_radar_writes.py` holds it
# for every plan (`long_plan`), at the 15 rows of the block.


@pytest.mark.parametrize("width", WIDTHS)
async def test_esc_leaves_the_whole_write_and_sends_nothing(
    bench: Bench, width: int
) -> None:
    """`esc` in a form closes it: no plan, no read. `esc` in the confirm
    leaves the write: nothing is sent, and the pane says so."""
    async with app(make_profile(), fleet()).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for where in ("form", "confirm"):
            bench.tenant = Tenant()
            model = await opened(pilot, "Sales", forms.SCHEDULE)
            if where == "confirm":
                clear = ["down", "down", *["backspace"] * 5]
                await typed(pilot, *clear, "07:00", "enter")
                assert await planned(pilot) is not None
            await typed(pilot, "escape")
            await settle(pilot)
            assert s.form is None and s.confirm is None and not s.writing, where
            assert bench.tenant.sent == [], where
            assert forms.LABEL_SCHEDULE in text_of(pilot), "the actions are back"
            if where == "form":
                assert bench.tenant.reads == [] and model.key not in s.results
            else:
                assert s.results[model.key].plain == f"✗ {cli_gate.LEFT}"
        # The same for the access picker.
        for where in ("picker", "confirm"):
            bench.tenant = Tenant()
            form = await picker(pilot)
            assert form is not None and form.members is not None, where
            if where == "confirm":
                await typed(pilot, "down", "right", "enter")
                assert await planned(pilot) is not None
                await typed(pilot, "escape")
                await settle(pilot)
                assert s.results[form.key_of].plain == f"✗ {cli_gate.LEFT}"
                assert forms.ENDED_KEYS in text_of(pilot), "the picker takes no key"
            await typed(pilot, "escape")
            await settle(pilot)
            assert s.access is None and s.confirm is None and not s.writing, where
            assert bench.tenant.sent == [], where
            # Back to the card's actions: the card stays in the pane.
            assert forms.LABEL_ACCESS in text_of(pilot), where
            assert s.query_one(screen.FocusView).card is not None, where


# -- the access picker --------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
async def test_the_access_picker_changes_one_role_or_adds_one_member(
    bench: Bench, width: int
) -> None:
    """The picker lists the role assignments. `←→` cycles the role of the row
    (`remove` too), and the `+ add` row takes an object id, `space` its type.
    `⏎` plans the one change through the gate, with who it reaches."""
    table = [
        # (keys in the picker, reaches, the request sent)
        (["down", "right"], "every member of Data Team (group)",
         ("PATCH", f"{ROLES}/{TEAM}", {"role": "Contributor"})),
        (["down", "down", "down", "right"], "Ben Viewer (user)",
         ("DELETE", f"{ROLES}/{BEN}", None)),
        (["up", NEW, "space", "left"],
         f"every member of the group {NEW} — fs reads no name before the add",
         ("POST", ROLES, {"principal": {"id": NEW, "type": "Group"},
                          "role": "Contributor"})),
    ]  # fmt: skip
    async with app(make_profile(), fleet()).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for keys, reaches, request in table:
            bench.tenant = Tenant()
            form = await picker(pilot)
            assert form is not None, keys
            lines = text_of(pilot)
            for word in ("change access", "Ana Admin", "Data Team · group",
                         "Ben Viewer", "+ add", forms.ACCESS_KEYS):  # fmt: skip
                assert word in lines, word
            await typed(pilot, *keys, "enter")
            confirm = await planned(pilot)
            assert confirm is not None, s.results
            assert confirm.plan.draft.reaches == reaches, keys
            pinned = pane_lines(pilot)[row_of(pane_lines(pilot), "confirm") + 2]
            assert pinned.strip().startswith("reaches  "), keys
            await typed(pilot, "dev", "enter")
            await settle(pilot)
            assert bench.tenant.sent == [request], keys
            assert "✓ done and verified" in s.results[form.key_of].plain, keys
            assert "✓ done and verified" in text_of(pilot), keys
            await typed(pilot, "escape")


async def test_the_last_admin_is_dim_and_a_plan_that_leaves_none_has_no_field(
    bench: Bench,
) -> None:
    """The only Admin's row is dim, `last admin`, and takes no role. When
    the list changed after the picker read it, the gate refuses the plan:
    `✗ refused last admin · add one first`, and no field to type."""
    async with app(make_profile(), fleet()).run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        form = await picker(pilot)
        assert form is not None
        ana = next(line for line in pane_lines(pilot) if "Ana Admin" in line)
        assert ana.rstrip().endswith(forms.LAST_ADMIN)
        await typed(pilot, "right", "left", "enter")
        assert form.pick is None and form.note == forms.PICK_ROLE
        await typed(pilot, "right")
        assert form.note == forms.LAST_ADMIN_NOTE
        assert f"⚠ {forms.LAST_ADMIN_NOTE}" in text_of(pilot)
        # Nothing moves on new data: the picker holds the pane.
        held = pane_lines(pilot)
        s.set_estate(s.estate.with_health(s.estate.items[0].key, health(STATE_FAILED)))
        await settle(pilot)
        assert pane_lines(pilot) == held
        await typed(pilot, "escape")
        # Drift: the picker reads two admins, the plan finds one.
        bench.rest.queue(200, body={"value": [*role_rows(), zoe_admin()]})
        form = await picker(pilot)
        assert forms.LAST_ADMIN not in text_of(pilot)
        await typed(pilot, "right", "enter")
        assert await planned(pilot) is None
        await settle(pilot)
        shown = text_of(pilot)
        assert s.confirm is None and not s.writing
        assert "✗ refused last admin · add one first" in shown
        assert writes.ASK_WORKSPACE not in shown and "▌" not in shown
        assert bench.tenant.sent == []


# -- the gate -----------------------------------------------------------------


async def test_a_refused_client_gets_no_form_no_read_and_no_plan(
    bench: Bench,
) -> None:
    """The write opt-in, then the profile flag, before any form, any read and
    any plan: one `✗` line, and the tenant is never called."""
    allow = "writes are not allowed for this client"
    table = [
        # (profile, the estate's flag, words of the refusal)
        (make_profile(tenant_id=REAL_LOOKING), False, allow),
        (make_profile(writes_allowed_tenant=""), False, allow),
        (make_profile(read_only=True), True, "is read-only"),
        (make_profile(), True, "is read-only"),
        (make_profile(name="other"), False, "acme has no profile on this machine"),
    ]
    for profile, flag, words in table:
        async with app(profile, fleet(flag)).run_test(size=(140, HEIGHT)) as pilot:
            await settle(pilot)
            s = pilot.app.screen
            for kind in (forms.SCHEDULE, forms.TAKEOVER):
                model = await opened(pilot, "Sales", kind)
                await settle(pilot)
                assert s.form is None and s.confirm is None and not s.writing, kind
                assert words in s.results[model.key].plain, (words, kind)
            # `Change access` on the card: no picker, no read of the members.
            assert await picker(pilot) is None, words
            assert words in s.results[f"space:acme/{DEV_ID}"].plain, words
            assert "plan ·" not in text_of(pilot), words
        assert bench.tenant.reads == [] and bench.tenant.sent == [], words
        assert bench.rest.requests == [], words


@pytest.mark.parametrize("width", WIDTHS)
async def test_every_v07_write_goes_through_run_write_with_the_pane_confirm(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """The form, the take over and the picker each hand one write type to
    `cli/gate.run_write`, with the pane's own `PaneConfirm`: no write of the
    screen plans or sends by itself."""
    calls: list[tuple[Any, Any]] = []

    def recorder(write: Any, target: gate.Target, **kwargs: Any) -> int:
        calls.append((write, kwargs.get("screen")))
        return 2

    monkeypatch.setattr(cli_gate, "run_write", recorder)
    async with app(make_profile(), fleet()).run_test(size=(width, HEIGHT)) as pilot:
        await settle(pilot)
        await opened(pilot, "Sales", forms.SCHEDULE)
        await typed(pilot, "down", "down", "backspace", "backspace", "backspace",
                    "backspace", "backspace", "09:30", "enter")  # fmt: skip
        await settle(pilot)
        await opened(pilot, "Sales", forms.TAKEOVER)
        await settle(pilot)
        # A schedule nobody read: `⏎` on the form as it opened (off) plans
        # turning it off, never `nothing changed yet`.
        await opened(pilot, "Nightly Load", forms.SCHEDULE)
        await typed(pilot, "enter")
        await settle(pilot)
        await picker(pilot)
        await typed(pilot, "down", "right", "enter")
        await settle(pilot)
    kinds = [type(write) for write, _ in calls]
    assert kinds == [schedule_write.ChangeSchedule, TakeOver,
                     schedule_write.ChangeSchedule,
                     access_write.AccessChange]  # fmt: skip
    assert calls[2][0].wanted == schedule_write.Wanted(on=False)
    assert all(type(confirm) is writes.PaneConfirm for _, confirm in calls)
    schedule = calls[0][0]
    assert schedule.wanted == schedule_write.Wanted(on=True, days=(0, 2),
                                                    times=("09:30",))  # fmt: skip
    assert schedule.profile_zone == "America/New_York"
    assert calls[3][0].params["role"] == "Contributor"
    assert bench.tenant.reads == [] and bench.tenant.sent == []


async def test_the_member_read_checks_the_budget_before_each_page_and_says_why(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picker reads the members only while the budget has room above its
    floor, checked before each page. A held or failed read opens no picker
    rows: the head says `members not read`, the result line says why, and
    the picker takes no key but `esc`."""
    first = {"value": role_rows()[:2], "continuationToken": "2"}
    table = [
        # (budget checks that pass, answers queued, requests, the reason,
        # the read stops on the budget after the check passed)
        (0, [], 0, "call budget spent", False),
        (1, [(200, first)], 1, "call budget spent", False),
        (9, [(404, {})], 1, "GET", False),
        (9, [], 0, "call budget spent", True),
    ]
    real_read = FabricClient.read_path

    def out_of_budget(self: Any, path: str) -> Any:
        raise RateBudgetExceededError("the window is spent")

    async with app(make_profile(), fleet()).run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        for passes, answers, requests, why, stops in table:
            monkeypatch.setattr(
                FabricClient, "read_path", out_of_budget if stops else real_read
            )
            left = [passes]

            def budget(
                client: Any, calls: int = 1, left: list[int] = left
            ) -> screen.PollBreak:
                left[0] -= 1
                if left[0] >= 0:
                    return screen.PollBreak()
                return screen.PollBreak(budget_until=screen.datetime.now(screen.UTC))

            monkeypatch.setattr(screen, "_budget_break", budget)
            bench.rest.requests.clear()
            bench.rest.scripted.clear()
            for status, body in answers:
                bench.rest.queue(status, body=body)
            form = await picker(pilot)
            assert form is not None and form.members is None and form.closed, why
            assert len(bench.rest.requests) == requests, why
            line = s.results[form.key_of].plain
            assert line.startswith("✗ the members could not be read: "), line
            assert why in line, (why, line)
            shown = text_of(pilot)
            assert forms.NOT_READ_HEAD in shown and forms.READING not in shown, why
            await typed(pilot, "down", "right", "enter")
            assert not s.writing and s.confirm is None, why
            await typed(pilot, "escape")
    assert bench.tenant.reads == [] and bench.tenant.sent == []


async def test_a_held_budget_keeps_the_schedule_after_a_change(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-back after a done schedule change checks the budget first.
    Held, or stopped by the budget after the check passed, it sends no
    request, the client pauses, and the pane keeps the schedule it had:
    never blank."""
    held = screen.PollBreak(budget_until=screen.datetime.now(screen.UTC))

    def out_of_budget(self: Any, *args: Any) -> Any:
        raise RateBudgetExceededError("the window is spent")

    for stops in (False, True):
        bench.tenant = Tenant()
        if stops:
            monkeypatch.setattr(
                screen, "_budget_break", lambda c, calls=1: screen.PollBreak()
            )
            monkeypatch.setattr(FabricClient, "refresh_schedule", out_of_budget)
        else:
            monkeypatch.setattr(screen, "_budget_break", lambda c, calls=1: held)
        profile = make_profile()
        async with app(profile, fleet()).run_test(size=(140, HEIGHT)) as pilot:
            await settle(pilot)
            s = pilot.app.screen
            model = await opened(pilot, "Sales", forms.SCHEDULE)
            await typed(pilot, "down", "down", *["backspace"] * 5, "18:30", "enter")
            assert await planned(pilot) is not None
            await typed(pilot, "dev", "enter")
            await settle(pilot)
            assert "✓ done and verified" in s.results[model.key].plain, stops
            assert bench.rest.requests == [], stops
            assert s.schedules[model.key] == [model_schedule()], stops
            assert s.paused.get("acme") == "call budget spent", stops


def test_a_plan_with_a_reaches_line_keeps_the_rows_of_the_block() -> None:
    """With or without its pinned `reaches` line, short or long, the confirm
    is exactly `BLOCK_ROWS` rows, and the key line is its last."""
    profile = make_profile()
    for reaches, changes in (("", 0), ("", 9), ("ana", 0), ("ana", 1), ("ana", 9)):
        draft = gate.Draft(
            does="change values",
            changes=tuple(gate.Change(f"value {n}", "a", "b") for n in range(changes)),
            requests=(gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/x"),),
            reaches=reaches,
        )
        plan = gate.Plan("x.y", gate.Target(profile, "dev"), {}, draft, "d")
        rows = confirm_rows(writes.Confirm("k", plan))
        assert len(rows) == writes.BLOCK_ROWS, (reaches, changes)
        assert rows[-1] == writes.CONFIRM_KEYS, (reaches, changes)
        assert rows[1].startswith("reaches  ana") is bool(reaches), (reaches, changes)


# -- the fictional fleet ------------------------------------------------------


async def test_the_fictional_fleet_opens_the_forms_and_plans_nothing(
    config_home: Any,
) -> None:
    """`FS_PROTOTYPE_FICTIONAL=1`: the schedule form and the access picker
    open on the fictional fleet, with its last admin dim. `⏎` plans nothing,
    and the hint line says so. `Take over` has no tenant to write to."""
    fictional = screen.RadarApp([], fictional=True)
    async with fictional.run_test(size=(140, HEIGHT)) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        # A model of a client that may write, whose schedule is on: `space`
        # turns it off, a change to plan.
        writable = {c.name for c in s.estate.clients if not c.read_only}
        model = next(
            m
            for m in s.estate.items
            if not m.is_run
            and m.client in writable
            and (s.schedules.get(m.key) or [{}])[0].get("enabled")
        )
        ci = next(n for n, c in enumerate(s.estate.clients) if c.name == model.client)
        await opened(pilot, model.row.name, forms.SCHEDULE)
        assert s.form is not None
        await typed(pilot, "space", "enter")
        hint = str(s.query_one("#r-hint").render())
        assert s.form is not None and hint == screen.FORM_FICTIONAL
        await typed(pilot, "escape")
        await opened(pilot, model.row.name, forms.TAKEOVER)
        assert "fictional fleet · no link" in str(s.query_one("#r-hint").render())
        form = await picker(pilot, (ci, 0))
        assert form is not None and form.members is not None and form.admins == 1
        assert forms.LAST_ADMIN in text_of(pilot)
        await typed(pilot, "down", "right", "enter")
        assert not s.writing and s.confirm is None
        assert str(s.query_one("#r-hint").render()) == screen.FORM_FICTIONAL
        assert "ana@" not in screen_text(pilot.app)
