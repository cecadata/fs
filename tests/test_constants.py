"""The numbers no other test held (#130): budget, cache, retries and limits.

Each test writes its number as a literal. A test that reads the constant from
`src` moves with the constant and holds nothing. Clocks are moved by hand:
nothing sleeps.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import FIXTURE_TOKEN, RecordedRest, settle
from fabricsensei.cli import watch
from fabricsensei.cli.screens import radar as screen
from fabricsensei.core import board, budget, checks, radar, snapshots
from fabricsensei.core.config import CONFIG_DIR_ENV
from fabricsensei.core.profiles import ProfileError
from fabricsensei.core.refresh import (
    STATE_OK,
    STATE_RUNNING,
    RefreshHealth,
    RefreshRun,
)
from fabricsensei.fabric import client as fc
from fabricsensei.fabric import estate, tenant

START = datetime(2026, 9, 7, 5, 0, tzinfo=UTC)
WORKSPACE = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
DATASET = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaab"
SECOND, DAY = timedelta(seconds=1), timedelta(days=1)
MIB = 1024 * 1024
EVERY_DAY = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def make_client(rest: RecordedRest, profile, **kwargs) -> fc.FabricClient:
    kwargs.setdefault("token_provider", lambda: FIXTURE_TOKEN)
    kwargs.setdefault("sleep", lambda seconds: None)
    return fc.FabricClient(profile, transport=rest.transport, **kwargs)


def spend(profile: str, calls: int, when: datetime) -> None:
    """Write `calls` spent calls into the ledger of `profile`."""
    for _ in range(calls):
        budget.record(profile, when)


def entry(endpoint: str) -> snapshots.CacheEntry:
    """A cached answer of `endpoint`, read at `START`."""
    return snapshots.CacheEntry(
        profile="acme",
        tenant_id="t",
        endpoint=endpoint,
        url="u",
        payload={},
        fetched_utc=START,
    )


def sales_model(state: str = STATE_OK) -> radar.Model:
    """One model of the workspace, with one run in `state`."""
    run = RefreshRun(
        id="1", state=state, refresh_type="Scheduled", start_utc=START, end_utc=START
    )
    row = board.ItemRow(
        name="Sales",
        type=board.TYPE_SEMANTIC_MODEL,
        item_id=DATASET,
        workspace="prod",
        workspace_id=WORKSPACE,
        state=state,
    )
    health = RefreshHealth(latest=run, states=(state,), runs=1, durations=(1.0,))
    return radar.Model(client="acme", row=row, health=health)


# -- the call budget --------------------------------------------------------


def test_a_spent_call_is_kept_for_two_days_and_then_dropped() -> None:
    """The next write drops a row older than two days. A row of exactly two
    days is not older, so it stays."""
    two_days = 2 * DAY
    rows = [(two_days - SECOND, True), (two_days, True), (two_days + SECOND, False)]
    for age, kept in rows:
        budget.clear()
        budget.record("acme", START)
        budget.record("acme", START + age)
        held = budget.spent_since("acme", START - SECOND)
        assert held == (2 if kept else 1), age


def test_a_call_counts_for_one_hour_and_not_a_second_more() -> None:
    ledger = fc.budget_for("acme")
    budget.record("acme", START)
    for seconds, counted in [(1, 1), (3599, 1), (3600, 0), (3601, 0)]:
        now = START + timedelta(seconds=seconds)
        assert ledger.spent(now=now) == counted, seconds
    # The slot comes back when the call is one hour old.
    assert ledger.resumes_at(now=START + 10 * SECOND) == START + timedelta(hours=1)


def test_a_profile_may_make_180_calls_in_its_window() -> None:
    ledger = fc.budget_for("acme")
    assert ledger.remaining(now=START) == 180
    spend("acme", 179, START)
    ledger.take(now=START)
    with pytest.raises(fc.RateBudgetExceededError) as refused:
        ledger.take(now=START)
    assert "180 calls in" in str(refused.value)
    assert ledger.spent(now=START) == 180


def test_the_last_ten_calls_of_the_window_stay_in_reserve(
    estate_client, rest_profile
) -> None:
    """The sweep sends a call only while more than ten are left, and Radar
    counts its room without the ten. The recorded workspace has one model:
    one list call, then one history call."""
    rows = [
        # (calls spent before, calls Radar may spend, calls the sweep sends)
        (168, 2, 2),
        (169, 1, 1),
        (170, 0, 0),
        (171, 0, 0),
    ]
    for spent, room, sent in rows:
        budget.clear()
        estate_client.requests.clear()
        spend(rest_profile.name, spent, datetime.now(UTC))
        assert screen.room(rest_profile)[0] == room, spent
        result = estate.RestSweep().refreshes(
            account=rest_profile, workspace_id=WORKSPACE
        )
        assert len(estate_client.requests) == sent, spent
        assert (result.stop == estate.STOP_BUDGET) == (spent >= 169), spent


def test_a_tick_starts_with_eleven_calls_left_and_not_with_ten(
    recorded_rest, rest_profile
) -> None:
    """A tick is one call or more, and no call leaves less than the reserve
    of ten. So the last tick starts with eleven calls left."""
    for left, starts in [(12, True), (11, True), (10, False), (9, False)]:
        budget.clear()
        spend(rest_profile.name, 180 - left, START)
        with make_client(recorded_rest, rest_profile, clock=Clock()) as client:
            pause = watch._budget_break(client)
        assert (pause.budget_until is None) is starts, left
    assert not recorded_rest.requests


# -- the checks of Radar ----------------------------------------------------


class NoSchedule(RecordedRest):
    """The recorded workspace, with a `404` for every schedule read."""

    def handle(self, request):
        if request.url.path.endswith("/refreshSchedule"):
            self.requests.append(request)
            return httpx.Response(404, json={})
        return super().handle(request)


def schedule_reads(rest: RecordedRest) -> int:
    return sum(r.url.path.endswith("/refreshSchedule") for r in rest.requests)


def test_a_model_with_no_schedule_is_asked_again_after_seven_days(
    monkeypatch, tmp_path, rest_profile
) -> None:
    profile = replace(rest_profile, watch={"prod": WORKSPACE})
    week = 7 * DAY
    rows = [(6 * DAY, False), (week - SECOND, False), (week, True), (8 * DAY, True)]
    for number, (age, asked) in enumerate(rows):
        # A new state database for each row: no mark, no snapshot, no spend.
        monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / f"row{number}"))
        monkeypatch.setattr(screen, "_SCHEDULE_FAILED", set())
        rest, clock = NoSchedule(), Clock()

        def opener(
            account,
            *,
            fresh: bool = False,
            cached_only: bool = False,
            token_provider=None,
            rest=rest,
            clock=clock,
        ):
            return make_client(
                rest, account, fresh=fresh, cached_only=cached_only, clock=clock
            )

        monkeypatch.setattr(estate, "open_client", opener)
        client = screen.skeleton([profile]).clients[0]
        spaces, pause, _ = screen.check_client(profile, client, clock.now, full=False)
        first = schedule_reads(rest)
        assert first >= 1 and not pause.any, "the first check asks, and keeps the 404"

        client = radar.Client(name=client.name, spaces=tuple(s for _, s in spaces))
        clock.now = START + age
        rest.requests.clear()
        screen.check_client(profile, client, clock.now, full=False)
        assert schedule_reads(rest) == (first if asked else 0), age


def test_two_tenants_are_checked_at_least_sixty_seconds_apart() -> None:
    half_hour = timedelta(minutes=30)
    for tenants, seconds in [(2, 900), (30, 60), (31, 60), (90, 60)]:
        assert checks.gap(tenants, half_hour) == timedelta(seconds=seconds), tenants


def test_a_check_looks_back_fifteen_minutes_for_a_fired_schedule() -> None:
    """The last check was at 05:00. A slot inside the 15 minutes before it is
    asked about once more, and a slot at 15 minutes or more is not."""
    model = sales_model()
    seen = radar.Space("prod", WORKSPACE, (model,), status=radar.LOADED, checked=START)
    for slot, due in [("04:50", True), ("04:46", True), ("04:45", False)]:
        times = {"days": EVERY_DAY, "times": [slot], "localTimeZoneId": "UTC"}
        schedule = [{"enabled": True, **times}]
        asked = checks.due(seen, {DATASET: schedule}, START + timedelta(minutes=30))
        assert asked == ([DATASET] if due else []), slot


def test_a_workspace_never_listed_counts_as_forty_models(rest_profile) -> None:
    """What stays in the budget for it: the reserve of 10, the 3 lists of one
    check and 40 histories."""
    profile = replace(rest_profile, watch={"prod": WORKSPACE})
    client = screen.skeleton([profile]).clients[0]
    assert screen.keep_for(client) == 10 + 3 + 40


class AlwaysRunning(RecordedRest):
    """The recorded workspace, with a refresh that never ends."""

    def handle(self, request):
        if not request.url.path.endswith("/refreshes"):
            return super().handle(request)
        self.requests.append(request)
        run = {
            "requestId": "r",
            "status": "Unknown",
            "refreshType": "Scheduled",
            "startTime": "2026-09-07T05:00:00Z",
        }
        return httpx.Response(200, json={"value": [run]})


async def test_a_running_model_is_read_again_at_sixty_seconds_and_not_before(
    monkeypatch, rest_profile
) -> None:
    profile = replace(rest_profile, watch={"prod": WORKSPACE})
    rest, clock = AlwaysRunning(), Clock()

    def opener(
        account, *, fresh: bool = False, cached_only: bool = False, token_provider=None
    ):
        return make_client(
            rest, account, fresh=fresh, cached_only=cached_only, clock=clock
        )

    monkeypatch.setattr(estate, "open_client", opener)
    running = sales_model(STATE_RUNNING)
    space = radar.Space(
        "prod", WORKSPACE, (running,), status=radar.LOADED, checked=START
    )
    seen = radar.Estate((radar.Client(name=profile.name, spaces=(space,)),))
    app = screen.RadarApp([profile])
    app._screen = screen.RadarScreen([profile], clock=clock, snapshot=False)
    async with app.run_test(size=(160, 44)) as pilot:
        radar_screen = pilot.app.screen
        # The pane reads a schedule it does not have. Hand it one.
        radar_screen.schedules.update({m.key: [] for m in seen.models})
        radar_screen.set_estate(seen)
        for seconds, reads in [(0, 1), (59, 1), (1, 2), (59, 2), (1, 3)]:
            clock.now += timedelta(seconds=seconds)
            radar_screen._tick()
            await settle(pilot)
            histories = [r for r in rest.requests if r.url.path.endswith("/refreshes")]
            assert len(histories) == reads, (seconds, reads)


# -- the snapshot cache -----------------------------------------------------


def test_each_endpoint_stays_fresh_for_its_own_time() -> None:
    rows = {
        "workspaces": 900,
        "items": 300,
        "datasets": 300,
        "reports": 300,
        "refresh_schedule": 900,
        "refresh_history": 120,
        "job_instances": 120,
        "job_schedules": 900,
        # An endpoint with no row of its own.
        "not-an-endpoint": 120,
    }
    for endpoint, seconds in rows.items():
        cached = entry(endpoint)
        last = START + timedelta(seconds=seconds - 1)
        assert cached.state(now=last) == snapshots.FRESH, endpoint
        assert cached.state(now=last + SECOND) == snapshots.STALE, endpoint


def test_a_stale_answer_is_served_for_24_hours_and_no_longer() -> None:
    cached = entry("items")  # fresh for 300 seconds
    last = START + timedelta(seconds=300) + timedelta(hours=24) - SECOND
    after = last + SECOND
    assert cached.state(now=last) == snapshots.STALE and cached.servable(now=last)
    assert cached.state(now=after) == snapshots.EXPIRED
    assert not cached.servable(now=after)


def test_the_cache_holds_a_body_of_8_mib_and_not_a_byte_more(
    recorded_rest, rest_profile
) -> None:
    limit = 8 * MIB
    place = dict(profile="acme", tenant_id="t", endpoint="items", url="u")
    # The store counts the encoded payload: a string and its two quotes.
    assert snapshots.write(**place, payload="x" * (limit - 2)).payload
    with pytest.raises(snapshots.SnapshotError) as refused:
        snapshots.write(**place, payload="x" * (limit - 1))
    assert f"{limit}-byte cache limit" in str(refused.value)
    # The REST client counts the body as it was sent. The spaces after the
    # JSON make the body long and leave the payload short, so only the rule of
    # the client can refuse it.
    body = json.dumps({"value": [{"id": "one"}]}).encode()
    for size, cached in [(limit, True), (limit + 1, False)]:
        recorded_rest.scripted.append(httpx.Response(200, content=body.ljust(size)))
        with make_client(recorded_rest, rest_profile) as client:
            first = client.items(f"workspace-{size}")
            again = client.items(f"workspace-{size}")
        assert first.rows == ({"id": "one"},), size
        assert again.from_cache is cached, size
        noted = any("not cached" in note for note in client.revalidation_notes)
        assert noted is not cached, size


# -- the REST client --------------------------------------------------------


def test_a_history_read_names_how_many_runs_it_asks_for(
    estate_client, rest_profile
) -> None:
    def tops() -> list[str]:
        return [
            str(request.url).rsplit("?", 1)[-1]
            for request in estate_client.requests
            if request.url.path.endswith("/refreshes")
        ]

    estate.RestSweep().refreshes(account=rest_profile, workspace_id=WORKSPACE)
    assert tops() == ["$top=60"], "the sweep asks for the last 60 runs"
    estate_client.requests.clear()
    with make_client(estate_client, rest_profile, fresh=True) as client:
        client.refresh_history(WORKSPACE, DATASET)
    assert tops() == ["$top=20"], "a read that names no number asks for 20"


def test_each_http_client_is_built_with_its_timeout(recorded_rest, rest_profile):
    with tenant.http_client() as lookup:
        assert lookup.timeout == httpx.Timeout(5.0), "the tenant lookup"
    with make_client(recorded_rest, rest_profile) as client:
        assert client._http.timeout == httpx.Timeout(30.0), "the REST client"


def test_a_read_is_tried_four_times_with_a_longer_wait_each_time(
    recorded_rest, rest_profile
) -> None:
    for failures, answered in [(3, True), (4, False)]:
        recorded_rest.requests.clear()
        delays: list[float] = []
        for _ in range(failures):
            recorded_rest.queue(503)
        with make_client(
            recorded_rest, rest_profile, fresh=True, sleep=delays.append
        ) as client:
            if answered:
                assert client.workspaces().rows
            else:
                with pytest.raises(fc.RestError) as gave_up:
                    client.workspaces()
                assert "after 4 attempts" in str(gave_up.value)
        assert len(recorded_rest.requests) == 4, failures
        assert delays == [0.5, 1.0, 2.0], failures


def test_a_named_wait_of_sixty_seconds_is_waited_and_a_longer_one_is_not(
    recorded_rest, rest_profile
) -> None:
    for wait, waited in [(60, True), (61, False)]:
        recorded_rest.requests.clear()
        delays: list[float] = []
        recorded_rest.queue(429, headers={"Retry-After": str(wait)})
        with make_client(
            recorded_rest, rest_profile, fresh=True, sleep=delays.append
        ) as client:
            if waited:
                assert client.workspaces().rows
            else:
                with pytest.raises(fc.ThrottledError) as stopped:
                    client.workspaces()
                assert stopped.value.retry_after == float(wait)
        assert delays == ([float(wait)] if waited else []), wait
        assert len(recorded_rest.requests) == (2 if waited else 1), wait


def test_only_a_throttle_and_four_server_errors_are_tried_again(
    recorded_rest, rest_profile
) -> None:
    rows = [(status, True) for status in (429, 500, 502, 503, 504)]
    rows += [(status, False) for status in (400, 401, 404, 428, 430, 499, 501, 505)]
    # A redirect is no answer: it is not followed, and its body is not read.
    rows += [(status, False) for status in (300, 302, 304, 399)]
    for status, again in rows:
        recorded_rest.requests.clear()
        recorded_rest.queue(status)
        with make_client(recorded_rest, rest_profile, fresh=True) as client:
            if again:
                assert client.workspaces().rows, status
            else:
                with pytest.raises(fc.RestError) as failed:
                    client.workspaces()
                assert failed.value.status_code == status
        assert len(recorded_rest.requests) == (2 if again else 1), status


def test_a_diagnostic_header_value_is_cut_at_64_characters() -> None:
    request = httpx.Request("GET", "https://api.fabric.microsoft.com/v1/workspaces")
    for length, shown in [(64, "7" * 64), (65, "7" * 64 + "…")]:
        response = httpx.Response(
            403, headers={"RequestId": "7" * length}, request=request
        )
        said = fc.describe_response(response).lower()
        assert said.endswith(f"status 403, requestid={shown}"), length


def test_the_short_form_of_a_call_reads_inside_fixed_limits() -> None:
    host = "https://api.example.invalid/v1"
    rows = [
        # The name is the last word of the path, up to 40 letters.
        (f"GET {host}/{'a' * 40} failed, status 403", f"GET {'a' * 40}, status 403"),
        (f"GET {host}/{'a' * 41} failed, status 403", "GET call, status 403"),
        # The method is read from the 24 characters in front of the URL.
        (f"GET{' ' * 21}{host}/items failed, status 403", "GET items, status 403"),
        (f"GET{' ' * 22}{host}/items failed, status 403", ""),
        # The cause is read from the 200 characters behind the URL.
        (f"GET {host}/items {'x' * 188} status 403", "GET items, status 403"),
        (f"GET {host}/items {'x' * 189} status 403", "GET items, failed"),
    ]
    for message, short in rows:
        assert fc.call_of(message) == short, message


# -- a profile --------------------------------------------------------------


def test_a_profile_name_holds_32_characters_and_not_33(rest_profile) -> None:
    for length, valid in [(1, True), (32, True), (33, False)]:
        profile = replace(rest_profile, name="a" * length)
        if valid:
            profile.validate()
            continue
        with pytest.raises(ProfileError) as refused:
            profile.validate()
        assert str(refused.value).startswith("invalid profile name"), length
        assert refused.value.field_name == "name", length
