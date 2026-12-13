"""Radar checks (ADR 0004 §6, #132) — one speed, diff checks, tenants spread.

The planner is pure. The cost of a check is counted in calls on a recorded
transport and a fake clock: nothing sleeps, no number depends on the machine.
"""

from __future__ import annotations

import re
import shutil
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from conftest import FIXTURE_TOKEN, RecordedRest, load_rest_fixture, settle
from fabricsensei.cli import app as cli_app
from fabricsensei.cli import status as status_cmd
from fabricsensei.cli import watch
from fabricsensei.cli.screens import radar as screen
from fabricsensei.cli.screens import start
from fabricsensei.cli.watch import (
    WorkspaceLoad,
    load_history,
    load_run_history,
    load_workspace,
)
from fabricsensei.core import board, budget, checks, radar
from fabricsensei.core.profiles import ProfileError, ProfileStore
from fabricsensei.core.refresh import (
    STATE_OK,
    STATE_RUNNING,
    RefreshHealth,
    RefreshRun,
)
from fabricsensei.core.runs import is_run_item
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import DEFAULT_CALL_LIMIT, FabricClient

SIZE = (160, 44)
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"
MODELS = 40  # a wide workspace
MONDAY = datetime(2026, 9, 7, 5, 0, tzinfo=UTC)
EVERY_DAY = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
SLOT = "05:20"


def daily(hhmm: str) -> list[dict]:
    return [
        {"enabled": True, "days": EVERY_DAY, "times": [hhmm], "localTimeZoneId": "UTC"}
    ]


class FakeClock:
    """A clock the test moves by hand, shared by the screen and the REST client.

    The snapshot cache, the rate ledger and the check clock must agree: a test
    that moved only one would measure a cache that never expires.
    """

    def __init__(self) -> None:
        self.now = datetime.now(UTC).replace(microsecond=0)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def __call__(self) -> datetime:
        return self.now


class WideEstate(RecordedRest):
    """A recorded workspace of forty models, built here: only the count matters.

    The first `fired` models have a schedule, the others answer `404` as a
    model with no schedule does. The first `runs` history reads say "running".
    """

    def __init__(self, fired: int = 0, runs: int = 0, models: int = MODELS) -> None:
        super().__init__()
        self.fired, self.runs, self.models = fired, runs, models
        #: The first `failing` models answer `500` to a schedule read.
        self.failing = 0
        #: When true, the tenant is down: every read answers `500`.
        self.down = False
        self._history = load_rest_fixture("refresh_history")
        #: When set, what every schedule read answers: a response, or an
        #: exception the transport raises.
        self.schedule = None

    def handle(self, request):
        self.requests.append(request)
        path = request.url.path.rstrip("/")
        if self.scripted:
            return self.scripted.pop(0)
        if self.down:
            return httpx.Response(500, json={})
        if path.endswith("/refreshSchedule") and self.schedule is not None:
            answer = self.schedule()
            if isinstance(answer, Exception):
                raise answer
            return answer
        if path.endswith("/refreshSchedule"):
            if int(path.split("/")[-2].split("-")[-1]) < self.failing:
                return httpx.Response(500, json={})
            if int(path.split("/")[-2].split("-")[-1]) < self.fired:
                return httpx.Response(200, json=daily(SLOT)[0])
            return httpx.Response(404, json={})
        if path.endswith("/refreshes"):
            if not self.runs:
                return httpx.Response(200, json=self._history)
            self.runs -= 1
            run = {
                "requestId": "r",
                "status": "Unknown",
                "refreshType": "Scheduled",
                "startTime": "2026-09-07T05:00:00Z",
            }
            return httpx.Response(200, json={"value": [run]})
        ids = [f"model-{index:03d}" for index in range(self.models)]
        if path.endswith("/items"):
            rows = [
                {
                    "id": i,
                    "displayName": f"Model {i[-3:]}",
                    "type": "SemanticModel",
                    "workspaceId": PROD_WS,
                }
                for i in ids
            ]
        elif path.endswith("/datasets"):
            rows = [{"id": i, "configuredBy": "operator@example.invalid"} for i in ids]
        elif path.endswith("/reports"):
            rows = []
        elif path.endswith("/v1/workspaces"):
            # Read after a 401 of the Power BI API: is it a personal workspace?
            rows = [{"id": PROD_WS, "type": "Workspace"}]
        else:
            raise AssertionError(f"no recorded response for {path}")
        return httpx.Response(200, json={"value": rows})


#: The job history fixture of each run item of `items_run_items`, by the last
#: digit of its id.
RUN_FIXTURES = ("notebook", "pipeline", "dataflow", "spark_job", "copy_job")


class RunEstate(RecordedRest):
    """A recorded workspace of one model and one run item of each type.

    `refused` holds the fixture names of the run items whose job history the
    tenant answers with `403`.
    """

    def __init__(self) -> None:
        super().__init__()
        self.refused: set[str] = set()

    def handle(self, request):
        path = request.url.path.rstrip("/")
        if path.endswith("/items"):
            body = load_rest_fixture("items_run_items")
        elif path.endswith("/instances"):
            name = RUN_FIXTURES[int(path.split("/")[-3][-1]) - 1]
            if name in self.refused:
                self.requests.append(request)
                return httpx.Response(403, json={})
            body = load_rest_fixture(f"job_instances_{name}")
        elif path.endswith("/schedules"):
            body = load_rest_fixture("job_schedules")
        else:
            return super().handle(request)
        self.requests.append(request)
        return httpx.Response(200, json=body)


def calls(requests) -> list[str]:
    """The last word of the path of each call, in the order they were sent."""
    return [request.url.path.rstrip("/").rsplit("/", 1)[-1] for request in requests]


def _install(monkeypatch: pytest.MonkeyPatch, rest: RecordedRest) -> FakeClock:
    """Point every estate read at `rest`, on one shared fake clock.

    The retry backoff gets a no-op sleep: the retries still run, nothing waits.
    """
    clock = FakeClock()

    def opener(
        profile, *, fresh: bool = False, cached_only: bool = False, token_provider=None
    ):
        return FabricClient(
            profile,
            fresh=fresh,
            cached_only=cached_only,
            token_provider=token_provider or (lambda: FIXTURE_TOKEN),
            transport=rest.transport,
            clock=clock,
            sleep=lambda seconds: None,
        )

    monkeypatch.setattr(estate_port, "open_client", opener)
    return clock


@pytest.fixture(autouse=True)
def no_real_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one speed ticks on real time. Each test here counts calls, so a
    tick on a slow runner would add a read: a test that needs it calls
    `_tick()` by hand.

    The pane reads the schedule of the row under the cursor after
    `SCHEDULE_DELAY` of real time, in an exclusive worker. On a slow runner
    that timer fires inside a test: it adds a read, and it cancels a read the
    test started with `_start_schedule()`, so `settle` raises
    `WorkerCancelled`. A test that needs a schedule read starts it by hand."""
    monkeypatch.setattr(screen, "TICK", 3600)
    monkeypatch.setattr(screen, "SCHEDULE_DELAY", 3600)


@pytest.fixture
def home(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    # What a process remembers of failed schedule reads starts empty each test.
    monkeypatch.setattr(screen, "_SCHEDULE_FAILED", set())
    return config_home


@pytest.fixture
def prod(home: Path):
    """The acme profile, watching the wide workspace only."""
    return replace(ProfileStore.load().profiles["acme"], watch={"prod": PROD_WS})


def model(name: str, state: str) -> radar.Model:
    run = RefreshRun(
        id="1", state=state, refresh_type="Scheduled", start_utc=MONDAY, end_utc=MONDAY
    )
    row = board.ItemRow(
        name=name,
        type=board.TYPE_SEMANTIC_MODEL,
        item_id=f"id-{name}",
        workspace="prod",
        workspace_id="w-prod",
        state=state,
    )
    return radar.Model(
        client="acme",
        row=row,
        health=RefreshHealth(latest=run, states=(state,), runs=1, durations=(1.0,)),
    )


def space(*models: radar.Model, checked: datetime | None = MONDAY) -> radar.Space:
    status = radar.LOADED if checked else radar.UNCACHED
    return radar.Space("prod", "w-prod", models, status=status, checked=checked)


def kinds(requests) -> dict[str, int]:
    """Calls by kind: lists, histories, schedules."""
    out = {"lists": 0, "histories": 0, "schedules": 0}
    for request in requests:
        path = request.url.path.rstrip("/")
        if path.endswith("/refreshes"):
            out["histories"] += 1
        elif path.endswith("/refreshSchedule"):
            out["schedules"] += 1
        else:
            out["lists"] += 1
    return out


def checked(profile, client, now, *, full: bool):
    """One check, and the client as that check left it."""
    spaces, pause, schedules = screen.check_client(profile, client, now, full=full)
    after = radar.Client(name=client.name, spaces=tuple(s for _, s in spaces))
    return after, pause, schedules


# -- the planner (pure) -----------------------------------------------------


def test_a_check_asks_only_about_running_fired_and_never_checked_models() -> None:
    rows, hour = daily("06:00"), timedelta(hours=1)
    assert checks.fired(rows, MONDAY, MONDAY + 2 * hour)
    assert not checks.fired(rows, MONDAY + 2 * hour, MONDAY + 3 * hour)
    assert not checks.fired(None, MONDAY, MONDAY + 48 * hour), "unknown never fires"
    assert not checks.fired([{"enabled": False}], MONDAY, MONDAY + 48 * hour)

    now = MONDAY + timedelta(minutes=30)
    names = ("Sales", "Fired", "Quiet")
    seen = space(model("Stock", STATE_RUNNING), *(model(n, STATE_OK) for n in names))
    schedules = {"id-Fired": daily(SLOT), "id-Quiet": daily("12:00"), "id-Sales": None}
    assert checks.due(seen, schedules, now) == ["id-Stock", "id-Fired"]
    # Slot 04:55, check at 05:00: the run had not started. SLACK covers it.
    assert checks.due(space(model("Late", STATE_OK)), {"id-Late": daily("04:55")}, now)
    never = space(model("Sales", STATE_OK), checked=None)
    assert checks.due(never, {}, MONDAY) == ["id-Sales"]


def test_tenants_are_spread_and_a_full_check_turns_every_four_hours() -> None:
    every = checks.interval(30)
    ten = [f"client{n}" for n in range(10)]
    times = sorted(checks.schedule(ten, {}, MONDAY, every).values())
    assert min(times) > MONDAY, "opening starts no check: the soonest is a gap away"
    assert all(b - a >= checks.MIN_GAP for a, b in zip(times, times[1:], strict=False))
    assert max(times) <= MONDAY + every
    # Ten tenants checked in the same minute are spread again.
    again = checks.schedule(ten, dict.fromkeys(ten, MONDAY), MONDAY, every)
    assert len({when.replace(second=0) for when in again.values()}) == 10
    # A tenant checked recently waits out its interval.
    plan = checks.schedule(
        ["a", "b"], {"a": MONDAY - timedelta(minutes=5)}, MONDAY, every
    )
    assert plan["a"] >= MONDAY + timedelta(minutes=25)
    assert abs(plan["a"] - plan["b"]) >= checks.gap(2, every)
    planned = {"a": MONDAY, "b": MONDAY + every}
    slot = checks.next_slot("a", planned, MONDAY, every)
    assert abs(slot - planned["b"]) >= checks.gap(2, every)
    overdue = dict.fromkeys("abc", MONDAY - timedelta(hours=1))
    plan = checks.catch_up(overdue, "a", MONDAY, every)
    assert plan["b"] > MONDAY and plan["c"] > plan["b"]
    assert plan["c"] - plan["b"] >= checks.gap(3, every)

    assert checks.full_due(None, MONDAY)
    assert not checks.full_due(MONDAY, MONDAY + timedelta(hours=3, minutes=59))
    assert checks.full_due(MONDAY, MONDAY + timedelta(hours=4))
    # `fit` puts what is due first and turns the rest each window.
    ids = [f"m{n}" for n in range(10)]
    first = checks.fit(ids, ["m9"], 4, MONDAY)
    later = checks.fit(ids, ["m9"], 4, MONDAY + checks.FULL_EVERY)
    assert first[0] == "m9" and later[0] == "m9"
    assert len(first) == 4 and first != later
    assert checks.fit(ids, [], 20, MONDAY) == ids


def test_the_poll_state_on_the_scope_line_takes_the_worst_client() -> None:
    assert screen.poll_word({}, ["a", "b"]) == screen.LIVE
    paused = {"a": "call budget spent", "b": "sign-in needed"}
    assert screen.poll_word(paused, ["a"]) == screen.BUDGET
    assert screen.poll_word(paused, ["a", "b"]) == screen.SIGN_IN
    estate = radar.Estate((radar.Client(name="a"),))
    assert "· throttled" in screen.head(estate, radar.ALL, screen.THROTTLED).plain


def test_the_check_clock_and_the_one_speed_are_kept_on_disk(home) -> None:
    assert checks.last("acme", checks.CHECK) is None
    checks.record("acme", checks.FULL, MONDAY)
    assert checks.last("acme", checks.FULL) == MONDAY
    assert checks.last("acme", checks.CHECK) == MONDAY, "a full check is a check"
    checks.record("acme", checks.CHECK, MONDAY + timedelta(minutes=30))
    assert checks.last("acme", checks.FULL) == MONDAY

    assert CliRunner().invoke(cli_app, ["radar", "--interval", "0"]).exit_code == 2
    path = home / "profiles.yml"
    original = path.read_text()
    store = ProfileStore.load()
    assert store.radar_interval is None
    assert checks.interval(store.radar_interval) == timedelta(minutes=30)
    store.radar_interval = 45
    store.save()
    assert ProfileStore.load().radar_interval == 45
    path.write_text(original + "radar_interval: 0\n")
    with pytest.raises(ProfileError):
        ProfileStore.load()


# -- what a check costs, counted --------------------------------------------


def test_a_check_asks_only_about_the_fired_models(monkeypatch, prod) -> None:
    rest = WideEstate(fired=10)
    clock = _install(monkeypatch, rest)
    clock.now = MONDAY
    client = screen.skeleton([prod]).clients[0]

    client, pause, schedules = checked(prod, client, MONDAY, full=True)
    assert not pause.any
    # The lists, every history, and the first ten schedules never seen.
    assert kinds(rest.requests) == {"lists": 3, "histories": 40, "schedules": 10}
    assert sum(bool(rows) for rows in schedules[PROD_WS].values()) == 10

    before = len(rest.requests)
    clock.now = MONDAY + timedelta(minutes=30)
    client, pause, _ = checked(prod, client, clock.now, full=False)
    assert not pause.any
    asked = rest.requests[before:]
    assert kinds(asked) == {"lists": 3, "histories": 10, "schedules": 10}, (
        "the lists, only the ten that fired, and ten more schedules learned"
    )
    fired = [r.url.path for r in asked if r.url.path.endswith("/refreshes")]
    assert all("model-00" in p for p in fired)
    models = client.spaces[0].models
    assert len(models) == 40, "the other thirty keep their state"
    assert all(m.health is not None for m in models)


def test_a_model_with_no_schedule_is_not_asked_again(monkeypatch, prod) -> None:
    rest = WideEstate()
    clock = _install(monkeypatch, rest)
    client = screen.skeleton([prod]).clients[0]
    for _ in range(4):  # 4 × 10 schedules = all 40 models answered 404
        client, _, _ = checked(prod, client, clock.now, full=False)
        clock.advance(30 * 60)
    before = len(rest.requests)
    screen.check_client(prod, client, clock.now, full=False)
    assert kinds(rest.requests[before:]) == {"lists": 3, "histories": 0, "schedules": 0}


def test_a_check_bends_to_the_call_budget(monkeypatch, prod) -> None:
    rest = WideEstate()
    _install(monkeypatch, rest)
    floor = checks.FLOOR
    client = screen.skeleton([prod]).clients[0]
    # A budget that cannot hold the check: it waits, and no call starts.
    monkeypatch.setattr(checks, "FLOOR", 200)
    spaces, pause, _ = screen.check_client(prod, client, MONDAY, full=True)
    assert pause.budget_until is not None and spaces == []
    assert rest.requests == [], "no call starts on a budget that cannot hold it"

    # A full check too big for the window reads what fits.
    monkeypatch.setattr(checks, "FLOOR", floor)
    client, _, _ = checked(prod, client, MONDAY, full=False)
    budget.clear()
    monkeypatch.setattr(checks, "FLOOR", 180 - 25)  # room for 25 calls
    before = len(rest.requests)
    _, pause, _ = checked(prod, client, MONDAY, full=True)
    assert not pause.any, "a full check degrades, it is never refused forever"
    assert kinds(rest.requests[before:])["histories"] <= 25 - 3

    # A budget stop before the first call keeps the workspace as it was seen.
    stop = WorkspaceLoad(pause=screen.PollBreak(budget_until=MONDAY))
    monkeypatch.setattr(screen, "load_workspace", lambda *a, **k: stop)
    seen = client.spaces[0]
    kept, pause = screen.load_space(prod, seen, cached_only=False)
    assert pause.any and kept is seen


def test_a_radar_read_leaves_the_reserve_and_cuts_its_batch_to_fit(
    monkeypatch, prod
) -> None:
    """No Radar read sends a call that leaves less than the reserve. A
    workspace read needs its three lists above the reserve, then reads the
    histories that fit. A model that did not fit keeps what the last read
    said, or says `⚠`, and the read ends as a spent budget."""
    floor, limit = checks.FLOOR, DEFAULT_CALL_LIMIT
    rest = WideEstate()
    clock = _install(monkeypatch, rest)

    def leave(calls: int) -> None:
        budget.clear()
        rest.requests.clear()
        for _ in range(limit - calls):
            budget.record(prod.name, clock.now)

    def left() -> int:
        return limit - budget.spent_since(prod.name, clock.now - timedelta(hours=1))

    rows = [
        # (calls left, lists read, histories read)
        (limit, 3, MODELS),
        (floor + 3 + MODELS, 3, MODELS),
        (floor + 3 + MODELS - 1, 3, MODELS - 1),
        (14, 3, 1),
        (floor + 3, 3, 0),
        (floor + 2, 0, 0),
        (floor, 0, 0),
        (floor - 1, 0, 0),
    ]
    for calls, lists, histories in rows:
        leave(calls)
        load = load_workspace(prod, "prod", PROD_WS, fresh=True)
        sent = {"lists": lists, "histories": histories, "schedules": 0}
        assert kinds(rest.requests) == sent, calls
        assert left() == calls - lists - histories, calls
        assert left() >= floor or not rest.requests, calls
        assert (load.pause.budget_until is None) == (histories == MODELS), calls
        assert len(load.rows) == (MODELS if lists else 0), calls
        assert sum(row.unread for row in load.rows) == len(load.rows) - histories
        assert len(load.polled) == histories, calls
    # A model that did not fit keeps the state the last read gave it.
    leave(14)
    known = {f"model-{n:03d}": model("x", STATE_OK).health for n in range(MODELS)}
    load = load_workspace(prod, "prod", PROD_WS, fresh=True, known=known)
    assert (len(load.health), len(load.polled)) == (MODELS, 1)
    assert not any(row.unread for row in load.rows)

    # One history is one call: it is sent at the reserve + 1, and not at it.
    for calls, sent in [(floor + 1, 1), (floor, 0), (floor - 1, 0)]:
        leave(calls)
        one = load_history(prod, PROD_WS, "model-000")
        assert (len(rest.requests), one.read) == (sent, bool(sent)), calls
        assert (one.pause.budget_until is None) == bool(sent), calls


def throttle(
    rest: RecordedRest,
    ending: str,
    after: int,
    *,
    status: int = 429,
    wait: int = 120,
    times: int | None = None,
) -> None:
    """Make `rest` answer `status` to each call whose path ends with `ending`,
    after the first `after` of them, `times` times (with none: always). A wait
    of 120 is longer than the client waits, so each such read is one call."""
    inner, seen = rest.handle, []

    def handle(request):
        if request.url.path.rstrip("/").endswith(ending):
            seen.append(request)
            if len(seen) > after and (times is None or len(seen) <= after + times):
                rest.requests.append(request)
                headers = {"Retry-After": str(wait)} if status == 429 else {}
                return httpx.Response(status, headers=headers, json={})
        return inner(request)

    rest.handle = handle


def paged(rest: RecordedRest, pages: int) -> None:
    """Make `rest` answer the item list in `pages` pages: the rows are on the
    last one."""
    inner = rest.handle

    def handle(request):
        if not request.url.path.rstrip("/").endswith("/items"):
            return inner(request)
        number = int(request.url.params.get("continuationToken", "1"))
        if number == pages:
            return inner(request)
        rest.requests.append(request)
        more = {"value": [], "continuationToken": str(number + 1)}
        return httpx.Response(200, json=more)

    rest.handle = handle


def test_a_retry_or_a_next_page_inside_a_radar_read_keeps_the_reserve(
    monkeypatch, prod
) -> None:
    """A retry and a next page spend calls that the read did not count. The
    budget is asked again before each list and each history, so the call
    after them does not start under the reserve: the read is cut there."""
    floor, limit = checks.FLOOR, DEFAULT_CALL_LIMIT

    def start(calls: int) -> WideEstate:
        rest = WideEstate(models=5)
        clock = _install(monkeypatch, rest)
        budget.clear()
        for _ in range(limit - calls):
            budget.record(prod.name, clock.now)
        return rest

    def left() -> int:
        return limit - budget.spent_since(prod.name, datetime(2000, 1, 1, tzinfo=UTC))

    # 15 left: 3 lists, then room for 2 histories. The first one is tried
    # again after a 503, so the second one does not start.
    rest = start(15)
    throttle(rest, "/refreshes", 0, status=503, times=1)
    load = load_workspace(prod, "prod", PROD_WS, fresh=True)
    assert kinds(rest.requests) == {"lists": 3, "histories": 2, "schedules": 0}
    assert (left(), len(load.polled)) == (floor, 1)
    assert load.pause.budget_until is not None

    # 13 left, and the item list has 3 pages: the owners and the reports do
    # not start. The rows are there, with no owner and no state.
    rest = start(13)
    paged(rest, 3)
    load = load_workspace(prod, "prod", PROD_WS, fresh=True)
    assert calls(rest.requests) == ["items"] * 3
    assert (left(), len(load.rows), load.reports_read) == (floor, 5, False)
    assert all(row.owner is None and row.unread for row in load.rows)
    assert load.pause.budget_until is not None

    # The last page is throttled and its retry is held by the budget: that is
    # the throttle with its wait, not a workspace that would not answer.
    rest = start(13)
    paged(rest, 3)
    throttle(rest, "/items", 2, wait=30)
    load = load_workspace(prod, "prod", PROD_WS, fresh=True)
    assert (left(), load.pause.throttled_for) == (floor, 30)

    # The cut never drops a due or a running model for the rest.
    rest = start(14)
    load = load_workspace(prod, "prod", PROD_WS, fresh=True, first=["model-003"])
    assert list(load.polled) == ["model-003"]
    running = model("Stock", STATE_RUNNING)
    row = replace(running.row, item_id="model-004", workspace_id=PROD_WS)
    seen = radar.Space(
        "prod", PROD_WS, (replace(running, row=row),), status=radar.LOADED
    )
    rest = start(14)
    screen.load_space(prod, seen, cached_only=False, fresh=True)
    asked = [r.url.path for r in rest.requests if r.url.path.endswith("/refreshes")]
    assert len(asked) == 1 and "/model-004/" in asked[0]


async def test_a_throttle_holds_every_radar_read_of_the_client_until_its_wait_ends(
    monkeypatch, prod
) -> None:
    """After a 429 with a wait, no read of that client starts before the wait
    ends: not `R`, not the next check, not the schedule of the selected row,
    not the read of a running model. Each read opens its own REST client, so
    the screen holds the deadline. The longest hold is one hour."""
    rest = WideEstate(models=2)
    clock = _install(monkeypatch, rest)
    throttle(rest, "/refreshes", 0)
    async with _radar(prod, clock, snapshot=False).run_test(size=SIZE) as pilot:
        s = pilot.app.screen
        s.action_check()
        await settle(pilot)
        assert kinds(rest.requests) == {"lists": 3, "histories": 1, "schedules": 0}
        assert s.paused == {prod.name: "throttled"}
        assert s.throttled == {prod.name: clock.now + timedelta(seconds=120)}

        async def reads() -> int:
            """`R`, a due check, a running model and a schedule: calls sent."""
            rest.requests.clear()
            s.action_check()
            await settle(pilot)
            # The words a read before the deadline says, and what it clears.
            said = str(s.query_one("#r-hint").render())
            assert "stopped" in said and "throttled" in said
            s.paused.clear()
            s.due = {prod.name: clock.now - timedelta(seconds=1)}
            s._tick()
            await settle(pilot)
            s.running_read.clear()
            s.set_estate(s.estate.with_health(target.key, target.health))
            s._tick()
            await settle(pilot)
            s._start_schedule(target)
            await settle(pilot)
            return len(rest.requests)

        stock = model("Stock", STATE_RUNNING)
        target = replace(
            s.estate.models[0],
            health=stock.health,
            row=replace(s.estate.models[0].row, state=STATE_RUNNING),
        )
        clock.advance(119)
        assert await reads() == 0, "one second before the wait ends"
        clock.advance(1)
        s.action_check()
        await settle(pilot)
        assert rest.requests, "the wait is over: `R` asks the tenant"
        # A wait longer than the budget window holds for one hour.
        s._hold(prod.name, screen.PollBreak(throttled_for=86400.0))
        assert s.throttled[prod.name] == clock.now + timedelta(hours=1)

        # The throttle starts on a schedule read, the last part of a check:
        # the check gives it back with what it read, and the screen holds it.
        rest = WideEstate(models=2)
        clock = _install(monkeypatch, rest)
        s.now = clock
        throttle(rest, "/refreshSchedule", 0)
        client = screen.skeleton([prod]).clients[0]
        spaces, pause, schedules = screen.check_client(
            prod, client, clock.now, full=False
        )
        assert kinds(rest.requests) == {"lists": 3, "histories": 2, "schedules": 1}
        assert pause.throttled_for == 120 and len(spaces) == 1 and schedules
        s.throttled.clear()
        s.paused.clear()
        s._client_done(prod.name, pause, schedules)
        assert s.paused == {prod.name: "throttled"}
        assert s.throttled == {prod.name: clock.now + timedelta(seconds=120)}
        assert "stopped" in str(s.query_one("#r-hint").render())
        rest.requests.clear()
        s.action_check()
        await settle(pilot)
        assert rest.requests == [], "`R` sends no call before the wait ends"


def test_two_radar_reads_cannot_both_take_the_last_call_above_the_reserve(
    monkeypatch, prod
) -> None:
    """Radar's workers run side by side. Two reads that both see 11 calls
    left pass the check together: the first call of each keeps the reserve in
    one step with its record, so one call starts and the budget ends at 10."""
    rest = WideEstate(models=2)
    clock = _install(monkeypatch, rest)
    budget.clear()
    for _ in range(DEFAULT_CALL_LIMIT - checks.FLOOR - 1):
        budget.record(prod.name, clock.now)
    barrier, real, loads = threading.Barrier(2), watch._budget_break, []

    def both_pass(client, calls: int = 1):
        spent = real(client, calls)
        barrier.wait(timeout=30)
        return spent

    monkeypatch.setattr(watch, "_budget_break", both_pass)
    threads = [
        threading.Thread(
            target=lambda item=item: loads.append(load_history(prod, PROD_WS, item))
        )
        for item in ("model-000", "model-001")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    since = clock.now - timedelta(hours=1)
    assert len(rest.requests) == 1
    assert DEFAULT_CALL_LIMIT - budget.spent_since(prod.name, since) == checks.FLOOR
    assert sorted(load.read for load in loads) == [False, True]
    assert not any(load.pause.any for load in loads)



def test_a_throttle_stops_the_radar_reads_left_of_the_client(monkeypatch, prod) -> None:
    """A 429 on one history ends the reads of the workspace, and the screen
    gets the throttle as a poll break: it stops the rest of the client. The
    items left are not asked one by one, each with its retries."""
    rest = WideEstate(models=5)
    _install(monkeypatch, rest)
    throttle(rest, "/refreshes", 2)
    load = load_workspace(prod, "prod", PROD_WS, fresh=True)
    assert kinds(rest.requests) == {"lists": 3, "histories": 3, "schedules": 0}
    assert load.pause.throttled_for == 120
    assert (len(load.rows), len(load.health)) == (5, 2), "the rows read are kept"
    # A running model: its one read says the throttle too.
    rest.requests.clear()
    one = load_history(prod, PROD_WS, "model-004")
    assert (one.pause.throttled_for, one.read, len(rest.requests)) == (120, False, 1)

    # The run items: the second job history is throttled, three are left.
    rest = RunEstate()
    _install(monkeypatch, rest)
    throttle(rest, "/instances", 1)
    keep = checks.keep(1, 1, lists=3)
    load = load_workspace(prod, "prod", PROD_WS, fresh=True, keep=keep)
    assert calls(rest.requests).count("instances") == 2
    assert load.pause.throttled_for == 120
    ran = [row for row in load.rows if is_run_item(row.type)]
    assert (len(ran), sum(row.state_read for row in ran)) == (5, 1)
    rest.requests.clear()
    one = load_run_history(prod, ran[0], keep=keep)
    assert (one.pause.throttled_for, one.read, len(rest.requests)) == (120, False, 1)


# -- the screen's clock -----------------------------------------------------


def _radar(profile, clock, **kw) -> screen.RadarApp:
    app = screen.RadarApp([profile])
    app._screen = screen.RadarScreen([profile], clock=clock, **kw)
    return app


async def test_a_running_model_is_read_every_sixty_seconds_even_after_a_failed_read(
    monkeypatch, prod
):
    rest = WideEstate(runs=1)
    clock = _install(monkeypatch, rest)
    stock = model("Stock", STATE_RUNNING)
    row = replace(stock.row, item_id="model-000", workspace_id=PROD_WS)
    seen = radar.Space(
        "prod", PROD_WS, (replace(stock, row=row),), status=radar.LOADED, checked=MONDAY
    )
    estate = radar.Estate((radar.Client(name=prod.name, spaces=(seen,)),))
    async with _radar(prod, clock, snapshot=False).run_test(size=SIZE) as pilot:
        s = pilot.app.screen
        # The cursor rests on the running row, and a pane with no schedule for
        # it reads one after `SCHEDULE_DELAY` of real time. Hand it the
        # schedule, so that read is never in the count on a slow machine.
        s.schedules.update({m.key: [] for m in estate.models})
        s.set_estate(estate)

        async def tick(seconds: int) -> int:
            clock.advance(seconds)
            s._tick()
            await settle(pilot)
            return len(rest.requests)

        rest.queue(500).queue(500).queue(500).queue(500)
        assert await tick(0) == 4, "one history read, every attempt of it refused"
        assert s.estate.models[0].state == radar.RUNNING, "kept, not dropped to ⚠"
        assert await tick(30) == 4
        assert await tick(30) == 5, "sixty seconds on: one history read, nothing else"
        assert s.estate.models[0].state == radar.RUNNING
        assert await tick(30) == 5
        assert await tick(30) == 6
        # The recorded history says it ended: no more reads.
        assert s.estate.models[0].state != radar.RUNNING
        assert await tick(60) == 6


async def test_opening_radar_starts_no_check_until_the_first_slot(monkeypatch, prod):
    rest = WideEstate()
    clock = _install(monkeypatch, rest)
    client = screen.skeleton([prod]).clients[0]
    screen.check_client(prod, client, clock.now, full=True)  # a snapshot
    checks.record(prod.name, checks.FULL, clock.now)
    seen = len(rest.requests)
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        s._tick()
        await settle(pilot)
        assert len(rest.requests) == seen, "open reads the snapshot only"
        clock.advance(30 * 60)
        s._tick()
        await settle(pilot)
        asked = kinds(rest.requests[seen:])
        assert asked["lists"] == 3 and asked["histories"] == 0, (
            "a check: the lists, and no history fired"
        )
        assert asked["schedules"] <= checks.SCHEDULE_READS
        assert s.due[prod.name] > clock.now


async def test_the_pane_never_asks_again_about_a_model_with_no_schedule(
    monkeypatch, prod
):
    """The schedule read is started by hand, so no timer is waited on."""
    rest = WideEstate()
    clock = _install(monkeypatch, rest)
    client = screen.skeleton([prod]).clients[0]
    screen.check_client(prod, client, clock.now, full=True)  # ten answer 404
    checks.record(prod.name, checks.FULL, clock.now)
    seen = len(rest.requests)
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        by_id = {m.row.item_id: m for m in s.estate.models}
        asked, unseen = by_id["model-000"], by_id["model-039"]
        assert (PROD_WS, asked.row.item_id) in checks.unscheduled(prod.name, clock.now)
        s._start_schedule(asked)
        await settle(pilot)
        assert len(rest.requests) == seen, "answered 404 lately: not asked again"
        assert s.schedules[asked.key] is None, "still unknown, never `schedule off`"
        # A model nobody asked about yet is read once, and that answer is kept.
        s._start_schedule(unseen)
        await settle(pilot)
        asked_now = kinds(rest.requests[seen:])
        assert asked_now == {"lists": 0, "histories": 0, "schedules": 1}
        assert (PROD_WS, unseen.row.item_id) in checks.unscheduled(prod.name, clock.now)


def test_only_the_tenant_saying_no_schedule_is_kept_as_no_schedule(
    monkeypatch, prod
) -> None:
    """A model that has a schedule must not lose it for seven days to one bad
    read. Only the documented `404` or `403` is a fact about the model."""
    rest = WideEstate()
    clock = _install(monkeypatch, rest)
    cases = [  # what every schedule read answers, whether it is kept
        (lambda: httpx.Response(404, json={}), True),
        (lambda: httpx.Response(403, json={}), True),
        (lambda: httpx.Response(401, json={}), False),
        (lambda: httpx.Response(500, json={}), False),
        (lambda: httpx.Response(503, json={}), False),
        (lambda: httpx.ReadTimeout("no answer"), False),
        (lambda: httpx.Response(200, content=b"<html>"), False),
        # Last: a body that parses is kept as a snapshot, so it is not read again.
        (lambda: httpx.Response(200, json=[]), False),
    ]
    client = screen.skeleton([prod]).clients[0]
    for answer, kept in cases:
        row = answer()
        rest.schedule = answer
        budget.clear()
        before = len(rest.requests)
        _, pause, _ = screen.check_client(prod, client, clock.now, full=True)
        assert not pause.any, row
        assert kinds(rest.requests[before:])["schedules"] >= checks.SCHEDULE_READS, row
        marked = checks.unscheduled(prod.name, clock.now)
        assert len(marked) == (checks.SCHEDULE_READS if kept else 0), row
        assert {workspace for workspace, _ in marked} <= {PROD_WS}, row
        checks.forget_unscheduled(prod.name, PROD_WS)
    # The key holds the workspace: the same id in another workspace is another
    # model, and an entry kept under the old key matches nothing.
    checks.mark_unscheduled(prod.name, "w-other", "model-000", clock.now)
    with checks.state() as connection:
        connection.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            (f"radar.noschedule.{prod.name}/model-001", clock.now.isoformat()),
        )
        connection.commit()
    assert checks.unscheduled(prod.name, clock.now) == {("w-other", "model-000")}


async def test_a_manual_check_asks_again_about_a_model_with_no_schedule(
    monkeypatch, prod
):
    """`R` is the operator saying "look again": a schedule added since the
    stored answer shows now, not in seven days."""
    rest = WideEstate()
    clock = _install(monkeypatch, rest)
    client = screen.skeleton([prod]).clients[0]
    screen.check_client(prod, client, clock.now, full=True)  # ten answer 404
    checks.record(prod.name, checks.FULL, clock.now)
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        asked = next(m for m in s.estate.models if m.row.item_id == "model-000")
        s._start_schedule(asked)
        await settle(pilot)
        assert s.schedules[asked.key] is None
        rest.fired = MODELS  # every model has a schedule now
        seen = len(rest.requests)
        s._start_schedule(asked)
        await settle(pilot)
        assert len(rest.requests) == seen, "the stored answer still stands"
        stored = checks.unscheduled(prod.name, clock.now)
        assert len(stored) == checks.SCHEDULE_READS
        cases = [  # the tenant is down, the workspace after `R`, what is stored
            # An `R` that read nothing learned nothing: every answer stays.
            (True, radar.UNREADABLE, stored),
            (False, radar.LOADED, set()),
        ]
        for down, status, kept in cases:
            row = (down, status)
            rest.down = down
            await pilot.press("R")
            await settle(pilot)
            assert s.estate.clients[0].spaces[0].status == status, row
            assert checks.unscheduled(prod.name, clock.now) == kept, row
            # The screen holds the answer too. Forgotten, the key is gone, or
            # the pane has read it again by now: never the old `None`.
            held = s.schedules.get(asked.key, ())
            assert (held is None) is bool(kept), row
        s._start_schedule(asked)
        await settle(pilot)
        assert s.schedules[asked.key], "read again, and the schedule is known"


def test_schedules_that_fail_to_read_never_starve_the_models_after_them(
    monkeypatch, prod
) -> None:
    """A failed read is not kept, so it is asked again. It is asked last: ten
    models that always fail must not take every check's ten schedule reads."""
    rest = WideEstate(models=12)
    rest.failing = checks.SCHEDULE_READS
    clock = _install(monkeypatch, rest)
    client = screen.skeleton([prod]).clients[0]
    ids = [f"model-{index:03d}" for index in range(12)]
    cases = [  # the models asked for a schedule first, in each check in turn
        ids[:10],
        ids[10:],  # the two never asked go before the ten that failed
        ids[:10],  # those two answered: the ten are asked again, never dropped
    ]
    for first in cases:
        budget.clear()
        before = len(rest.requests)
        client, pause, _ = checked(prod, client, clock.now, full=False)
        assert not pause.any, first
        asked = [
            r.url.path.split("/")[-2]
            for r in rest.requests[before:]
            if r.url.path.endswith("/refreshSchedule")
        ]
        assert list(dict.fromkeys(asked))[: len(first)] == first, first
        clock.advance(30 * 60)


# -- run items (#142) -------------------------------------------------------

LISTS = ["items", "datasets", "reports"]


async def test_run_items_cost_one_call_each_and_a_warm_open_sends_nothing(
    monkeypatch, prod
):
    """One workspace costs 3 lists, one history for each model, then one job
    history for each run item. A second open reads the snapshot only."""
    rest = RunEstate()
    clock = _install(monkeypatch, rest)
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        s = pilot.app.screen
        assert calls(rest.requests) == [*LISTS, "refreshes", *["instances"] * 5]
        assert {m.type_word: m.state for m in s.estate.items} == {
            "model": radar.OK,
            "notebook": radar.OK,
            "pipeline": radar.FAIL,
            "dataflow": radar.RUNNING,
            "spark job": radar.FAIL,
            "copy job": radar.OK,
        }
        kpis = {label: value for value, label in s.estate.facts(radar.ALL).kpis}
        # 2 failed of the 5 with an outcome: the running dataflow has none.
        assert (kpis["items"], kpis["healthy"]) == ("6", "60%")
        # Each item knows the account of the client: owner drift is read from it.
        account = prod.microsoft_account
        assert account and {m.expected_owner for m in s.estate.items} == {account}
        owned = s.estate.models[0]
        assert owned.row.owner and owned.owner_drift is not None
    seen = len(rest.requests)
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert len(rest.requests) == seen, "a warm open sends no request"
        assert len(pilot.app.screen.estate.items) == 6
    # The start screen draws the same number from the same snapshot.
    assert start.read_numbers().healthy == "60%"
    assert len(rest.requests) == seen


async def test_a_run_item_with_no_snapshot_never_makes_an_open_a_live_read(
    monkeypatch, prod
):
    """A run item the budget held, and one the tenant refuses, never get a
    snapshot. The second open still sends nothing, and the next check asks
    for them, after the models."""
    rest = RunEstate()
    rest.refused = {"pipeline"}
    clock = _install(monkeypatch, rest)
    # Never listed: the open keeps the reserve and 3 + `UNSEEN_MODELS` calls.
    # Room for the 4 calls of the model and for 3 run items.
    keep = checks.FLOOR + checks.cost(1, checks.UNSEEN_MODELS)
    for _ in range(DEFAULT_CALL_LIMIT - keep - 4 - 3):
        budget.record(prod.name, clock.now)
    # The item list comes back in the order of the type names.
    want = {
        "model": radar.OK,
        "copy job": radar.OK,
        "pipeline": radar.WARN,  # refused
        "dataflow": radar.RUNNING,
        "notebook": radar.WARN,  # held
        "spark job": radar.WARN,  # held
    }
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert calls(rest.requests) == [*LISTS, "refreshes", *["instances"] * 3]
        s = pilot.app.screen
        assert {m.type_word: m.state for m in s.estate.items} == want
    seen = len(rest.requests)
    async with _radar(prod, clock, interval=30).run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert len(rest.requests) == seen, "the second open sends no request"
        client = pilot.app.screen.estate.clients[0]
        assert {m.type_word: m.state for m in client.items} == want
        assert not client.spaces[0].needs_read
    # The next check: the lists, then the run item that runs and the three
    # with no known history. No model is due, and none is asked for.
    budget.clear(prod.name)
    after, pause, _ = checked(prod, client, clock.now, full=False)
    assert not pause.any
    sent = rest.requests[seen:]
    assert calls(sent)[:7] == [*LISTS, *["instances"] * 4]
    asked = {r.url.path.split("/")[-3][-1] for r in sent if "instances" in r.url.path}
    assert asked == {"1", "2", "3", "4"}, "the notebook to the Spark job"
    assert {m.type_word: m.state for m in after.items} == {
        **want,
        "notebook": radar.OK,
        "spark job": radar.FAIL,
    }


def test_run_item_reads_stop_at_the_rule_of_the_json_blip(monkeypatch, prod) -> None:
    """The reserve and one more check of the models stay in the budget
    (`cli.status.run_item_keep`). A run item whose read the budget held keeps
    the state it had. One with no known state is `⚠`, in the words of a model
    that was not read."""
    rest = RunEstate()
    clock = _install(monkeypatch, rest)
    limit, epoch = DEFAULT_CALL_LIMIT, datetime(2000, 1, 1, tzinfo=UTC)
    shell = screen.skeleton([prod]).clients[0]
    # Never listed: the workspace counts as `UNSEEN_MODELS` models.
    assert screen.keep_for(shell) == checks.FLOOR + 3 + checks.UNSEEN_MODELS
    seen, _ = screen.load_space(prod, shell.spaces[0], cached_only=False)
    client = replace(shell, spaces=(seen,))
    keep = screen.keep_for(client)
    assert keep == status_cmd.run_item_keep(1, 1, lists=checks.cost(1, 0))
    assert keep == checks.FLOOR + checks.cost(1, 1)
    # Blip's own number is what it was: 2 calls for each workspace.
    assert status_cmd.run_item_keep(2, 3) == checks.FLOOR + 2 * 2 + 3

    def spend(count: int) -> None:
        budget.clear(prod.name)
        for _ in range(count):
            budget.record(prod.name, clock.now)

    rows = [  # (calls spent before the read, run items read)
        (0, 5),
        (limit - keep - checks.cost(1, 1) - 2, 2),
        (limit - keep - checks.cost(1, 1), 0),
    ]
    for spent, want in rows:
        spend(spent)
        before = len(rest.requests)
        got, pause = screen.load_space(
            prod, seen, cached_only=False, fresh=True, keep=keep
        )
        assert not pause.any, spent
        # The model is read first: it never loses a call to a run item.
        sent = calls(rest.requests[before:])
        assert sent == [*LISTS, "refreshes", *["instances"] * want], spent
        assert got.models[0].state == radar.OK, spent
        # A held read keeps the state the item had: a known `✗` stays `✗`, and
        # the healthy percent does not rise when the budget is tight.
        assert [m.state for m in got.runs] == [m.state for m in seen.runs], spent
        assert radar.healthy(got.items) == radar.healthy(seen.items) == "60%", spent
        # Held with no state to keep: `⚠`, in the words of a model not read.
        spend(spent)
        blind, _ = screen.load_space(
            prod, shell.spaces[0], cached_only=False, fresh=True, keep=keep
        )
        unknown = [m for m in blind.runs if m.health is None]
        assert len(unknown) == 5 - want, spent
        for m in unknown:
            assert (m.health, m.state, m.glyph) == (None, radar.WARN, "⚠"), spent
            detail = board.build_run_detail(m.row, m.health, None, clock.now)
            assert dict(detail.lines)["state"].plain == "⚠ unknown", spent
        if want == 5:
            continue
        spend(spent)
        screen.load_space(prod, seen, cached_only=False, fresh=True, keep=keep)
        assert limit - budget.spent_since(prod.name, epoch) == keep, spent
        # One more check of the models still fits, and reads no run item.
        before = len(rest.requests)
        after, pause, _ = checked(
            prod, replace(client, spaces=(got,)), clock.now, full=True
        )
        assert not pause.any, spent
        sent = calls(rest.requests[before:])
        assert sent[:4] == [*LISTS, "refreshes"] and "instances" not in sent, spent
        assert after.spaces[0].models[0].state == radar.OK, spent

    # The 60 s read of a running run item, and the read of its schedule, stop
    # at the same rule. A schedule that was not read is never a time.
    running = next(m for m in seen.runs if m.state == radar.RUNNING)
    for spent, read in [(0, True), (limit - keep, False)]:
        spend(spent)
        before = len(rest.requests)
        health, pause = screen.read_running(prod, running, keep)
        plan, stop, _ = screen.read_schedule(
            prod, PROD_WS, running.row.item_id, clock.now, running.row.type, keep
        )
        assert not pause.any and not stop.any, spent
        sent = calls(rest.requests[before:])
        assert sent == (["instances", "schedules"] if read else []), spent
        assert (health is not None, plan is not None) == (read, read), spent
        detail = board.build_run_detail(running.row, running.health, plan, clock.now)
        line = dict(detail.lines)["next run"].plain
        assert (line == "⚠ unknown") is not read, spent
        assert bool(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d \w+", line)) is read


def test_a_check_reads_only_the_run_items_that_run_or_whose_schedule_fired(
    monkeypatch, prod
) -> None:
    rest = RunEstate()
    clock = _install(monkeypatch, rest)
    clock.now = MONDAY  # 01:00 in the zone of the two schedule fixtures
    client = screen.skeleton([prod]).clients[0]
    real_room = screen.room
    rows = [  # (minutes after the first check, full, room or None, the calls)
        # A full check: each history, then the six schedules never seen. The
        # schedule of the model is read before the schedules of the run items.
        (0, True, None, [*LISTS, "refreshes", *["instances"] * 5,
                         "refreshSchedule", *["schedules"] * 5]),
        # A check: the lists, and the one run item that was running.
        (30, False, None, [*LISTS, "instances"]),
        # A full check with room for the lists only: no model history fits,
        # and the run item that is due is still asked for.
        (60, True, 3, [*LISTS, "instances"]),
        # 06:05 there: the slot of the model and of the five run items fired.
        (305, False, None, [*LISTS, "refreshes", *["instances"] * 5]),
    ]  # fmt: skip
    for minutes, full, tight, want in rows:
        clock.now = MONDAY + timedelta(minutes=minutes)
        before = len(rest.requests)
        monkeypatch.setattr(
            screen,
            "room",
            (lambda profile, tight=tight: (tight, clock.now)) if tight else real_room,
        )
        client, pause, _ = checked(prod, client, clock.now, full=full)
        assert not pause.any, minutes
        assert calls(rest.requests[before:]) == want, minutes
        assert len(client.spaces[0].items) == 6, minutes
        assert all(m.health is not None for m in client.spaces[0].items), minutes
