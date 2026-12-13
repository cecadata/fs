"""The REST client — recorded responses only. The live gate is `test_rest_live.py`."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import RecordedRest
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import snapshots
from fabricsensei.core.budget import RESERVE as FLOOR
from fabricsensei.core.config import CONFIG_DIR_ENV, state_path
from fabricsensei.fabric import client as fc
from fabricsensei.fabric.client import FabricClient, RateBudget, RestError, RetryPolicy

TOKEN = "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"
WORKSPACE = "aaaaaaaa-1111-2222-3333-444444444444"
DATASET = "dddddddd-1111-2222-3333-444444444444"
START = datetime(2026, 8, 29, 12, 0, 0, tzinfo=UTC)
HTTP_DATE = "%a, %d %b %Y %H:%M:%S GMT"
STALE_AFTER = snapshots.ttl_for(fc.ENDPOINT_ITEMS) + 1


class Clock:
    """A clock the test moves by hand, so ageing is exact, not slept for."""
    now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def make_client(rest, profile, **kwargs) -> FabricClient:
    kwargs.setdefault("token_provider", lambda: TOKEN)
    kwargs.setdefault("sleep", lambda seconds: None)
    return FabricClient(profile, transport=rest.transport, **kwargs)


def cached_entry(rest, profile, endpoint: str, index: int = 0):
    url = str(rest.requests[index].url)
    return snapshots.read(
        profile=profile.name, tenant_id=profile.tenant_id, endpoint=endpoint, url=url,
        account=profile.microsoft_account,
    )


@pytest.fixture
def scene(monkeypatch, tmp_path):
    """Each call: a new transport and an empty state database (cache, ledger)."""
    numbers = iter(range(100))

    def new() -> RecordedRest:
        monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / f"scene{next(numbers)}"))
        return RecordedRest()
    return new


def test_every_wrapper_reads_its_recording_from_its_own_api(scene, rest_profile):
    """Items come from the Fabric API, the rest of these from the Power BI API."""
    rest = scene()
    with make_client(rest, rest_profile) as client:
        workspaces = client.workspaces()
        items = client.items(WORKSPACE)
        datasets = client.datasets(WORKSPACE)
        history = client.refresh_history(WORKSPACE, DATASET, top=5)
        reports = client.reports(WORKSPACE)
        schedule = client.refresh_schedule(WORKSPACE, DATASET)
    assert [row["displayName"] for row in workspaces.rows] == ["Sales", "Operations"]
    assert {row["type"] for row in items.rows} == {"SemanticModel", "Report"}
    assert datasets.rows[0]["name"] == "Sales"
    assert history.rows[0]["status"] == "Completed"
    report_types = {row["reportType"] for row in reports.rows}
    assert report_types == {"PowerBIReport", "PaginatedReport"}
    assert schedule.rows[0]["localTimeZoneId"] == "Eastern Standard Time"
    paths = [str(request.url) for request in rest.requests]
    assert len(paths) == 6
    assert paths[1].endswith(f"/workspaces/{WORKSPACE}/items")
    assert "api.fabric.microsoft.com" in paths[1]
    assert all("api.powerbi.com" in path for path in paths[3:])
    assert paths[3].endswith(f"/datasets/{DATASET}/refreshes?$top=5")
    assert paths[4].endswith(f"/groups/{WORKSPACE}/reports")
    assert paths[5].endswith(f"/datasets/{DATASET}/refreshSchedule")
    # The endpoint name a wrapper caches under is the one the TTL table names.
    for index, endpoint in ((0, fc.ENDPOINT_WORKSPACES), (4, fc.ENDPOINT_REPORTS)):
        entry = cached_entry(rest, rest_profile, endpoint, index)
        assert entry is not None, endpoint
        assert entry.ttl_seconds == snapshots.TTL_SECONDS[endpoint], endpoint
    # A workspace list ages slowly, a refresh history by the minute, and a
    # schedule somebody edits twice a year is not re-read at that pace.
    ttl = snapshots.ttl_for
    assert ttl("workspaces") > ttl("refresh_history")
    assert ttl(fc.ENDPOINT_REFRESH_SCHEDULE) > ttl("refresh_history")
    assert ttl(fc.ENDPOINT_REPORTS) == ttl("items")
    assert ttl("not-an-endpoint") == snapshots.DEFAULT_TTL_SECONDS


def test_the_bearer_token_is_the_only_credential_sent(
    recorded_rest, rest_profile
) -> None:
    with make_client(recorded_rest, rest_profile) as client:
        client.workspaces()
    headers = recorded_rest.requests[0].headers
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Accept"] == "application/json"


def test_the_cache_serves_inside_the_ttl_and_never_past_the_grace(scene, rest_profile):
    rest, clock = scene(), Clock()
    with make_client(rest, rest_profile, clock=clock) as client:
        first = client.workspaces()
        live = client.refresh_schedule(WORKSPACE, DATASET)
        clock.advance(60)
        second = client.workspaces()
        cached = client.refresh_schedule(WORKSPACE, DATASET)
    assert (first.from_cache, second.from_cache, second.stale) == (False, True, False)
    assert second.rows == first.rows
    # `refreshSchedule` answers with an object, not a `value` array: a cache hit
    # must shape it as the live read does.
    assert cached.from_cache is True
    assert cached.rows == live.rows
    assert len(cached.rows) == 1
    assert len(rest.requests) == 2
    with make_client(rest, rest_profile, clock=clock, fresh=True) as client:
        assert client.workspaces().from_cache is False  # `fresh` bypasses the cache
    assert len(rest.requests) == 3
    with make_client(rest, rest_profile, clock=clock) as client:
        clock.advance(snapshots.STALE_GRACE_SECONDS + snapshots.ttl_for("workspaces"))
        assert client.workspaces().from_cache is False
    assert len(rest.requests) == 4


def test_a_stale_entry_is_served_and_revalidated_behind_it(scene, rest_profile) -> None:
    rest, clock = scene(), Clock()
    with make_client(rest, rest_profile, clock=clock) as client:
        client.items(WORKSPACE)
        clock.advance(STALE_AFTER)
        stale = client.items(WORKSPACE)
        # The answer is on screen before the revalidation is even finished.
        assert (stale.from_cache, stale.stale, stale.revalidating) == (True,) * 3
        assert stale.rows
    # Closing joins the revalidation, which made the second call and wrote back.
    assert len(rest.requests) == 2
    entry = cached_entry(rest, rest_profile, fc.ENDPOINT_ITEMS)
    assert entry is not None
    assert entry.state(now=clock.now) == snapshots.FRESH
    # A failed revalidation never fails the read: it is recorded, not raised.
    rest, clock, retry = scene(), Clock(), RetryPolicy(attempts=1)
    with make_client(rest, rest_profile, clock=clock, retry=retry) as client:
        client.items(WORKSPACE)
        clock.advance(STALE_AFTER)
        rest.queue(503)
        assert client.items(WORKSPACE).stale is True
    assert client.revalidation_notes
    # A close that races a stale read hands nothing to a pool that shuts down.
    rest, clock = scene(), Clock()
    client = make_client(rest, rest_profile, clock=clock)
    client.items(WORKSPACE)
    clock.advance(STALE_AFTER)
    client.close()
    stale = client.items(WORKSPACE)
    assert stale.stale is True
    assert stale.rows
    assert len(rest.requests) == 1


def test_the_cache_stores_the_body_and_no_header(scene, rest_profile, monkeypatch):
    """A request header can never reach SQLite — only the response body does."""
    with make_client(scene(), rest_profile) as client:
        client.workspaces()
    raw = state_path().read_bytes()
    assert b"Sales" in raw
    assert TOKEN.encode() not in raw
    assert b"Authorization" not in raw
    # An oversized body is returned to the caller, but the cache does not keep it.
    rest = scene()
    monkeypatch.setattr(fc, "MAX_CACHED_BYTES", 32)
    with make_client(rest, rest_profile) as client:
        first = client.workspaces()
        second = client.workspaces()
    assert first.rows
    assert second.from_cache is False
    assert len(rest.requests) == 2
    assert any("not cached" in note for note in client.revalidation_notes)


def test_a_throttle_or_a_server_error_waits_then_reads(scene, rest_profile) -> None:
    base = RetryPolicy().base_delay
    in_30_seconds = (START + timedelta(seconds=30)).strftime(HTTP_DATE)
    cases = [
        ([(429, {"Retry-After": "17"})], [17.0]),
        ([(429, {"Retry-After": in_30_seconds})], [30.0]),
        # `Retry-After: 0` is "soon", not "with no gap" — no hot loop.
        ([(429, {"Retry-After": "0"})], [base]),
        ([(429, {"Retry-After": "-30"})], [base]),
        ([(429, {})], [0.5]),
        ([(503, {})] * 3, [0.5, 1.0, 2.0]),
    ]
    for answers, want in cases:
        rest, delays = scene(), []
        for status, headers in answers:
            rest.queue(status, headers=headers)
        with make_client(rest, rest_profile, clock=Clock(), sleep=delays.append) as c:
            assert c.workspaces().rows, answers
        assert delays == want, answers
        assert all(delay > 0 for delay in delays), answers
        assert len(rest.requests) == len(answers) + 1, answers
    past = (START - timedelta(minutes=5)).strftime(HTTP_DATE)
    parsed = {"30": 30.0, "0": 0.0, "-5": 0.0, past: 0.0, "": None, "soon": None}
    for value, want in [*parsed.items(), (None, None)]:
        assert fc.parse_retry_after(value, now=START) == want, value


def test_a_throttle_this_client_cannot_wait_out_stops_the_read(scene, rest_profile):
    """A ten-minute wait shortened to sixty seconds is a retry, not a wait."""
    rest, delays, retry = scene(), [], RetryPolicy(max_delay=60.0)
    rest.queue(429, headers={"Retry-After": "9999"})
    with make_client(rest, rest_profile, sleep=delays.append, retry=retry) as client:
        with pytest.raises(fc.ThrottledError) as caught:
            client.workspaces()
    assert delays == []
    assert len(rest.requests) == 1
    assert "longer than this client waits" in str(caught.value)
    rest = scene()
    for _ in range(3):
        rest.queue(429, headers={"Retry-After": "1"})
    with make_client(rest, rest_profile, retry=RetryPolicy(attempts=3)) as client:
        with pytest.raises(fc.ThrottledError) as caught:
            client.workspaces()
    assert caught.value.status_code == 429
    assert len(rest.requests) == 3


def test_a_transport_failure_is_retried_and_a_client_error_is_not(scene, rest_profile):
    rest, retry = scene(), RetryPolicy(attempts=2)
    rest.queue_error(httpx.ConnectError("connection refused"))
    with make_client(rest, rest_profile) as client:
        assert client.workspaces().rows
    for _ in range(2):
        rest.queue_error(httpx.ConnectError("connection refused"))
    with make_client(rest, rest_profile, retry=retry, fresh=True) as client:
        with pytest.raises(RestError) as caught:
            client.items(WORKSPACE)
    assert "ConnectError" in str(caught.value)
    rest = scene()
    rest.queue(403, body={"error": {"message": "no access"}})
    with make_client(rest, rest_profile) as client:
        with pytest.raises(RestError) as caught:
            client.workspaces()
    assert caught.value.status_code == 403
    assert len(rest.requests) == 1
    assert "no access" not in str(caught.value)  # the tenant's prose stays out


def test_a_list_body_with_no_row_array_is_an_error_and_an_empty_one_is_an_answer(
    scene, rest_profile
) -> None:
    """A `200` with no `value`, or a `value` that is no array, is not "zero
    rows". It raises, and it is never cached. An empty array is zero rows."""
    for body, rows in [
        ({}, None),
        ({"values": []}, None),
        ({"value": None}, None),
        ({"value": "abc"}, None),
        ({"value": {"id": "x"}}, None),
        ({"value": 7}, None),
        # A row that is no object: never a shorter list.
        ({"value": [None, 1, "bad"]}, None),
        ({"value": [{"id": "one"}, None]}, None),
        # A bare array is held to the same rule.
        ([42], None),
        ([{"id": "one"}, 42], None),
        ([{"id": "one"}], 1),
        ("abc", None),
        (7, None),
        (None, None),
        ({"value": []}, 0),
        ([], 0),
        ({"value": [{"id": "x"}]}, 1),
    ]:
        rest = scene()
        # `content`, not `json=`: httpx sends no body at all for `json=None`.
        rest.scripted.append(httpx.Response(200, content=json.dumps(body)))
        with make_client(rest, rest_profile) as client:
            if rows is not None:
                assert len(client.items(WORKSPACE).rows) == rows, body
                continue
            with pytest.raises(RestError) as caught:
                client.items(WORKSPACE)
            assert not isinstance(caught.value, fc.ThrottledError), body
            # No "status 200" on it: that reads as a success in a note.
            assert caught.value.status_code is None, body
            assert "status" not in str(caught.value), body
            assert fc.call_of(str(caught.value)) == "GET items, no row list", body
            assert cached_entry(rest, rest_profile, fc.ENDPOINT_ITEMS) is None, body
            # The next read asks again: the recording answers, with its rows.
            assert client.items(WORKSPACE).rows, body
        assert len(rest.requests) == 2, body

    # A snapshot that already holds such a body is no snapshot. No call ran,
    # so it is never a failed `GET`: (cached_only, requests sent).
    for cached_only, sent in [(False, 1), (True, 0)]:
        rest = scene()
        with make_client(rest, rest_profile) as client:
            good = client.items(WORKSPACE).rows
        url = str(rest.requests[0].url)
        place = dict(
            profile=rest_profile.name,
            tenant_id=rest_profile.tenant_id,
            account=rest_profile.microsoft_account,
            endpoint=fc.ENDPOINT_ITEMS,
            url=url,
        )
        snapshots.write(**place, payload={"value": "none"})
        rest.requests.clear()
        with make_client(rest, rest_profile, cached_only=cached_only) as client:
            if cached_only:
                with pytest.raises(fc.NotCachedError):
                    client.items(WORKSPACE)
            else:
                read = client.items(WORKSPACE)
                assert (read.rows, read.from_cache) == (good, False)
                # The fetch replaced the bad body.
                assert snapshots.read(**place).payload != {"value": "none"}
        assert len(rest.requests) == sent, cached_only


def test_the_rate_budget_is_a_persisted_sliding_window(scene, rest_profile) -> None:
    def budget(limit: int, window: int = 3600) -> RateBudget:
        return RateBudget(profile=rest_profile.name, limit=limit, window_seconds=window)

    def spend(rest, clock, ledger, calls: int) -> None:
        kwargs = {"clock": clock, "budget": ledger, "fresh": True}
        with make_client(rest, rest_profile, **kwargs) as client:
            for _ in range(calls):
                client.workspaces()
    # A call past the limit is refused, also by a second client: two clients are
    # two `fs` processes for the ledger, and the second inherits the spend.
    rest, clock, ledger = scene(), Clock(), budget(2)
    for ledger_of_process in (ledger, budget(2)):
        with pytest.raises(fc.RateBudgetExceededError):
            spend(rest, clock, ledger_of_process, 3)
    assert ledger.remaining(now=clock.now) == 0
    assert len(rest.requests) == 2
    # The window slides.
    rest, clock, ledger = scene(), Clock(), budget(1, 60)
    spend(rest, clock, ledger, 1)
    clock.advance(61)
    spend(rest, clock, ledger, 1)
    assert len(rest.requests) == 2
    # A retried call is still a call the tenant counted.
    rest, clock, ledger = scene(), Clock(), budget(20)
    rest.queue(429, headers={"Retry-After": "1"})
    with make_client(rest, rest_profile, clock=clock, budget=ledger) as client:
        client.workspaces()
    assert ledger.spent(now=clock.now) == 2
    assert ledger.remaining(now=clock.now) == 18
    # One profile's spend is not another's: they read separate ledgers.
    rest, clock, ledger = scene(), Clock(), fc.budget_for(rest_profile.name)
    spend(rest, clock, ledger, 1)
    assert ledger.spent(now=clock.now) == 1
    assert fc.budget_for("beta").spent(now=clock.now) == 0


def test_a_retry_does_not_start_at_the_reserve(scene, rest_profile) -> None:
    """A retry is one more call. None starts when `keep` calls or fewer are
    left, so a read that starts one call above the reserve ends at the
    reserve. The read then ends as a spent budget, with no wait. After a
    `429` it ends as that throttle: the tenant said to wait."""
    floor = FLOOR
    refused = httpx.ConnectError("connection refused")
    spent, throttled = fc.RateBudgetExceededError, fc.ThrottledError
    rows = [
        # (calls left, keep, answers before the recording, calls sent, error)
        (floor + 1, None, [503], 1, spent),
        (floor + 1, None, [refused], 1, spent),
        (floor + 1, None, [429], 1, throttled),
        (floor + 2, None, [503], 2, None),
        (floor + 3, None, [503, 503, 503], 3, spent),
        (floor + 4, None, [503, 503, 503], 4, None),
        # A caller that keeps more than the reserve: the retry stops there.
        (31, 30, [503], 1, spent),
        (32, 30, [503], 2, None),
        # The first call of a read is the caller's to stop: it is sent.
        (floor, None, [], 1, None),
    ]
    for row in rows:
        left, keep, answers, sent, error = row
        rest, clock, delays = scene(), Clock(), []
        ledger = RateBudget(profile=rest_profile.name, limit=left)
        for answer in answers:
            if isinstance(answer, int):
                rest.queue(answer)
            else:
                rest.queue_error(answer)
        kwargs = {"clock": clock, "budget": ledger, "sleep": delays.append}
        with make_client(rest, rest_profile, **kwargs) as client:
            assert client.keep == floor, "the reserve, with no caller"
            client.keep = keep or client.keep
            if error is None:
                assert client.workspaces().rows, row
            else:
                with pytest.raises(error) as caught:
                    client.workspaces()
                assert type(caught.value) is error, row
                said = str(caught.value)
                assert f"budget keeps {client.keep} calls" in said, row
                # The error says why the retry was wanted too, and the short
                # note keeps both.
                why = {503: "status 503", 429: "throttled"}.get(
                    answers[-1], "no connection"
                )
                assert fc.short_call(said).endswith(f"GET workspaces, {why}"), row
                assert ("budget" in fc.short_call(said)) == (error is spent), row
                assert ledger.remaining(now=clock.now) == client.keep, row
        assert len(rest.requests) == sent, row
        assert ledger.remaining(now=clock.now) == left - sent, row
        # A retry that was refused never waited for its turn.
        assert len(delays) == sent - 1, row


def test_a_throttle_that_ends_a_read_stops_the_reads_left_of_the_client(
    scene, rest_profile
) -> None:
    """A client whose read ended throttled sends no other read: each one ends
    as that throttle, with no call. So no loop asks again for each item left."""
    wait = {"Retry-After": "7"}
    rows = [
        # (answers, calls left, how the read ends, the wait every read carries)
        ([(429, {"Retry-After": "9999"})], 180, fc.ThrottledError, 9999.0),
        ([(429, wait)] * 4, 180, fc.ThrottledError, 7.0),
        ([(429, {})] * 4, 180, fc.ThrottledError, None),
        # The budget held the retry, and the answer before it was a 429: the
        # read ends as that throttle, with its wait.
        ([(429, wait)], FLOOR + 1, fc.ThrottledError, 7.0),
    ]
    for row in rows:
        answers, left, error, seconds = row
        rest = scene()
        for status, headers in answers:
            rest.queue(status, headers=headers)
        ledger = RateBudget(profile=rest_profile.name, limit=left)
        with make_client(rest, rest_profile, budget=ledger, fresh=True) as client:
            with pytest.raises(error):
                client.items(WORKSPACE)
            sent = len(rest.requests)
            assert sent == len(answers), row
            for read, call in [
                (client.workspaces, "GET workspaces, throttled"),
                (lambda: client.items(WORKSPACE), "GET items, throttled"),
                (
                    lambda: client.refresh_history(WORKSPACE, DATASET),
                    "GET refreshes, throttled",
                ),
                (
                    lambda: client.job_instances(WORKSPACE, DATASET),
                    "GET instances, throttled",
                ),
            ]:
                with pytest.raises(fc.ThrottledError) as caught:
                    read()
                assert caught.value.retry_after == seconds, row
                assert fc.call_of(str(caught.value)) == call, row
            assert len(rest.requests) == sent, row
        # The stop is the client's: the next command asks the tenant again.
        with make_client(rest, rest_profile, fresh=True) as client:
            assert client.workspaces().rows, row

    # A throttle that a retry got past stops nothing. An error that is no
    # throttle stops nothing.
    for answers in ([429], [503] * 4, [403]):
        rest = scene()
        for status in answers:
            rest.queue(status)
        with make_client(rest, rest_profile, fresh=True) as client:
            try:
                client.items(WORKSPACE)
            except RestError as exc:
                assert not isinstance(exc, fc.ThrottledError), answers
            assert client.throttled is None, answers
            assert client.workspaces().rows, answers


def test_a_list_read_follows_the_next_page_inside_the_budget(
    scene, rest_profile
) -> None:
    """The lists of workspaces, items, datasets and reports are read to the
    last page: one call for each page, one snapshot for the whole list. The
    list is whole or it is an error. A history stays at one page."""
    fabric = f"{fc.FABRIC_BASE_URL}/workspaces"
    group = f"{fc.POWERBI_BASE_URL}/groups/{WORKSPACE}"

    def page(number: int, **more: object) -> dict:
        return {"value": [{"id": f"row-{number}"}], **more}

    lists = [
        # (endpoint, the read, its URL, how the body names the next page)
        (fc.ENDPOINT_WORKSPACES, lambda c: c.workspaces(), fabric, "uri"),
        (fc.ENDPOINT_WORKSPACES, lambda c: c.workspaces(), fabric, "token"),
        (
            fc.ENDPOINT_ITEMS,
            lambda c: c.items(WORKSPACE),
            f"{fabric}/{WORKSPACE}/items",
            "token",
        ),
        (
            fc.ENDPOINT_DATASETS,
            lambda c: c.datasets(WORKSPACE),
            f"{group}/datasets",
            "uri",
        ),
        (
            fc.ENDPOINT_REPORTS,
            lambda c: c.reports(WORKSPACE),
            f"{group}/reports",
            "uri",
        ),
    ]
    for endpoint, read, url, style in lists:
        case = (endpoint, style)
        rest, clock = scene(), Clock()
        ledger = RateBudget(profile=rest_profile.name, limit=FLOOR + 3)
        if style == "uri":
            # The token of a body that holds both is not used: the URI is.
            nexts = [f"{url}?continuationToken=t{n}" for n in (1, 2)]
            rest.queue(200, body=page(0, continuationUri=nexts[0]))
            rest.queue(
                200, body=page(1, continuationUri=nexts[1], continuationToken="x")
            )
        else:
            nexts = [f"{url}?continuationToken={t}" for t in ("t%2F1", "t%262")]
            rest.queue(200, body=page(0, continuationToken="t/1"))
            rest.queue(200, body=page(1, continuationToken="t&2"))
        rest.queue(200, body=page(2))
        with make_client(rest, rest_profile, clock=clock, budget=ledger) as client:
            first = read(client)
            again = read(client)
        assert [row["id"] for row in first.rows] == ["row-0", "row-1", "row-2"], case
        assert [str(request.url) for request in rest.requests] == [url, *nexts], case
        assert all(request.method == "GET" for request in rest.requests), case
        # Each page is one call in the ledger, down to the reserve and no more.
        assert ledger.remaining(now=clock.now) == FLOOR, case
        # One snapshot, under the URL of the first page, with every row.
        assert (again.from_cache, again.rows) == (True, first.rows), case
        assert not first.more and not again.more, case
        assert len(cached_entry(rest, rest_profile, endpoint).payload["value"]) == 3

    other = "https://collector.example.invalid/v1/workspaces?continuationToken=t"
    plain = fabric.replace("https://", "http://")
    port = fabric.replace(".com/", ".com:444/")
    user = fabric.replace("https://", "https://someone@")
    at = fabric.replace(".com/", ".com@collector.example.invalid/")
    SECRET = "continuationToken=NOT-IN-A-MESSAGE"
    endless = [page(n, continuationToken=f"t{n}") for n in range(fc.MAX_PAGES + 5)]
    two = [page(0, continuationToken="t"), page(1)]
    bad = [
        # (pages, calls left, the error, calls sent)
        # A bad page: the whole list is an error, never the pages before it.
        ([page(0, continuationToken="t"), {}], 180, RestError, 2),
        (
            [page(0, continuationToken="t"), {"value": [{"id": "x"}, 7]}],
            180,
            RestError,
            2,
        ),
        ([page(0, continuationToken=7)], 180, RestError, 1),
        ([page(0, continuationUri=["x"])], 180, RestError, 1),
        # A field of the wrong type is a bad page, also when it is falsey: it
        # never reads as "no next page".
        ([page(0, continuationToken=0)], 180, RestError, 1),
        ([page(0, continuationToken=[])], 180, RestError, 1),
        ([page(0, continuationToken={})], 180, RestError, 1),
        ([page(0, continuationToken=False)], 180, RestError, 1),
        ([page(0, continuationUri=0)], 180, RestError, 1),
        ([page(0, continuationUri={}, continuationToken="t")], 180, RestError, 1),
        # A next page that is no URL is a bad page, not a crash.
        ([page(0, continuationUri="https://[x")], 180, RestError, 1),
        ([page(0, continuationUri=f"{fabric}\x00?{SECRET}")], 180, RestError, 1),
        # A next page on another host, port or scheme, or with a user part, is
        # refused before any request: no token goes there.
        ([page(0, continuationUri=other)], 180, fc.UntrustedHostError, 1),
        ([page(0, continuationUri=f"{plain}?x=1")], 180, fc.UntrustedHostError, 1),
        ([page(0, continuationUri="/v1/workspaces")], 180, fc.UntrustedHostError, 1),
        ([page(0, continuationUri=f"{port}?{SECRET}")], 180, fc.UntrustedHostError, 1),
        ([page(0, continuationUri=f"{user}?{SECRET}")], 180, fc.UntrustedHostError, 1),
        ([page(0, continuationUri=f"{at}?{SECRET}")], 180, fc.UntrustedHostError, 1),
        # A list of more than `MAX_PAGES` pages: an error, not a shorter list.
        (endless, 180, RestError, fc.MAX_PAGES),
        # The budget ends between two pages: not read, and the reserve holds.
        (two, FLOOR + 1, fc.RateBudgetExceededError, 1),
        (two, 1, fc.RateBudgetExceededError, 1),
    ]  # fmt: skip
    for number, (pages, left, error, sent) in enumerate(bad):
        rest, clock = scene(), Clock()
        ledger = RateBudget(profile=rest_profile.name, limit=left)
        for body in pages:
            rest.queue(200, body=body)
        with make_client(rest, rest_profile, clock=clock, budget=ledger) as client:
            with pytest.raises(error) as caught:
                client.workspaces()
            assert type(caught.value) is error, number
            assert not isinstance(caught.value, fc.ThrottledError), number
            # No message holds the next page: its query is a token.
            said = str(caught.value)
            assert "NOT-IN-A-MESSAGE" not in said and "?" not in said, number
        assert len(rest.requests) == sent, number
        assert all(r.url.host == "api.fabric.microsoft.com" for r in rest.requests)
        assert all(r.url.port is None for r in rest.requests), number
        # Nothing is cached: no half list is served later as the whole list.
        assert cached_entry(rest, rest_profile, fc.ENDPOINT_WORKSPACES) is None, number
        assert ledger.remaining(now=clock.now) == left - sent, number

    # `MAX_PAGES` pages is a whole list.
    rest = scene()
    for body in [*endless[: fc.MAX_PAGES - 1], page(fc.MAX_PAGES - 1)]:
        rest.queue(200, body=body)
    with make_client(rest, rest_profile) as client:
        assert len(client.workspaces().rows) == fc.MAX_PAGES
    # Only an absent key, `null` and an empty text mean "no next page".
    for last in (page(0), page(0, continuationToken=None, continuationUri="")):
        rest = scene()
        rest.queue(200, body=last)
        with make_client(rest, rest_profile) as client:
            assert len(client.workspaces().rows) == 1, last
        assert len(rest.requests) == 1, last
    # A refresh history is one page: `more` says the tenant has more.
    rest = scene()
    rest.queue(200, body=page(0, continuationToken="t"))
    with make_client(rest, rest_profile) as client:
        assert client.refresh_history(WORKSPACE, DATASET).more
    assert len(rest.requests) == 1


def test_page_1_of_a_list_in_the_cache_is_never_served_as_the_list(
    scene, rest_profile
) -> None:
    """An older version stored page 1 of a list with its next page field.
    That is no snapshot of the list: a read asks the tenant, also when the
    entry is stale, and a cache-only read says "not cached"."""
    part = {"value": [{"id": "old"}], "continuationToken": "t"}
    rows = [
        # (endpoint, age in seconds, cached only, calls sent)
        (fc.ENDPOINT_WORKSPACES, 1, False, 1),
        (fc.ENDPOINT_WORKSPACES, snapshots.ttl_for("workspaces") + 1, False, 1),
        (fc.ENDPOINT_WORKSPACES, 1, True, 0),
        (fc.ENDPOINT_ITEMS, 1, False, 1),
        (fc.ENDPOINT_DATASETS, 1, True, 0),
        (fc.ENDPOINT_REPORTS, STALE_AFTER, False, 1),
    ]
    reads = {
        fc.ENDPOINT_WORKSPACES: lambda c: c.workspaces(),
        fc.ENDPOINT_ITEMS: lambda c: c.items(WORKSPACE),
        fc.ENDPOINT_DATASETS: lambda c: c.datasets(WORKSPACE),
        fc.ENDPOINT_REPORTS: lambda c: c.reports(WORKSPACE),
    }
    for row in rows:
        endpoint, age, cached_only, sent = row
        rest, clock = scene(), Clock()
        with make_client(rest, rest_profile, clock=clock) as client:
            whole = reads[endpoint](client).rows
        place = dict(
            profile=rest_profile.name,
            tenant_id=rest_profile.tenant_id,
            account=rest_profile.microsoft_account,
            endpoint=endpoint,
            url=str(rest.requests[0].url),
        )
        snapshots.write(**place, payload=part, fetched_utc=clock.now)
        rest.requests.clear()
        clock.advance(age)
        kwargs = {"clock": clock, "cached_only": cached_only}
        with make_client(rest, rest_profile, **kwargs) as client:
            if cached_only:
                with pytest.raises(fc.NotCachedError):
                    reads[endpoint](client)
            else:
                read = reads[endpoint](client)
                assert (read.rows, read.from_cache, read.stale) == (
                    whole,
                    False,
                    False,
                ), row
        assert len(rest.requests) == sent, row


def test_a_busy_call_ledger_is_a_read_that_did_not_answer(
    scene, rest_profile, monkeypatch
) -> None:
    """Another `fs` holds the ledger file ("database is locked"). No call is
    made, the error is the kind every caller handles, and no count is made
    up: a ledger that cannot be read gives no room."""
    rest, clock = scene(), Clock()
    ledger = RateBudget(profile=rest_profile.name)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked: /a/path/fs.db")

    monkeypatch.setattr(budget_ledger, "state", locked)
    with pytest.raises(fc.LedgerBusyError) as caught:
        ledger.take(now=START)
    said = str(caught.value)
    assert "the call ledger is busy" in said
    assert "database" not in said and "/a/path" not in said
    assert isinstance(caught.value, RestError)
    assert not isinstance(caught.value, fc.RateBudgetExceededError)
    assert ledger.remaining(now=START) == 0
    assert ledger.resumes_at(now=START) == START
    with make_client(rest, rest_profile, clock=clock, budget=ledger) as client:
        with pytest.raises(fc.LedgerBusyError):
            client.workspaces()
    assert rest.requests == []


def test_two_reads_cannot_both_spend_the_last_call_above_the_keep(
    scene, rest_profile
) -> None:
    """The check and the record of one call are one step. Two threads that
    both see 11 calls left, with 10 to keep: one call starts, not two."""
    for attempt in range(25):
        scene()
        ledger = RateBudget(profile=rest_profile.name, limit=FLOOR + 1)
        assert ledger.remaining(now=START) == FLOOR + 1
        barrier, took = threading.Barrier(2), []

        def spend(ledger=ledger, barrier=barrier, took=took) -> None:
            barrier.wait()
            try:
                ledger.take(now=START, keep=FLOOR)
            except fc.RateBudgetExceededError:
                took.append(False)
            else:
                took.append(True)

        threads = [threading.Thread(target=spend) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(took) == [False, True], attempt
        assert ledger.remaining(now=START) == FLOOR, attempt


def test_the_token_goes_to_a_trusted_host_only(recorded_rest, rest_profile) -> None:
    """The credential is minted for a tenant, not for whatever host is configured."""
    foreign = "https://collector.example.invalid/v1"
    with pytest.raises(fc.UntrustedHostError) as caught:
        make_client(recorded_rest, rest_profile, fabric_base_url=foreign)
    assert "collector.example.invalid" in str(caught.value)
    assert TOKEN not in str(caught.value)
    assert not recorded_rest.requests
    # A sovereign cloud is a real case — it just has to be said out loud.
    with make_client(
        recorded_rest,
        rest_profile,
        fabric_base_url="https://api.fabric.microsoft.example/v1",
        allowed_hosts=("api.fabric.microsoft.example", "api.powerbi.com"),
    ) as client:
        assert client.workspaces().rows
    # An id comes out of a tenant: it is escaped on the wire, so it cannot climb
    # the path or open a query string of its own.
    with make_client(recorded_rest, rest_profile) as client:
        client.items("../../evil?x=1")
    sent = recorded_rest.requests[-1].url
    assert sent.host == "api.fabric.microsoft.com"
    assert sent.raw_path == b"/v1/workspaces/..%2F..%2Fevil%3Fx%3D1/items"
    assert not sent.query


def test_the_token_comes_from_the_v01_auth_layer(
    recorded_rest, rest_profile, auth_provider, fake_keyring
) -> None:
    """No token provider is injected: the client goes through the auth port."""
    from fabricsensei.core import auth as auth_port
    auth_port.login(rest_profile, prompt=lambda message: None)
    with FabricClient(
        rest_profile, transport=recorded_rest.transport, sleep=lambda s: None
    ) as client:
        client.workspaces()
    sent = recorded_rest.requests[0].headers["Authorization"]
    assert sent == f"Bearer {auth_provider.token}"


def test_a_signed_out_profile_is_refused_before_any_call(
    recorded_rest, rest_profile, auth_provider, fake_keyring
) -> None:
    with FabricClient(rest_profile, transport=recorded_rest.transport) as client:
        with pytest.raises(fc.AuthRequiredError) as caught:
            client.workspaces()
    assert "fs auth login" in str(caught.value)
    assert not recorded_rest.requests


def test_an_error_message_carries_no_credential_and_no_query(
    recorded_rest, rest_profile
) -> None:
    secret = {"Authorization": f"Bearer {TOKEN}", "x-ms-continuation-token": "abc"}
    redacted = fc.redact_headers({**secret, "Api-Key": "abc", "RequestId": "keep-me"})
    assert TOKEN not in " ".join(redacted.values())
    assert redacted["x-ms-continuation-token"] == "<redacted>"
    assert redacted["Api-Key"] == "<redacted>"
    assert redacted["RequestId"] == "keep-me"
    target = fc.safe_target("https://example.invalid/a/b?sig=SECRET&x=1")
    assert target == "https://example.invalid/a/b"
    # A correlation id is short. Anything long is not one, and is truncated.
    recorded_rest.queue(403, headers={"RequestId": "R" * 500}).queue(403)
    with make_client(recorded_rest, rest_profile) as client:
        with pytest.raises(RestError) as capped:
            client.workspaces()
        with pytest.raises(RestError) as queried:
            client.refresh_history(WORKSPACE, DATASET)
    message = str(capped.value)
    assert "requestid=" in message.lower()
    assert "R" * 100 not in message
    assert len(message) < 300
    assert "$top" not in str(queried.value)
    assert TOKEN not in str(queried.value)


# -- the personal workspace (dogfood gap 3) -----------------------------

PERSONAL = "aaaaaaaa-0000-0000-0000-00000000000a"
SHARED = "aaaaaaaa-0000-0000-0000-00000000000b"
DENIED = "aaaaaaaa-0000-0000-0000-00000000000c"


class TwoPaths:
    """A tenant that reads "My workspace" at `/myorg/...` only, as the
    Power BI API does: its `/groups/<id>/...` path answers 401. `DENIED` is
    a group that refuses this account: 401 too, and no personal workspace."""

    def __init__(self, listed: str = PERSONAL, list_status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        #: The id the workspace list calls `Personal`, and how it answers.
        self.listed = listed
        self.list_status = list_status

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v1/workspaces":
            rows = [
                {"id": wid, "type": "Personal" if wid == self.listed else "Workspace"}
                for wid in (PERSONAL, SHARED, DENIED)
            ]
            return httpx.Response(self.list_status, json={"value": rows})
        if f"/groups/{PERSONAL}/" in path or f"/groups/{DENIED}/" in path:
            return httpx.Response(401, json={})
        if path.endswith("/refreshSchedule"):
            return httpx.Response(200, json={"enabled": True})
        return httpx.Response(200, json={"value": [{"id": "x"}]})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def paths(self) -> list[str]:
        """The paths asked, with the Power BI prefix cut, the query kept."""
        return [
            str(r.url.raw_path.decode()).removeprefix("/v1.0/myorg")
            for r in self.requests
        ]


def test_a_personal_workspace_is_read_at_myorg_and_a_group_never_is(
    scene, rest_profile
) -> None:
    """Every Power BI read of "My workspace" goes to `/myorg/...`, proven by
    the 401 its group path gets. A group that answers 401 stays a 401: its
    reads never move to `/myorg/`, which is another workspace. A revert of
    the routing fails rows 1, 3 and 4; a revert of the guard fails row 5."""
    calls = {
        "datasets": lambda c, w: c.datasets(w),
        "reports": lambda c, w: c.reports(w),
        "history": lambda c, w: c.refresh_history(w, "ds", top=3),
        "schedule": lambda c, w: c.refresh_schedule(w, "ds"),
    }
    ds = "/datasets/ds"
    table = [
        # (list snapshot first, reads, the paths asked, a status raised)
        (False, [("datasets", PERSONAL)],
         [f"/groups/{PERSONAL}/datasets", "/v1/workspaces", "/datasets"], None),
        # Learned once per client: the second read goes there straight.
        (False, [("datasets", PERSONAL), ("reports", PERSONAL)],
         [f"/groups/{PERSONAL}/datasets", "/v1/workspaces", "/datasets",
          "/reports"], None),
        # A snapshot of the list: no 401 and no list call at all.
        (True, [("history", PERSONAL)], [f"{ds}/refreshes?$top=3"], None),
        (True, [("schedule", PERSONAL)], [f"{ds}/refreshSchedule"], None),
        (False, [("datasets", DENIED)],
         [f"/groups/{DENIED}/datasets", "/v1/workspaces"], 401),
        (True, [("schedule", DENIED)], [f"/groups/{DENIED}{ds}/refreshSchedule"],
         401),
        (False, [("reports", SHARED)], [f"/groups/{SHARED}/reports"], None),
    ]  # fmt: skip
    for primed, reads, want, raised in table:
        scene()
        tenant = TwoPaths()
        if primed:
            with make_client(tenant, rest_profile) as client:
                assert client.personal_workspace(PERSONAL) is True
            tenant.requests.clear()
        with make_client(tenant, rest_profile) as client:
            try:
                for name, workspace in reads:
                    calls[name](client, workspace)
            except RestError as exc:
                assert exc.status_code == raised, reads
            else:
                assert raised is None, reads
            learned = primed or "/v1/workspaces" in want
            assert client.is_personal(PERSONAL) is learned, reads
            assert not client.is_personal(SHARED), reads
        assert tenant.paths() == want, reads


def test_a_shared_workspace_never_moves_to_myorg_on_an_untrusted_list(
    scene, rest_profile
) -> None:
    """Dogfood triage of #243: the list that names "My workspace" is bound to
    the account and to an age. A list written for another account, a list
    past `PERSONAL_MAX_AGE`, and a list that clashes are not trusted: a
    shared workspace stays a group. The fallback list read keeps the reserve
    and tries once; when it does not answer, the first 401 is raised."""
    from dataclasses import replace

    other = replace(rest_profile, microsoft_account="someone@example.invalid")
    late = fc.PERSONAL_MAX_AGE.total_seconds() + 1
    group = f"/groups/{SHARED}/reports"
    table = [
        # (the list primed calls SHARED personal, as: account, clock skip,
        #  list status, budget limit, read, the paths asked, a status raised)
        ("other account", other, 0, 200, None, SHARED, [group], None),
        ("expired", rest_profile, late, 200, None, SHARED, [group], None),
        # A clock set back: the snapshot is from the future, not trusted.
        ("clock set back", rest_profile, -3600, 200, None, SHARED, [group], None),
        ("fresh, same account", rest_profile, 0, 200, None, SHARED,
         ["/reports"], None),
        ("list answers 500", None, 0, 500, None, PERSONAL,
         [f"/groups/{PERSONAL}/reports", "/v1/workspaces"], 401),
        ("reserve + 1", None, 0, 200, FLOOR + 1, PERSONAL,
         [f"/groups/{PERSONAL}/reports"], 401),
    ]  # fmt: skip
    for name, reader, skip, status, limit, workspace, want, raised in table:
        scene()
        clock = Clock()
        if reader is not None:
            # A list written for the account of the fixture profile that
            # calls SHARED personal: a lie, or a list from another account.
            primer = TwoPaths(listed=SHARED)
            with make_client(primer, rest_profile, clock=clock) as client:
                assert client.personal_workspace(SHARED) is True
        clock.advance(skip)
        tenant = TwoPaths(list_status=status)
        budget = RateBudget(profile=rest_profile.name, limit=limit) if limit else None
        with make_client(
            tenant, reader or rest_profile, clock=clock, budget=budget
        ) as client:
            try:
                client.reports(workspace)
            except RestError as exc:
                assert exc.status_code == raised, name
            else:
                assert raised is None, name
        assert tenant.paths() == want, name


def test_only_one_unclashing_personal_id_is_trusted() -> None:
    p, s = PERSONAL, SHARED
    table = [
        ([{"id": p, "type": "Personal"}, {"id": s, "type": "Workspace"}], {p}),
        ([{"id": p, "type": "Personal"}, {"id": s, "type": "Personal"}], set()),
        ([{"id": p, "type": "Personal"}, {"id": p, "type": "Workspace"}], set()),
        ([{"id": p.upper(), "type": "Personal"}], {p}),
        ([{"id": s, "type": "Workspace"}], set()),
        # A type that is no text is unknown: never personal, never a crash.
        ([{"id": p, "type": ["Personal"]}], set()),
        ([{"id": p, "type": {"kind": "Personal"}}, {"id": s, "type": None}], set()),
    ]
    for rows, want in table:
        assert fc.personal_ids(rows) == want, rows
    # Shared is only a type that is text and not `Personal`.
    odd = [{"id": p, "type": ["x"]}, {"id": s, "type": "Workspace"}]
    assert fc.classify(odd) == (frozenset(), frozenset({s}))
    two = [{"id": p, "type": "Personal"}, {"id": s, "type": "Personal"}]
    assert fc.classify(two) is None


def test_a_status_picks_its_hint() -> None:
    """A 401 is the sign-in and a 403 a permission (dogfood gap 10): never
    a fact about the model."""
    table = [
        (401, "the sign-in was refused: run `fs auth login acme`"),
        (403, "this account has no permission for the read: ask a tenant admin"),
        (429, "the tenant is throttling: run it again later"),
        (None, "no answer: check the network, or run `fs auth login acme`"),
        (500, "status 500: run it again later"),
    ]
    for status, want in table:
        assert fc.status_hint(status, "acme") == want, status


@pytest.mark.parametrize(
    "base",
    [
        "http://api.fabric.microsoft.com/v1",
        "https://api.fabric.microsoft.com:8443/v1",
        "https://someone:pw" + "@api.fabric.microsoft.com/v1",
    ],
)
def test_a_base_url_must_be_https_on_443_with_no_user_part(
    rest_profile, recorded_rest, base: str
) -> None:
    with pytest.raises(fc.UntrustedHostError, match="https on port 443"):
        FabricClient(
            rest_profile, transport=recorded_rest.transport, fabric_base_url=base
        )
    ok = "https://api.fabric.microsoft.com:443/v1"
    FabricClient(rest_profile, transport=recorded_rest.transport, fabric_base_url=ok)
