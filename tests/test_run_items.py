"""Run items: the job history of the five item types that run a job (#141).

Core, and `fs blip` with and without `--json`. Every body under
`rest_recorded/` that this file reads is built from the documented response
shape, not from a tenant: the maintainer's tenant holds no run item to record
(`rest_recorded/sources.json`).
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from conftest import FIXTURE_TOKEN, RecordedRest, load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli import status as status_cmd
from fabricsensei.cli.screens import blip
from fabricsensei.core import (
    activity,
    board,
    checks,
    fleet,
    radar,
    refresh,
    runs,
    snapshots,
)
from fabricsensei.core import budget as budget_ledger
from fabricsensei.fabric import client as fc
from fabricsensei.fabric import estate as estate_mod

runner = CliRunner()

SRC = Path(__file__).parent.parent / "src" / "fabricsensei"
TENANT = "11111111-2222-3333-4444-555555555555"
WS = "00000000-0000-0000-0000-0000000000p0"
MODEL = "dddddddd-1111-2222-3333-444444444444"
#: A Friday, 08:00 in the zone of the schedule fixture.
NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)

#: The five types: (item type, item id, instances fixture, schedule job type).
TYPES = [
    ("Notebook", "aaaaaaaa-aaaa-aaaa-aaaa-000000000001", "notebook", "RunNotebook"),
    ("DataPipeline", "aaaaaaaa-aaaa-aaaa-aaaa-000000000002", "pipeline", "Pipeline"),
    ("Dataflow", "aaaaaaaa-aaaa-aaaa-aaaa-000000000003", "dataflow", "Execute"),
    (
        "SparkJobDefinition",
        "aaaaaaaa-aaaa-aaaa-aaaa-000000000004",
        "spark_job",
        "sparkjob",
    ),
    ("CopyJob", "aaaaaaaa-aaaa-aaaa-aaaa-000000000005", "copy_job", "Execute"),
]
RUN_NAMES = (
    "Nightly Load", "Orders Ingest", "Vendors Clean", "Forecast Train", "Returns Copy",
)  # fmt: skip
WRITES = {"POST", "PUT", "PATCH", "DELETE"}


def instances(name: str) -> list[dict]:
    return load_rest_fixture(f"job_instances_{name}")["value"]


def history(name: str) -> refresh.RefreshHealth:
    return runs.summarize_runs(runs.parse_job_instances(instances(name)))


def serve(
    rest, monkeypatch, *, items="items_run_items", answers=None, schedules=None
) -> None:
    """Answer the item list, and each job history and schedule by its item id.

    `items` is a fixture name or a body. `answers` maps an item id to a status
    code, to a status code with its headers, or to a body. An id with no entry
    gets the fixture of its type, and an id of no type gets the notebook's.
    `schedules` maps an item id to a status code or to a body, and an id with
    no entry gets the fixture.
    """
    by_id = {item_id: f"job_instances_{name}" for _, item_id, name, _ in TYPES}
    listed = load_rest_fixture(items) if isinstance(items, str) else items

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/items"):
            rest.requests.append(request)
            return httpx.Response(200, json=listed)
        if path.endswith("/schedules"):
            rest.requests.append(request)
            answer = (schedules or {}).get(path.split("/")[-4], "job_schedules")
            if isinstance(answer, int):
                return httpx.Response(answer, json={})
            body = load_rest_fixture(answer) if isinstance(answer, str) else answer
            return httpx.Response(200, json=body)
        if path.endswith("/jobs/instances"):
            rest.requests.append(request)
            item_id = path.split("/")[-3]
            fallback = by_id.get(item_id, "job_instances_notebook")
            answer = (answers or {}).get(item_id, fallback)
            if isinstance(answer, tuple):
                return httpx.Response(answer[0], headers=answer[1], json={})
            if isinstance(answer, int):
                return httpx.Response(answer, json={})
            body = load_rest_fixture(answer) if isinstance(answer, str) else answer
            return httpx.Response(200, json=body)
        return RecordedRest.handle(rest, request)

    monkeypatch.setattr(rest, "handle", handle)


def job_calls(rest) -> list[str]:
    return [r.url.path for r in rest.requests if "/jobs/" in r.url.path]


def calls(rest) -> list[str]:
    """The last word of each request path, in the order they were sent."""
    return [request.url.path.rsplit("/", 1)[-1] for request in rest.requests]


@pytest.fixture
def solo(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    """One client with one linked workspace that holds every run item type."""
    config_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(config_home)
    created = runner.invoke(
        app,
        ["clients", "add", "solo", "--tenant-id", TENANT,
         "--account", "operator@example.invalid", "--workspace", f"prod={WS}"],
    )  # fmt: skip
    assert created.exit_code == 0, created.output
    serve(estate_client, monkeypatch)
    return estate_client


def run(*args: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "200"})


def board_row(health: refresh.RefreshHealth | None) -> fleet.BoardRow:
    """A notebook row whose journal was read, so only its history is judged."""
    return fleet.BoardRow(
        profile="acme",
        workspace="prod",
        workspace_id=WS,
        model="Nightly Load",
        item_type="Notebook",
        refresh=health,
        refresh_status=fleet.SOURCE_READ if health else fleet.SOURCE_UNAVAILABLE,
        journal=fleet.JournalView(status=fleet.SOURCE_READ),
    )


# -- the parse ----------------------------------------------------------


def test_a_job_status_this_version_does_not_know_is_never_ok() -> None:
    rows = [
        ("Completed", "ok"),
        ("Failed", "failed"),
        ("Cancelled", "failed"),
        ("InProgress", "running"),
        ("NotStarted", "running"),
        ("Paused", "unknown"),
        ("Succeeded", "unknown"),
        ("Unknown", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
    ]
    for status, want in rows:
        assert runs.normalize_job_status(status) == want, status
        parsed = runs.parse_job_instances(
            [{"id": "a", "status": status, "startTimeUtc": "2026-08-28T06:00:00"}]
        )
        health = runs.summarize_runs(parsed)
        assert health.state == want, status
        healthy = board_row(health).health == fleet.HEALTH_OK
        assert healthy == (want == "ok"), status
    # A run item with no run that ended is never `ok`: nothing says yet how a
    # run of it ends. A run that ended, then a newer one, is judged as before.
    ended = {"id": "a", "status": "Completed", "startTimeUtc": "2026-08-27T06:00:00"}
    newer = {"id": "b", "startTimeUtc": "2026-08-28T06:00:00"}
    for jobs, want in [
        ([{"id": "b", "status": "NotStarted"}], fleet.HEALTH_UNKNOWN),
        ([{**newer, "status": "InProgress"}], fleet.HEALTH_UNKNOWN),
        ([{**newer, "status": "NotStarted"}, {"id": "c", "status": "NotStarted"}],
         fleet.HEALTH_UNKNOWN),
        ([{**newer, "status": "NotStarted"}, ended], fleet.HEALTH_OK),
        ([{**newer, "status": "InProgress"}, ended], fleet.HEALTH_OK),
    ]:  # fmt: skip
        row = board_row(runs.summarize_runs(runs.parse_job_instances(jobs)))
        assert (row.to_dict()["refresh"]["state"], row.health) == ("running", want)
        assert ("refresh" in row.unknowns) == (want == fleet.HEALTH_UNKNOWN), jobs
        assert row.findings == (), jobs
    # A success that cannot be placed in the history is not taken as one.
    start = {"startTimeUtc": "2026-08-28T06:00:00"}
    for row, want in [
        ({"id": "a", "status": "completed", **start}, "ok"),
        ({"id": "a", "status": "COMPLETED", **start}, "ok"),
        ({"id": "a", "status": "Completed"}, "unknown"),
        ({"id": "a", "status": "Completed", "startTimeUtc": "soon"}, "unknown"),
        ({"status": "Completed", **start}, "unknown"),
        ({"id": "", "status": "Completed", **start}, "unknown"),
        ({"status": "Failed", **start}, "failed"),
    ]:
        assert runs.summarize_runs(runs.parse_job_instances([row])).state == want, row


def test_each_type_reads_state_last_run_durations_and_failure() -> None:
    rows = [
        # (fixture, state, runs, durations oldest first, started by, failure)
        ("notebook", "ok", 4, (180.0, 120.0, 180.0, 240.0), "Scheduled", ""),
        ("pipeline", "failed", 2, (600.0,), "Scheduled",
         "The copy step could not reach its source table."),
        ("dataflow", "running", 2, (90.0,), "Manual", ""),
        ("spark_job", "failed", 2, (2700.0,), "Manual", ""),
        # The `Deduped` row is no run: the item did not start a second job.
        ("copy_job", "ok", 1, (720.0,), "Scheduled", ""),
    ]  # fmt: skip
    assert len(rows) == len(TYPES) == len(runs.JOB_TYPES)
    for (item_type, _, name, job), row in zip(TYPES, rows, strict=True):
        fixture, state, count, durations, started, failure = row
        assert fixture == name
        assert runs.is_run_item(item_type) and runs.job_type(item_type) == job
        # These numbers are the documented fixture's. A recorded one that
        # replaces it flips its entry in `sources.json` and brings its own.
        body = load_rest_fixture(f"job_instances_{name}")
        assert body["_source"] == "from the documented shape, not from a tenant"
        source = load_rest_fixture("sources")["fixtures"][f"job_instances_{name}.json"]
        assert source["source"] == "documented", name
        health = history(name)
        got = (health.state, health.runs, health.durations)
        assert got == (state, count, durations), name
        assert health.latest.refresh_type == started, name
        assert health.when is not None, name
        assert runs.describe_failure(health.latest.error) == failure, name
    assert not runs.is_run_item("SemanticModel") and not runs.is_run_item("Report")
    # The newest run is the latest, whatever order the tenant sent.
    turned = runs.parse_job_instances(list(reversed(instances("pipeline"))))
    assert turned[0].state == "failed"
    assert "UserError" in turned[0].error, "the failure text is kept whole"
    assert history("dataflow").duration_seconds is None, "a running job has no end"
    # A Dataflow Gen2 save is an `ApplyChanges` job. A good save after a
    # failed run is not a good run.
    done = instances("dataflow")[1]
    failed = {**done, "status": "Failed", "startTimeUtc": "2026-08-28T08:00:00"}
    for job, want in [("ApplyChanges", "failed"), ("applychanges", "failed"),
                      ("Execute", "ok")]:  # fmt: skip
        saved = {**done, "jobType": job, "startTimeUtc": "2026-08-29T00:00:00",
                 "endTimeUtc": "2026-08-29T00:00:20"}  # fmt: skip
        health = runs.summarize_runs(runs.parse_job_instances([saved, failed]))
        assert (health.state, health.runs) == (want, 1 if want == "failed" else 2), job


def test_an_item_that_never_ran_has_its_own_state_and_is_not_healthy() -> None:
    never = runs.summarize_runs(runs.parse_job_instances([]))
    assert never.state == refresh.STATE_NO_RUNS == "no_runs"
    assert (never.answered, never.runs, never.latest) == (False, 0, None)
    row = board_row(never)
    assert row.never_ran
    assert board_row(history("notebook")).health == fleet.HEALTH_OK, "the control"
    assert row.health == fleet.HEALTH_UNKNOWN
    assert row.findings == ()
    assert row.to_dict()["refresh"]["state"] == "no_runs"
    # A model with no refresh keeps the state it had.
    assert refresh.summarize(()).state == refresh.STATE_UNKNOWN
    # A history that could not be read is not "never ran".
    blind = board_row(None)
    assert not blind.never_ran
    assert blind.to_dict()["refresh"] == {"status": "unavailable"}


def test_the_next_run_is_the_soonest_slot_of_a_schedule_that_is_on() -> None:
    def one(kind: str, enabled: bool = True, **config) -> dict:
        base = {"type": kind, "localTimeZoneId": "UTC"}
        return {"enabled": enabled, "configuration": {**base, **config}}

    daily = one("Daily", times=["18:00"])
    cron = one("Cron", startDateTime="2026-08-28T00:05:00", interval=10)
    rows = [
        # (the schedules, the next run in UTC or None)
        (load_rest_fixture("job_schedules")["value"], datetime(2026, 8, 28, 22, 0)),
        ([cron], datetime(2026, 8, 28, 12, 5)),
        ([one("Cron", startDateTime="2026-09-01T00:00:00", interval=10)],
         datetime(2026, 9, 1, 0, 0)),
        ([one("Weekly", weekdays=["Monday"], times=["09:00"])],
         datetime(2026, 8, 31, 9, 0)),
        ([daily, cron], datetime(2026, 8, 28, 12, 5)),
        ([one("Daily", times=["18:00"], startDateTime="2026-08-30T00:00:00")],
         datetime(2026, 8, 30, 18, 0)),
        ([one("Daily", enabled=False, times=["18:00"])], None),
        ([one("Daily", times=["18:00"], endDateTime="2026-08-28T13:00:00")], None),
        ([one("Monthly", times=["18:00"])], None),
        # A start or an end with no offset is UTC, whatever the zone. The
        # clock times stay in the zone (here 5 hours behind UTC).
        ([one("Cron", startDateTime="2026-08-01T00:00:00", interval=1440,
              localTimeZoneId="Central Standard Time")],
         datetime(2026, 8, 29, 0, 0)),
        ([one("Daily", times=["12:00"], startDateTime="2026-08-28T16:00:00",
              localTimeZoneId="Central Standard Time")],
         datetime(2026, 8, 28, 17, 0)),
        ([one("Daily", times=["09:00"], endDateTime="2026-08-28T15:00:00",
              localTimeZoneId="Central Standard Time")],
         datetime(2026, 8, 28, 14, 0)),
        ([one("Daily", times=["09:00"], endDateTime="2026-08-28T13:00:00",
              localTimeZoneId="Central Standard Time")],
         None),
        # A zone with no mapping: unknown, never a time in UTC.
        ([one("Daily", times=["18:00"], localTimeZoneId="Nowhere Standard Time")],
         None),
        ([one("Daily", times=["18:00"], localTimeZoneId="")], None),
        ([one("Daily", times=["18:00"], localTimeZoneId="Europe/Berlin")],
         datetime(2026, 8, 28, 16, 0)),
        ([one("Cron", startDateTime="2026-08-28T00:05:00", interval=0)], None),
        ([one("Cron", interval=10)], None),
        ([{"enabled": True}], None),
        ([], None),
        # On is the boolean `true` only: any other value gives no time.
        ([daily], datetime(2026, 8, 28, 18, 0)),
        ([{**daily, "enabled": "false"}], None),
        ([{**daily, "enabled": "true"}], None),
        ([{**daily, "enabled": 1}], None),
        ([{**daily, "enabled": None}], None),
        ([{key: value for key, value in daily.items() if key != "enabled"}], None),
    ]  # fmt: skip
    for schedules, want in rows:
        got = runs.next_run(schedules, now=NOW)
        assert (got.astimezone(UTC) if got else None) == (
            want.replace(tzinfo=UTC) if want else None
        ), schedules
    assert runs.schedule_enabled(rows[0][0])
    assert not runs.schedule_enabled(rows[6][0]) and not runs.schedule_enabled([])
    assert not any(runs.schedule_enabled(schedules) for schedules, _ in rows[-5:])


# -- the client ---------------------------------------------------------


def test_the_two_job_reads_are_gets_on_the_fabric_api(rest_profile) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/denied/jobs/instances"):
            return httpx.Response(403, json={})
        name = "job_schedules" if "schedules" in request.url.path else (
            "job_instances_notebook"
        )
        body = dict(load_rest_fixture(name))
        for key in ("continuationToken", "continuationUri"):
            if request.url.path.endswith(f"/{key}/jobs/instances"):
                body[key] = "more"
        return httpx.Response(200, json=body)

    def opened() -> fc.FabricClient:
        return fc.FabricClient(
            rest_profile,
            token_provider=lambda: FIXTURE_TOKEN,
            transport=httpx.MockTransport(handle),
        )

    item = TYPES[0][1]
    with opened() as client:
        history_read = client.job_instances(WS, item)
        schedule_read = client.job_schedules(WS, item, "RunNotebook")
        client.job_instances(WS, "a/b?c")
        again = client.job_instances(WS, item)
        listing = estate_mod.list_runs(rest_profile, WS, item, client=client)
        denied = estate_mod.list_runs(rest_profile, WS, "denied", client=client)
        schedule = estate_mod.run_schedule(
            rest_profile, WS, item, "Notebook", client=client
        )
        no_job = estate_mod.run_schedule(
            rest_profile, WS, MODEL, "SemanticModel", client=client
        )
        # A body that names a next page: one page was read, and the read says so,
        # from the tenant and from the cache.
        for key in ("continuationToken", "continuationUri"):
            assert client.job_instances(WS, key).more, key
            paged = estate_mod.list_runs(rest_profile, WS, key, client=client)
            assert paged.provenance.from_cache and paged.one_page, key
        assert not history_read.more and not again.more and not listing.one_page
    assert {request.method for request in seen} == {"GET"} and len(seen) == 6
    del seen[4:]
    base = f"https://api.fabric.microsoft.com/v1/workspaces/{WS}/items"
    assert [request.method for request in seen] == ["GET"] * 4
    assert [str(request.url) for request in seen] == [
        f"{base}/{item}/jobs/instances",
        f"{base}/{item}/jobs/RunNotebook/schedules",
        f"{base}/a%2Fb%3Fc/jobs/instances",
        f"{base}/denied/jobs/instances",
    ]
    assert len(history_read.rows) == 4 and len(schedule_read.rows) == 2
    # The cache, the ledger and the error type of every other read.
    assert again.from_cache and listing.provenance.from_cache
    assert budget_ledger.spent_since(rest_profile.name, datetime(2000, 1, 1)) == 6
    for request, endpoint in zip(seen, (fc.ENDPOINT_JOB_INSTANCES,
                                        fc.ENDPOINT_JOB_SCHEDULES), strict=False):
        entry = snapshots.read(
            profile=rest_profile.name, tenant_id=rest_profile.tenant_id,
            account=rest_profile.microsoft_account,
            endpoint=endpoint, url=str(request.url),
        )  # fmt: skip
        assert entry.ttl_seconds == snapshots.TTL_SECONDS[endpoint], endpoint
    assert (listing.status, len(listing.runs)) == (estate_mod.REFRESH_READ, 4)
    assert (denied.status, denied.runs) == (estate_mod.REFRESH_UNAVAILABLE, ())
    assert fc.call_of(denied.detail) == "GET instances, status 403"
    assert (schedule.status, len(schedule.rows)) == (estate_mod.SCHEDULE_READ, 2)
    assert (no_job.status, no_job.rows) == (estate_mod.SCHEDULE_UNAVAILABLE, ())


#: Attribute names that send a request other than a plain GET, on an httpx
#: client or anything else.
WRITE_VERB_NAMES = frozenset(
    {"post", "put", "patch", "delete", "request", "stream", "send"}
)


#: HTTP libraries other than httpx. `src` imports none of them.
OTHER_HTTP_MODULES = frozenset(
    {"requests", "urllib.request", "http.client", "aiohttp", "urllib3"}
)


def _other_http_imports(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif isinstance(node, ast.ImportFrom) and node.module:
        names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
    else:
        return []
    return [
        f"import {name}"
        for name in names
        if any(name == m or name.startswith(f"{m}.") for m in OTHER_HTTP_MODULES)
    ][:1]


def write_verbs_in(text: str) -> list[str]:
    """Each way a source reaches a write verb, read from its syntax tree: an
    attribute with a verb name on any object, `getattr(x, "<verb>")`, a verb
    imported from httpx under any alias, and any import of another HTTP
    library."""
    found: list[str] = []
    tree = ast.parse(text)
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    # `answer.request.method` and `answer.request.url`, read and not called,
    # name the request of an answer: they send nothing. Nothing else is exempt.
    reads = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in {"method", "url"}
        and id(node) not in called
    }
    for node in ast.walk(tree):
        found += _other_http_imports(node)
        if id(node) in reads and getattr(node, "attr", "") == "request":
            continue
        if isinstance(node, ast.Attribute) and node.attr.lower() in WRITE_VERB_NAMES:
            found.append(f".{node.attr}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "hasattr"}
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and str(node.args[1].value).lower() in WRITE_VERB_NAMES
        ):
            found.append(f"getattr {node.args[1].value}")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "httpx"
        ):
            found += [
                f"import {alias.name}"
                for alias in node.names
                if alias.name.lower() in WRITE_VERB_NAMES
            ]
    return found


def test_no_call_in_src_can_write_to_a_tenant() -> None:
    """GET only, outside the send step of the write gate (#145). The read
    client has one HTTP verb, and no other file holds a write verb.
    `fabric/send.py` holds the one non-GET call, it sends only the verbs it
    lists, and only `cli/gate.py` reaches it, through `gate.execute`. A job
    path lives in the read client and in the write types (`core/writes/`)."""
    attacks = [
        ("client.post(url)", [".post"]),
        ("c.stream('POST', u)", [".stream"]),
        ("getattr(c, 'delete')(u)", ["getattr delete"]),
        ("from httpx import post as fetch", ["import post"]),
        ("from httpx import Client\nClient().send(r)", [".send"]),
        ("http.get(u)", []),
        ("answer.request.method", []),
        ("answer.request.url.path", []),
        ("client.request.method(u)", [".request"]),
        ("c.request('POST', u).url", [".request"]),
        ("import requests", ["import requests"]),
        ("import urllib.request as ur", ["import urllib.request"]),
        ("from urllib import request", ["import urllib.request"]),
        ("from http.client import HTTPSConnection", ["import http.client"]),
        ("from http import client", ["import http.client"]),
        ("import aiohttp", ["import aiohttp"]),
        ("import urllib3.poolmanager", ["import urllib3.poolmanager"]),
        ("from urllib.parse import urlsplit", []),
    ]
    for source, want in attacks:
        assert write_verbs_in(source) == want, source
    sources = {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in SRC.rglob("*.py")
    }
    send_step = "fabric/send.py"
    assert {"fabric/client.py", "fabric/estate.py", "core/runs.py", send_step} <= set(
        sources
    )
    # Each write type and its command are held too (#148).
    assert {"core/writes/sql_sync.py", "cli/sql_sync.py"} <= set(sources)
    assert {"core/writes/rebind.py", "cli/rebind.py"} <= set(sources)  # #151
    assert {"core/writes/git.py", "cli/git.py"} <= set(sources)  # #152
    assert {"core/writes/stage_deploy.py", "cli/pipeline.py"} <= set(sources)  # #153
    assert {"core/writes/params.py", "cli/params.py"} <= set(sources)  # #150
    # And the deploy plan (#79): its requests are POSTs it declares, sent
    # only by the gate; `core/deploy/` holds no verb at all.
    assert {"core/writes/deploy.py", "cli/deploy.py", "core/deploy/git.py"} <= set(
        sources
    )
    assert {"core/writes/takeover.py", "cli/takeover.py"} <= set(sources)  # #155
    assert {"core/writes/access.py", "cli/access.py"} <= set(sources)  # #156
    assert {"core/writes/schedule.py", "cli/schedule.py"} <= set(sources)  # #78
    assert {"core/show.py", "cli/show.py"} <= set(sources)  # #103, a read
    # A read imports no write path: not the gate, not a write type, not the
    # write commands. The lookup it shares with them lives apart (#103).
    for read in ("cli/show.py", "core/show.py", "cli/lookup.py", "cli/why.py"):
        imports = [
            line.strip()
            for line in sources[read].splitlines()
            if line.strip().startswith(("from ", "import "))
        ]
        for line in imports:
            assert not re.search(r"\bgate\b|\bwrites\b", line), (read, line)
    for name, text in sources.items():
        found = write_verbs_in(text)
        assert found == ([".send"] if name == send_step else []), name
        assert "urlopen" not in text, name
        if "/jobs/" in text:
            # The send step holds one job path: the PATCH fence of #78.
            assert name in {"fabric/client.py", send_step} or name.startswith(
                "core/writes/"
            ), name
        # The http client is reached by name only, never by a built name.
        assert re.findall(r"getattr\([^)\n]*_http", text) == [], name
        if name in {send_step, "core/gate.py", "cli/gate.py"}:
            assert "getattr(" not in text, name
        reaches_send = re.search(
            r"^\s*(?:from fabricsensei\.fabric import send\b"
            r"|from fabricsensei\.fabric\.send import"
            r"|import fabricsensei\.fabric\.send)",
            text,
            re.MULTILINE,
        )
        assert bool(reaches_send) == (name == "cli/gate.py"), name
    transport = sources["fabric/client.py"]
    assert set(re.findall(r"_http\.(\w+)", transport)) == {"get", "close"}
    assert "getattr(" not in transport
    # The send step: one call, behind the verb list, and that list holds no GET.
    # A DELETE is the cancel of one model refresh (#147), and only that path,
    # or the removal of the one bound role assignment (#156). A PATCH is the
    # role change of that one assignment, and nothing else (#156).
    sender = sources[send_step]
    assert "if request.method not in WRITE_VERBS:" in sender
    assert re.findall(r"WRITE_VERBS = frozenset\(\{(.*)\}\)", sender) == [
        '"POST", "DELETE", "PATCH"'
    ]
    # A role assignment path is the bound access change (#156). Any other
    # PATCH is the change of one schedule (#78): one of the two, never none.
    assert (
        "    if _touches_access(request.path):\n"
        "        if not _access_is_bound(request, workspace_id, access):\n"
        "            raise ValueError" in sender
    )
    assert (
        '    elif request.method == "PATCH":\n'
        "        if not _patch_is_a_schedule_change(request, workspace_id):\n"
        "            raise ValueError" in sender
    )
    assert (
        'elif request.method == "DELETE" and not _delete_is_a_refresh_cancel('
        in sender
    )
    # The access binding comes from the access write type only.
    assert "access=gate.access_of(write)," in sources["cli/gate.py"]
    assert "if type(write) is not access.AccessChange:" in sources["core/gate.py"]
    # The fence is called, not only named: a fence that always says yes fails.
    from fabricsensei.core.gate import WriteRequest
    from fabricsensei.fabric import send as fence

    ws = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    model = f"/v1.0/myorg/groups/{ws}/datasets/m/refreshSchedule"
    for body, allowed in [
        ({"value": {"enabled": False}}, True),
        ({"value": {"enabled": False, "owner": "x"}}, False),
        ({"value": {"notifyOption": "MailOnFailure"}}, False),
    ]:
        request = WriteRequest("PATCH", model, body)
        assert fence._patch_is_a_schedule_change(request, ws) is allowed, body
    assert "if not _path_is_bound(request.path, workspace_id):" in sender
    # The one path outside a workspace (#153): a pipeline path is the deploy
    # of the bound stage or nothing, and it never falls through to the
    # workspace check.
    assert (
        "    if request.path.startswith(PIPELINE_PREFIX):\n"
        "        if not _deploy_is_bound(request, workspace_id, pipeline):\n"
        "            raise ValueError" in sender
    )
    assert "    elif not _path_is_bound(request.path, workspace_id):\n" in sender
    assert "if pipeline is None or not workspace_id or request.method != \"POST\":" in (
        sender
    )
    assert "http.send(built, follow_redirects=False)" in sender
    assert "if _has_request_hooks(http):" in sender
    # `cli/gate.py` binds it in `connect`, which `gate.execute` calls. The
    # token check runs for each renewed token (`renewer`) and in `connect`.
    cli = sources["cli/gate.py"]
    # The token's user is checked beside its tenant, in both places (#155).
    assert re.findall(r"send_step\.\w+", cli) == [
        "send_step.tenant_matches", "send_step.account_matches",
        "send_step.tenant_matches", "send_step.account_matches",
        # The definition read (#80) checks the token's tenant and user too.
        "send_step.definition_read_is_bound",
        "send_step.tenant_matches", "send_step.account_matches",
        "send_step.read_definition",
        "send_step.send_write",
    ]  # fmt: skip
    # The one read that is a POST (#80): the definition of one item of the
    # target workspace, one path shape, after a send of the run landed, and
    # through the checks of the send step. No other read reaches a POST.
    shape = r"_GET_DEFINITION = re\.compile\(\n((?:    r\".*\"\n)+)\)"
    assert re.findall(shape, sender) == [
        '    r"/workspaces/(?P<workspace>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-'
        '[0-9a-fA-F]{4}-"\n'
        '    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/items/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"\n'
        '    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/getDefinition"\n'
    ]  # fmt: skip
    assert "if parts.scheme or parts.netloc or parts.query or parts.fragment:" in (
        sender
    )
    assert "    if not definition_read_is_bound(path, workspace_id):\n" in sender
    assert '        WriteRequest("POST", path),\n' in sender
    assert sender.count("pipeline=None,") == 1
    assert "        if not landed or not send_step.definition_read_is_bound(\n" in cli
    assert "        if names_definition(path):\n" in cli
    assert (
        "gate.execute(\n"
        "            plan, confirmation, write=write, connect=connect, "
        "journal=journal\n"
    ) in cli
    assert "/jobs/" in sources["fabric/client.py"]
    # The Radar pane (#146) reaches a write through `run_write` only: no
    # `connect`, no session, no `execute` of its own.
    # The v0.6 screen (#149) adds the workspace card: a deploy goes through
    # `cli/deploy.confirm_deploy`, the path of `fs deploy --confirm`, which
    # calls `run_write`; nothing else of `cli/deploy.py` is reached. The v0.7
    # forms (#154) too.
    screens = (
        "cli/screens/radar.py",
        "cli/screens/radar_writes.py",
        "cli/screens/radar_space.py",
        "cli/screens/radar_forms.py",
    )
    for screen in screens:
        reached = set(re.findall(r"cli_gate\.\w+", sources[screen]))
        assert reached <= {"cli_gate.run_write"}, screen
        deploys = set(re.findall(r"cli_deploy\.\w+", sources[screen]))
        assert deploys <= {"cli_deploy.confirm_deploy"}, screen
        assert "gate.execute(" not in sources[screen], screen
        assert "connect(" not in sources[screen], screen
        # No built import, and no name of the send step in any form: a
        # screen reaches it only through `run_write`.
        for word in ("importlib", "__import__", "fabric.send", "fabric import send",
                     "send_write", "send_step"):  # fmt: skip
            assert word not in sources[screen], (screen, word)
    # Every screen module, the ones of later versions too.
    for name, text in sources.items():
        if name.startswith("cli/screens/"):
            assert "importlib" not in text and "__import__" not in text, name
            assert "fabric.send" not in text and "send_write" not in text, name
            assert "fabric import send" not in text, name
    assert "cli_gate.run_write(" in sources["cli/screens/radar.py"]
    # Only the Radar pane passes a screen confirm, and only it builds one: no
    # other caller can hand `run_write` words it made up itself.
    for name, text in sources.items():
        calls = [n for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Call)]
        passes = [c for c in calls if any(k.arg == "screen" for k in c.keywords)]
        builds = [
            c
            for c in calls
            if getattr(c.func, "attr", getattr(c.func, "id", "")) == "PaneConfirm"
        ]
        # `cli/gate.py` hands it on once, from `run_write` to `_run_write`.
        # `cli/deploy.py` hands it on once, from `confirm_deploy` to
        # `run_write`. Radar builds two (an item's write, a workspace's) and
        # passes them three times (#149): `run_write` twice, `confirm_deploy`.
        want = {
            "cli/screens/radar.py": (3, 2),
            "cli/gate.py": (1, 0),
            "cli/deploy.py": (1, 0),
        }
        assert (len(passes), len(builds)) == want.get(name, (0, 0)), name


def test_a_job_history_is_read_in_one_place_with_one_budget_rule() -> None:
    """`cli/status.py` is the one caller of `list_runs`: `fs blip` and Radar
    (#142) both read a job history through `_collect_run_items`, so one rule
    stops them. Blip reads a schedule under `--json`, and Radar for its pane.
    The sweep reads a job history in the read layer (`fabric/estate.py`).
    `fs why` (#77) reads the history of one named item, as `fs refresh
    history` reads one model: no estate walk, so no keep rule."""
    callers = {
        "job_instances(": {"fabric/client.py", "fabric/estate.py"},
        # `fs schedule` (#78) reads the schedules of one named item.
        "job_schedules(": {
            "fabric/client.py", "fabric/estate.py", "cli/screens/radar.py",
            "cli/schedule.py",
        },
        "list_runs(": {"fabric/estate.py", "cli/status.py", "cli/why.py"},
        "_collect_run_items(": {"cli/status.py", "cli/watch.py"},
        "run_items_held(": {
            "cli/status.py", "cli/watch.py", "cli/screens/radar.py",
        },
        "run_schedule(": {"fabric/estate.py", "cli/watch.py", "cli/status.py"},
        # One caller: `radar.item_detail`, the pane's and `fs show`'s (#103).
        "build_run_detail(": {"core/board.py", "core/radar.py"},
        "summarize_runs(": {
            "core/runs.py", "cli/status.py", "cli/screens/fictional.py",
        },
    }  # fmt: skip
    for call, allowed in callers.items():
        found = {
            path.relative_to(SRC).as_posix()
            for path in SRC.rglob("*.py")
            if re.search(rf"(?<!\w){re.escape(call)}", path.read_text(encoding="utf-8"))
        }
        assert found == allowed, call
    assert checks.cost(1, 2) == 5, "items, owners, reports, and one per history"
    # One keep rule for Blip, the sweep and Radar: one function, two names.
    assert status_cmd.run_item_keep is checks.keep
    assert (checks.keep(2, 3), checks.keep(2, 3, lists=3)) == (17, 19)


# -- the pane value -----------------------------------------------------


def test_a_run_item_detail_has_the_six_rows_of_the_lock() -> None:
    """`state`, `last run`, `took`, `next run`, `failure`, `owner` (#140)."""

    def item(**fields) -> board.ItemRow:
        base = {
            "name": "Nightly Load", "type": "Notebook", "item_id": TYPES[0][1],
            "workspace": "prod", "workspace_id": WS, "state": "ok", "ago": "2h ago",
        }  # fmt: skip
        return board.ItemRow(**{**base, **fields})

    schedules = load_rest_fixture("job_schedules")["value"]
    model = board.build_model_detail(
        item(type="SemanticModel"), refresh.summarize(()), None, None, NOW
    )
    rows = [
        # (history, schedules, state read, state, {label: the start of its value})
        ("notebook", schedules, True, "ok",
         {"state": "✓ ok", "took": "4m00s", "next run": "2026-08-28 18:00 EDT",
          "owner": "—", "failure": "—"}),
        ("pipeline", [], True, "failed",
         {"state": "✗ failed", "next run": "○ schedule off",
          "failure": "The copy step could not reach its source table."}),
        ("dataflow", None, True, "running",
         {"state": "… running", "took": "running", "next run": "⚠ unknown"}),
        (None, schedules, True, "no_runs",
         {"state": "○ never run", "last run": "—", "took": "—", "failure": "—"}),
        ("notebook", schedules, False, "ok",
         {"state": "⚠ unknown", "last run": "⚠ unknown", "took": "⚠ unknown",
          "failure": "⚠ unknown"}),
    ]  # fmt: skip
    assert board.RUN_LABELS == (
        "state", "last run", "took", "next run", "failure", "owner",
    )  # fmt: skip
    for name, plan, read, state, want in rows:
        health = history(name) if name else runs.summarize_runs(())
        detail = board.build_run_detail(item(state_read=read), health, plan, NOW)
        assert detail.labels == board.RUN_LABELS, name
        assert model.labels == board.MODEL_LABELS, "the model pane did not change"
        assert sorted(detail.to_dict()) == sorted(model.to_dict()), name
        assert (detail.state, detail.state_read) == (state, read), name
        lines = {line["label"]: line["value"] for line in detail.to_dict()["lines"]}
        for label, start in want.items():
            assert lines[label].startswith(start), (name, label, lines[label])
        if name and read:
            # A local clock time, and the age the row was given.
            stamp = r"(\d\d-\d\d )?\d\d:\d\d \(2h ago\)"
            assert re.fullmatch(stamp, lines["last run"]), (name, lines["last run"])
        if state == "no_runs":
            assert "✓" not in "".join(lines.values()), "no false healthy mark"


# -- `--json` -----------------------------------------------------------


def test_json_blip_rows_hold_each_run_item_with_the_keys_of_a_model(solo) -> None:
    result = run("--json", "blip", "solo")
    body = json.loads(result.stdout)
    rows = {row["type"]: row for row in body["rows"]}
    assert sorted(rows) == sorted(["SemanticModel", *(kind for kind, *_ in TYPES)])
    model = rows["SemanticModel"]
    states = {kind: row["refresh"]["state"] for kind, row in rows.items()}
    assert states == {
        "SemanticModel": "ok", "Notebook": "ok", "DataPipeline": "failed",
        "Dataflow": "running", "SparkJobDefinition": "failed", "CopyJob": "ok",
    }  # fmt: skip
    for (kind, item_id, _, _), name in zip(TYPES, RUN_NAMES, strict=True):
        row = rows[kind]
        assert sorted(row) == sorted(model), kind
        assert sorted(row["refresh"]) == sorted(model["refresh"]), kind
        assert sorted(row["refresh"]["latest"]) == sorted(model["refresh"]["latest"])
        assert (row["model"], row["item_id"], row["workspace"]) == (
            name, item_id, "prod",
        )  # fmt: skip
        # No meaning for a run item: null, and never a reason for `unknown`.
        for key in ("owner", "expected_owner", "owner_drift", "drift"):
            assert row[key] is None, (kind, key)
        assert row["unknown"] == ["drift"], kind
    failed = rows["DataPipeline"]
    assert (failed["health"], failed["findings"]) == ("fail", ["refresh_failed"])
    assert "could not reach its source table" in failed["refresh"]["latest"]["error"]
    assert rows["Notebook"]["refresh"]["durations"] == [180.0, 120.0, 180.0, 240.0]
    assert rows["Notebook"]["health"] == "ok"
    assert body["counts"] == {"ok": 4, "warn": 0, "fail": 2, "unknown": 0}
    assert result.exit_code == 1, "a failed run is a finding"
    assert body["next_command"] == "fs --json blip solo"
    assert body["next_reason"].startswith("a run item has a finding")
    # The call cost of one workspace under `--json`: 2 + models + 2 for each
    # run item. Models first, then every job history, then every schedule.
    assert {request.method for request in solo.requests} == {"GET"}
    assert calls(solo) == [
        "items", "datasets", "refreshes",
        *["instances"] * len(TYPES), *["schedules"] * len(TYPES),
    ]  # fmt: skip
    # Blip writes no run of a run item to the journal: the sweep does that.
    events = json.loads(run("--json", "logs", "solo").stdout)["events"]
    assert events and {event["item_id"] for event in events} == {MODEL}


def test_json_blip_rows_hold_the_next_run_or_null_with_a_note(
    solo, monkeypatch
) -> None:
    """`next_run_utc`: one key for a model and a run item. Never a wrong time:
    a schedule that was not read is null, and the row says so."""
    notebook, pipeline, dataflow, spark, copy = (kind[1] for kind in TYPES)
    # A schedule with no end date, so the test does not depend on the day.
    plan = {"type": "Daily", "localTimeZoneId": "UTC", "times": ["06:00", "18:00"]}
    daily = {"value": [{"enabled": True, "configuration": plan}]}
    off = {"value": [{"enabled": False, "configuration": plan}]}
    serve(
        solo,
        monkeypatch,
        schedules={notebook: daily, copy: daily, pipeline: 403, dataflow: off,
                   spark: {"value": []}},
    )  # fmt: skip
    started = datetime.now(UTC)
    body = json.loads(run("--json", "blip", "solo").stdout)
    rows = {row["item_id"]: row for row in body["rows"]}
    not_read = status_cmd.NEXT_NOT_READ
    table = [
        # (item, a time is stated, the row says the schedule was not read)
        (notebook, True, False),
        (copy, True, False),
        (pipeline, False, True),
        # A schedule that is off, and no schedule: read, and nothing is due.
        (dataflow, False, False),
        (spark, False, False),
        # A model: `fs blip` reads no refresh schedule. Null, and no note.
        (MODEL, False, False),
    ]
    for item_id, stated, noted in table:
        row = rows[item_id]
        assert (row["next_run_utc"] is not None) == stated, item_id
        assert (not_read in row["notes"]) == noted, item_id
    for item_id in (notebook, copy):
        due = datetime.fromisoformat(rows[item_id]["next_run_utc"])
        assert due.utcoffset().total_seconds() == 0, "the key is in UTC"
        # It runs at 06:00 and 18:00: the next slot is at most 12 hours away.
        assert 0 < (due - started).total_seconds() <= 12 * 3600 + 60, item_id
        assert (due.hour, due.minute) in {(6, 0), (18, 0)}, item_id
    (note,) = [text for text in body["notes"] if "next run" in text]
    assert note == (
        "solo: next run unavailable for 1 of 5 run item(s) — "
        "GET schedules, status 403"
    )
    assert not_read == "the next run was not read."
    # The print has no place for the next run, so it reads no schedule.
    solo.requests.clear()
    assert run("blip", "solo").exit_code == 1
    assert calls(solo) == ["items", "datasets", "refreshes", *["instances"] * 5]


def test_a_run_item_that_never_ran_or_was_not_read_is_never_ok(
    solo, monkeypatch
) -> None:
    notebook, pipeline, dataflow, spark = (kind[1] for kind in TYPES[:4])
    paged = {**load_rest_fixture("job_instances_dataflow"), "continuationToken": "x"}
    answers = {
        notebook: {"value": []},
        pipeline: 403,
        dataflow: paged,
        spark: "job_instances_notebook",
    }
    serve(solo, monkeypatch, answers=answers)
    # No failed run is left. An unknown is no finding, for a run item as for a
    # model: exit 0, with and without a filter.
    assert run("--json", "blip", "solo", "--failed").exit_code == 0
    result = run("--json", "blip", "solo")
    assert result.exit_code == 0
    body = json.loads(result.stdout)
    rows = {row["type"]: row for row in body["rows"]}
    never, blind = rows["Notebook"], rows["DataPipeline"]
    assert never["unknown"] == ["refresh", "drift"]
    # One page of more: the row says that its latest run is not certain.
    notes = {kind: row["notes"] for kind, row in rows.items() if row["notes"]}
    assert notes == {
        "Dataflow": [status_cmd.ONE_PAGE],
        "DataPipeline": [status_cmd.NEXT_NOT_READ],
    }
    # A job history that did not read: no schedule call for that item.
    asked = [path.split("/")[-4] for path in job_calls(solo) if "schedules" in path]
    assert pipeline not in asked and len(asked) == 2 * 4, "2 Blips, 4 items each"
    assert not [text for text in body["notes"] if "next run" in text]
    assert "latest run is not certain" in status_cmd.ONE_PAGE
    assert never["refresh"]["status"] == "read"
    assert (never["refresh"]["state"], never["refresh"]["runs"]) == ("no_runs", 0)
    assert (never["health"], never["findings"]) == ("unknown", [])
    assert blind["refresh"] == {"status": "unavailable"}
    assert blind["health"] == "unknown" and "refresh" in blind["unknown"]
    (note,) = [text for text in body["notes"] if "run history" in text]
    assert note == (
        "solo/prod: run history unavailable for 1 of 5 run item(s) — "
        "GET instances, status 403"
    )
    # The print: the item that never ran is `○ never run`, in no table and
    # never `✓`. It counts as unknown, as `health` says, and it is no failure.
    printed = run("blip", "solo")
    out = printed.output
    assert printed.exit_code == 0
    assert "○ never run · 1 item › fs --json blip solo" in out
    assert "Nightly Load" not in out, "in neither table"
    assert "✗ 0 failed · ⚠ 2 unknown · ○ 0 off · ✓ 3 ok" in out, "counted once"
    assert "100% healthy" in out, "only a failed item is not healthy"
    assert note in out, "the same note as `--json`, on stderr"
    assert status_cmd.refresh_cell(board_row(runs.summarize_runs(()))) == (
        "○ never run"
    )


def test_the_print_and_json_give_the_same_rows_and_the_same_exit_code(
    solo, monkeypatch
) -> None:
    """A print reads the run items that `--json` reads. So each line has one
    exit code, and every row of `--json` is a row the board prints."""
    twin = {"id": "aaaaaaaa-aaaa-aaaa-aaaa-000000000009", "displayName": "Sales",
            "type": "Notebook"}  # fmt: skip
    listed = load_rest_fixture("items_run_items")["value"]
    table = [
        # (the line, exit code, the type words of its rows)
        (("solo",), 1, ["copy job", "dataflow", "model", "notebook", "notebook",
                        "pipeline", "spark job"]),
        (("solo", "--failed"), 1, ["pipeline", "spark job"]),
        (("solo", "--stale", "1"), 1, ["copy job", "dataflow", "model", "notebook",
                                       "notebook", "pipeline", "spark job"]),
        (("solo", "--anomaly"), 0, []),
        # A scope with a name: a model, a run item, or both with one name.
        (("solo/Nightly Load",), 0, ["notebook"]),
        (("solo/nightly load",), 0, ["notebook"]),
        (("solo/Orders Ingest",), 1, ["pipeline"]),
        (("solo/Orders Ingest", "--failed"), 1, ["pipeline"]),
        (("solo/Sales",), 0, ["model", "notebook"]),
        (("solo/Nope",), 2, []),
    ]  # fmt: skip
    serve(solo, monkeypatch, items={"value": [*listed, twin]})
    for line, code, words in table:
        solo.requests.clear()
        printed = run("blip", *line)
        sent = calls(solo)
        machine = run("--json", "blip", *line)
        body = json.loads(machine.stdout)
        assert (printed.exit_code, machine.exit_code) == (code, code), line
        got = sorted(runs.type_word(row["type"]) for row in body["rows"])
        assert got == words, line
        # A filter prints the board: every row of `--json` is a row of it.
        for row in body["rows"] if len(line) > 1 else ():
            assert row["model"] in printed.output, (line, row["model"])
        # A named scope reads the job history of that name only.
        named = "/" in line[0]
        want = len(words) - words.count("model") if named else len(TYPES) + 1
        assert sent.count("instances") == want, line
        assert "schedules" not in sent, "a print reads no schedule"
        if code == 2:
            assert body["unanswered"] == ["model"], line
            assert "no model and no run item named Nope in scope." in printed.output
    # The board says the type in one plain word, in its own column.
    board = run("blip", "solo/Sales", "--stale", "0")
    assert board.exit_code == 1 and "TYPE" in board.output
    drawn = [line.split() for line in board.output.splitlines() if "prod" in line]
    assert sorted(cells[4] for cells in drawn) == ["model", "notebook"], board.output
    assert "2 item(s) — " in board.output
    # Drift and owner have no meaning for a run item: empty, never `⚠ unknown`.
    (notebook,) = [" ".join(cells) for cells in drawn if cells[4] == "notebook"]
    assert "unknown" not in notebook and notebook.count("—") == 4, notebook


def test_radar_and_the_blip_print_say_the_same_about_the_same_fleet() -> None:
    """One fleet, two views: the same type word, the same state, the same
    healthy percent, and the same words for an item that never ran."""
    queued = runs.parse_job_instances([{"id": "b", "status": "NotStarted"}])
    fleet_of = [
        # (item type, job history or None for unread, Radar state, Blip bucket)
        ("Notebook", history("notebook"), radar.OK, blip.OK),
        ("DataPipeline", history("pipeline"), radar.FAIL, blip.FAILED),
        ("CopyJob", runs.summarize_runs(()), radar.NEVER, blip.NEVER),
        # The receipt has no running slot: no outcome yet is unknown there.
        ("Dataflow", runs.summarize_runs(queued), radar.RUNNING, blip.UNKNOWN),
        ("SparkJobDefinition", None, radar.WARN, blip.UNKNOWN),
    ]
    shown, printed = [], []
    for kind, health, state, bucket in fleet_of:
        row = board.ItemRow(
            name=kind, type=kind, item_id=kind, workspace="prod", workspace_id=WS,
            state=health.state if health else None, ago="",
            state_read=health is not None,
        )  # fmt: skip
        on_radar = radar.Model("acme", row, health)
        on_blip = replace(board_row(health), model=kind, item_type=kind)
        assert on_radar.type_word == runs.type_word(kind) == runs.TYPE_WORDS[kind]
        assert (on_radar.state, blip.bucket(on_blip)) == (state, bucket), kind
        assert on_radar.failed == on_blip.refresh_failed, kind
        shown.append(on_radar)
        printed.append(on_blip)
    # Over the 2 with an outcome: not the one that never ran, not the running
    # one, not the unread one.
    assert radar.healthy(shown) == blip.healthy(printed) == "50%"
    assert radar.unknown(shown) == len(printed) - blip.known_count(printed) == 3
    # No outcome known at all: the dash, never `100%` (dogfood gap 4).
    assert radar.healthy(shown[3:]) == blip.healthy(printed[3:]) == "—"
    assert radar.TYPE_WORD["semanticmodel"] == runs.type_word("SemanticModel")
    assert set(radar.TYPE_WORD.values()) == {"model", *runs.TYPE_WORDS.values()}
    never = status_cmd.refresh_cell(printed[2])
    assert never == board.NEVER_RUN == "○ never run"
    assert radar.GLYPH[radar.NEVER] in blip.never_run_line(printed)[0].plain


def test_the_receipt_lists_the_run_items_and_counts_them_in_healthy(solo) -> None:
    """The lock of #140 on the Blip print: one flat list, the type as a word,
    the glyphs of a model, one healthy number over models and run items."""
    out = run("blip", "solo").output
    assert "6 items" in out and "models" not in out
    assert "60% healthy" in out, "2 of the 5 known failed, 1 unknown"
    failed, good = out.split("✓ ok ")
    failed = failed.split("✗ failed")[1]
    shown = {
        # name → (the table it is in, its type word)
        "Orders Ingest": (failed, "pipeline"),
        "Forecast Train": (failed, "spark job"),
        "Sales": (good, "model"),
        "Nightly Load": (good, "notebook"),
        "Returns Copy": (good, "copy job"),
    }
    for name, (part, word) in shown.items():
        (line,) = [text for text in part.splitlines() if name in text]
        assert line.split(name)[1].split("solo")[0].strip() == word, line
        assert line.startswith("✗" if part is failed else "✓"), line
    assert "The copy step could not reach its source table." in failed
    # A running dataflow has no outcome yet: in no table, and never `✓`.
    assert "Vendors Clean" not in out
    assert "✗ 2 failed · ⚠ 1 unknown · ○ 0 off · ✓ 3 ok" in out
    assert "refreshed" not in out and "last run" not in out


def test_json_ws_items_lists_each_run_item_with_the_keys_of_a_model(solo) -> None:
    result = run("--json", "--profile", "solo", "--fresh", "ws", "items", "prod")
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    items = {item["type"]: item for item in body["items"]}
    for (kind, item_id, _, _), name in zip(TYPES, RUN_NAMES, strict=True):
        assert sorted(items[kind]) == sorted(items["SemanticModel"]), kind
        assert (items[kind]["id"], items[kind]["name"]) == (item_id, name)
        assert body["type_counts"][kind] == 1
    assert job_calls(solo) == [], "the inventory reads no job history"
    printed = run("--profile", "solo", "ws", "items", "prod")
    assert all(name in printed.output for name in RUN_NAMES), "as before #141"


def test_run_item_reads_stop_while_one_more_read_of_the_models_fits(
    solo, monkeypatch
) -> None:
    """One workspace with one model: a read of the models is 3 calls. Run item
    reads stop with the reserve and those 3 calls left, so the next Blip still
    reads its model, on a workspace of any size."""
    limit, since = fc.DEFAULT_CALL_LIMIT, datetime(2000, 1, 1, tzinfo=UTC)
    keep = checks.FLOOR + 2 * 1 + 1
    model = load_rest_fixture("items")["value"][0]

    def workspace(count: int) -> dict:
        notebooks = [
            {
                "id": f"aaaaaaaa-aaaa-aaaa-aaaa-{number:012d}",
                "displayName": f"Load {number}",
                "type": "Notebook",
            }
            for number in range(1, count + 1)
        ]
        return {"value": [model, *notebooks]}

    def left() -> int:
        return limit - budget_ledger.spent_since("solo", since)

    rows = [
        # (run items, calls spent before, job histories read, schedules read)
        (5, 0, 5, 5),
        # Every history fits and 2 schedules do: the schedules come last.
        (5, limit - keep - 3 - 5 - 2, 5, 2),
        (5, limit - keep - 3 - 5, 5, 0),
        (5, limit - keep - 3 - 2, 2, 0),
        (5, limit - keep - 3, 0, 0),
        (200, 0, limit - 3 - keep, 0),
    ]
    for count, spent, want, planned in rows:
        case = (count, spent)
        budget_ledger.clear("solo")
        solo.requests.clear()
        serve(solo, monkeypatch, items=workspace(count))
        now = datetime.now(UTC)
        for _ in range(spent):
            budget_ledger.record("solo", now)
        body = json.loads(run("--json", "blip", "solo").stdout)
        got = [row for row in body["rows"] if row["type"] == "Notebook"]
        read = [row for row in got if row["refresh"]["status"] == "read"]
        held = [row for row in got if row["refresh"]["status"] == "unavailable"]
        assert (len(got), len(read), len(held)) == (count, want, count - want), case
        assert all(row["health"] == "unknown" for row in held), case
        assert all("refresh" in row["unknown"] for row in held), case
        # The model is read first, then the job histories, then the schedules.
        assert calls(solo) == [
            "items", "datasets", "refreshes",
            *["instances"] * want, *["schedules"] * planned,
        ], case  # fmt: skip
        note = (
            f"solo/prod: run history not read for {count - want} of {count} run "
            f"item(s) — the budget keeps {keep} calls: the reserve of 10, and "
            "one more read of the models."
        )
        assert (note in body["notes"]) == (want < count), case
        # A schedule that was not read: null, the row says so, one note.
        blank = [row for row in got if row["next_run_utc"] is None]
        said = [row for row in got if status_cmd.NEXT_NOT_READ in row["notes"]]
        assert len(blank) == len(said) == count - planned, case
        # The note counts the items whose job history read. An item with no
        # history read has the note of that read, and gets no schedule call.
        later = (
            f"solo: next run not read for {want - planned} of {count} run "
            f"item(s) — the budget keeps {keep} calls: the reserve of 10, and "
            "one more read of the models."
        )
        assert (later in body["notes"]) == (planned < want), case
        if planned == count:
            continue
        assert left() == keep, case
        if want == count:
            continue
        # The print holds to the same rule, and says so in one plain line.
        budget_ledger.clear("solo")
        for _ in range(spent):
            budget_ledger.record("solo", now)
        printed = run("blip", "solo")
        assert " ".join(printed.output.split()).count(note) == 1, case
        assert left() == keep, case
        solo.requests.clear()
        # The next Blip reads its model, and ends at the reserve Radar keeps.
        again = json.loads(run("--json", "blip", "solo").stdout)
        (kept,) = [row for row in again["rows"] if row["type"] == "SemanticModel"]
        assert kept["refresh"]["state"] == "ok", case
        assert left() == checks.FLOOR, case
        assert job_calls(solo) == [], case


def test_a_throttle_on_a_run_item_stops_the_run_item_reads_left(
    solo, monkeypatch
) -> None:
    """A 429 on one job history ends the run item reads of the client. The
    items left are not asked one by one, each with its retries: they are not
    read, and no schedule is asked for."""
    throttled = (429, {"Retry-After": "86400"})
    # The run items are read by type: the copy job, then the pipeline.
    serve(solo, monkeypatch, answers={TYPES[1][1]: throttled})
    solo.requests.clear()
    body = json.loads(run("--json", "blip", "solo").stdout)
    assert calls(solo) == ["items", "datasets", "refreshes", "instances", "instances"]
    got = {row["type"]: row["refresh"]["status"] for row in body["rows"]}
    assert got == {
        **{kind: "unavailable" for kind, *_ in TYPES},
        "SemanticModel": "read",
        "CopyJob": "read",
    }
    for note in (
        "solo/prod: run history unavailable for 4 of 5 run item(s) — "
        "GET instances, status 429, wait 86400s",
        "solo: next run unavailable for 1 of 5 run item(s) — GET schedules, throttled",
    ):
        assert note in body["notes"], note


def test_a_retry_of_a_run_item_read_stops_at_what_fs_keeps(solo, monkeypatch) -> None:
    """A job history read that starts one call above what `fs` keeps is one
    call. The retry of a `503` would end under that number, so it does not
    start: the next Blip still reads its model."""
    limit, since = fc.DEFAULT_CALL_LIMIT, datetime(2000, 1, 1, tzinfo=UTC)
    keep = checks.keep(1, 1)
    # The run item that is read first, by type: the copy job.
    serve(solo, monkeypatch, answers={TYPES[4][1]: 503})
    now = datetime.now(UTC)
    for _ in range(limit - keep - 3 - 1):
        budget_ledger.record("solo", now)
    solo.requests.clear()
    body = json.loads(run("--json", "blip", "solo").stdout)
    assert calls(solo) == ["items", "datasets", "refreshes", "instances"]
    assert limit - budget_ledger.spent_since("solo", since) == keep
    for note in (
        "solo/prod: run history unavailable for 1 of 5 run item(s) — solo: rate "
        f"budget spent — the budget keeps {keep} calls, after GET instances, "
        "status 503",
        "solo/prod: run history not read for 4 of 5 run item(s) — the budget "
        f"keeps {keep} calls: the reserve of 10, and one more read of the models.",
    ):
        assert note in body["notes"], note


def test_an_item_list_of_two_pages_reaches_blip_whole_or_not_at_all(
    solo, monkeypatch
) -> None:
    """The second page of the item list holds every run item. Blip reads them.
    When the budget ends between the two pages the workspace is not read: the
    first page is never shown as the whole list."""
    limit, since = fc.DEFAULT_CALL_LIMIT, datetime(2000, 1, 1, tzinfo=UTC)
    listed = load_rest_fixture("items_run_items")["value"]
    serve(solo, monkeypatch)
    inner = solo.handle

    def handle(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/items"):
            return inner(request)
        solo.requests.append(request)
        if request.url.params.get("continuationToken") == "two":
            return httpx.Response(200, json={"value": listed[2:]})
        first = {"value": listed[:2], "continuationToken": "two"}
        return httpx.Response(200, json=first)

    monkeypatch.setattr(solo, "handle", handle)
    rows = [
        # (calls spent before, rows of the board, calls sent)
        (0, 6, ["items", "items", "datasets", "refreshes", *["instances"] * 5]),
        (limit - checks.FLOOR - 1, 0, ["items"]),
    ]
    for spent, want, sent in rows:
        budget_ledger.clear("solo")
        solo.requests.clear()
        now = datetime.now(UTC)
        for _ in range(spent):
            budget_ledger.record("solo", now)
        body = json.loads(run("--json", "blip", "solo").stdout)
        assert len(body["rows"]) == want, spent
        assert calls(solo)[: len(sent)] == sent, spent
        if want:
            continue
        assert calls(solo) == sent, spent
        (unread,) = body["unreadable"]
        assert unread["scope"] == "solo/prod", spent
        assert "rate budget spent" in unread["detail"], spent
        assert limit - budget_ledger.spent_since("solo", since) == checks.FLOOR, spent


def test_a_run_item_takes_nothing_from_the_journal(solo) -> None:
    """A journal row belongs to a model. A row with the id of a run item, or
    with its name, gives that run item no publish, no activity and no drift."""
    notebook, pipeline = TYPES[0][1], TYPES[1][1]
    recent = datetime.now(UTC).replace(microsecond=0)

    def event(**fields) -> activity.Event:
        base = {
            "profile": "solo", "tenant_id": TENANT, "workspace_id": WS,
            "action": activity.ACTION_PUBLISH, "when": recent,
        }  # fmt: skip
        return activity.Event(**{**base, **fields})

    activity.record(event(item_id=MODEL, model="Sales"))
    activity.record(event(item_id=notebook, model="Nightly Load"))
    activity.record(event(model="Orders Ingest"))
    outside = event(item_id=pipeline, source=activity.SOURCE_EXTERNAL)
    assert activity.ingest_external([outside])
    # A row a sweep made from a history is not loaded for the board at all.
    swept = [
        event(item_id=item, source=activity.SOURCE_EXTERNAL, detail={"basis": basis},
              action=activity.ACTION_REFRESH)
        for item, basis in ((notebook, activity.BASIS_JOB_HISTORY),
                            (MODEL, activity.BASIS_REFRESH_HISTORY))
    ]  # fmt: skip
    assert len(activity.ingest_external(swept)) == 2
    index, _ = status_cmd._journal_index()
    loaded = [found for events in index.values() for found in events]
    assert len(loaded) == 4 and not [e for e in loaded if e.detail.get("basis")]
    body = json.loads(run("--json", "blip", "solo").stdout)
    rows = {row["type"]: row for row in body["rows"]}
    assert rows["SemanticModel"]["last_publish"]["item_id"] == MODEL, "the control"
    for kind, *_ in TYPES:
        row = rows[kind]
        got = (row["last_publish"], row["last_activity"], row["changed"], row["drift"])
        assert got == (None, None, False, None), kind
        assert row["activity_status"] == "read", kind
        assert "drift" not in row["findings"], kind
