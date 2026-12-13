"""`fs schedule` (#78): read a schedule, change one through the gate.

A fake tenant answers the documented shapes of "Datasets - Get / Update
Refresh Schedule In Group" and "Job Scheduler - List / Update / Create Item
Schedule" on learn.microsoft.com, behind the real send step, reached
through the session factory of `cli/gate.py`. The item lists of the search
are the recorded transport of `conftest.estate_client`. Every name and id
here is fictional. Nothing here sends a request.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx
import pytest
from rich.cells import cell_len
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli import schedule as schedule_cmd
from fabricsensei.core import gate, writes
from fabricsensei.core.profiles import Profile, ProfileError, ProfileStore
from fabricsensei.core.refresh import WINDOWS_ZONES
from fabricsensei.core.writes import schedule
from fabricsensei.fabric import send as send_step
from fabricsensei.fabric.client import RestError
from test_gate import journal, token_for

runner = CliRunner()

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
OTHER_ID = "00000000-0000-0000-0000-0000000000b0"
SALES = "aaaaaaaa-aaaa-aaaa-aaaa-000000000301"
MARGIN = "aaaaaaaa-aaaa-aaaa-aaaa-000000000302"
PIPE = "aaaaaaaa-aaaa-aaaa-aaaa-000000000303"
BOOK = "aaaaaaaa-aaaa-aaaa-aaaa-000000000304"
REPORT = "aaaaaaaa-aaaa-aaaa-aaaa-000000000305"
SCHED = "aaaaaaaa-aaaa-aaaa-aaaa-000000000901"
NEW = "aaaaaaaa-aaaa-aaaa-aaaa-000000000902"
OTHER_SCHEDULE = "aaaaaaaa-aaaa-aaaa-aaaa-000000000903"

ITEMS = [
    {"id": SALES, "displayName": "Sales", "type": "SemanticModel"},
    {"id": MARGIN, "displayName": "Margin", "type": "SemanticModel"},
    {"id": PIPE, "displayName": "Orders Ingest", "type": "DataPipeline"},
    {"id": BOOK, "displayName": "Clean Up", "type": "Notebook"},
    {"id": REPORT, "displayName": "Sales Report", "type": "Report"},
]
GROUP = f"/v1.0/myorg/groups/{DEV_ID}/datasets"
MODEL_PATH = f"{GROUP}/{SALES}/refreshSchedule"
PIPE_LIST = f"/workspaces/{DEV_ID}/items/{PIPE}/jobs/Pipeline/schedules"
BOOK_LIST = f"/workspaces/{DEV_ID}/items/{BOOK}/jobs/RunNotebook/schedules"


def model_schedule() -> dict[str, Any]:
    """The documented answer of "Get Refresh Schedule In Group"."""
    return {
        "days": ["Monday", "Wednesday"], "times": ["06:00", "18:30"],
        "enabled": True, "localTimeZoneId": "Eastern Standard Time",
        "notifyOption": "MailOnFailure",
    }  # fmt: skip


def pipe_row() -> dict[str, Any]:
    """One row of "List Item Schedules": daily at 07:00 Eastern."""
    return {
        "id": SCHED, "enabled": True, "createdDateTime": "2026-08-01T12:00:00Z",
        "configuration": {
            "type": "Daily", "startDateTime": "2026-08-01T00:00:00",
            "endDateTime": "2099-08-01T00:00:00",
            "localTimeZoneId": "Eastern Standard Time", "times": ["07:00"],
        },
        "owner": {"id": "aaaaaaaa-aaaa-aaaa-aaaa-000000000999", "type": "User",
                  "userDetails": {"userPrincipalName": "bo@acme.example"}},
    }  # fmt: skip


@dataclass
class Tenant:
    """One workspace: the items of `ITEMS`. A PATCH or a POST changes the
    schedule it names, unless the tenant is `deaf`."""

    model: dict[str, Any] | None = field(default_factory=model_schedule)
    lists: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {PIPE_LIST: [pipe_row()], BOOK_LIST: []}
    )
    capacity: str = ""
    deaf: bool = False
    #: The answer to a POST: `"id"` the documented one, `"none"` no id,
    #: `"other"` an id while the row is filed under another one.
    made: str = "id"
    #: The status of the schedule read of the model `Margin`.
    margin: int = 404
    #: More items in the item list, and a list that names a next page.
    extra: list[dict[str, Any]] = field(default_factory=list)
    cut: bool = False
    budget: Any = None
    sent: list[tuple[str, str, Any]] = field(default_factory=list)
    #: Answer every send with this status and JSON body.
    refuse: tuple[int, Any] | None = None

    def read(self, path: str) -> Any:
        if path == MODEL_PATH:
            if self.model is None:
                raise RestError("GET refreshSchedule: status 404", status_code=404)
            return copy.deepcopy(self.model)
        if path == f"{GROUP}/{MARGIN}/refreshSchedule":
            raise RestError("GET refreshSchedule failed", status_code=self.margin)
        if path.startswith(f"{GROUP}/") and path.endswith("/refreshSchedule"):
            return {"days": ["Monday"], "times": ["12:00"], "enabled": True,
                    "localTimeZoneId": "Eastern Standard Time"}  # fmt: skip
        if path == f"{GROUP}/{SALES}":
            return {"id": SALES, "configuredBy": "ana@acme.example"}
        if path == f"/workspaces/{DEV_ID}":
            return {"id": DEV_ID, "capacityId": self.capacity} if self.capacity else {
                "id": DEV_ID
            }
        if path == f"/workspaces/{DEV_ID}/items":
            listing: dict[str, Any] = {"value": copy.deepcopy(ITEMS) + self.extra}
            if self.cut:
                listing["continuationToken"] = "next"
            return listing
        if path in self.lists:
            return {"value": copy.deepcopy(self.lists[path])}
        raise AssertionError(f"an unplanned read: {path}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        path = request.url.path
        self.sent.append((request.method, path, body))
        if self.refuse is not None:
            return httpx.Response(self.refuse[0], json=self.refuse[1])
        if self.deaf:
            return httpx.Response(200)
        if path == MODEL_PATH:
            assert self.model is not None
            value = body["value"]
            if value.get("enabled") is False and set(value) != {"enabled"}:
                # "A request that disables the refresh schedule should
                # contain no other changes": the live v1.0 400.
                return httpx.Response(400, json=POWERBI_400)
            self.model.update(value)
            return httpx.Response(200)
        if request.method == "POST":
            filed = OTHER_SCHEDULE if self.made == "other" else NEW
            row = {"id": filed, **body}
            self.lists[path].append(row)
            answer = {**row, "id": NEW} if self.made != "none" else body
            return httpx.Response(201, json=answer)
        listed, _, wanted = path.rpartition("/")
        for row in self.lists[listed]:
            if row["id"] == wanted:
                row.update(body)
        return httpx.Response(200, json=body)

    def session(self, profile: Profile) -> cli_gate.Session:
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read, budget=self.budget)


@dataclass
class Budget:
    """A call budget with `left` calls."""

    left: int

    def remaining(self, **_: Any) -> int:
        return self.left

    def take(self, **_: Any) -> None:
        self.left -= 1


def save(**overrides: Any) -> Profile:
    fields: dict[str, Any] = {
        "name": "acme",
        "tenant_id": gate.PLACEHOLDER_TENANT,
        "writes_allowed_tenant": gate.PLACEHOLDER_TENANT,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": "operator@example.invalid",
        "workspace_map": {"dev": DEV_ID},
        "writes": {"dev": DEV_ID},
        "stage": {DEV_ID: "dev"},
        "read_only": False,
        "time_zone": "America/New_York",
    }
    store = ProfileStore()
    store.profiles["acme"] = Profile(**{**fields, **overrides})
    store.save()
    return store.profiles["acme"]


@dataclass
class Bench:
    tenant: Tenant
    rest: Any

    def fs(self, *args: str, lead: tuple[str, ...] = ("--json",)) -> Any:
        """Run `fs`, with one item list queued for the search."""
        self.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
        return runner.invoke(app, [*lead, *args], env={"COLUMNS": "200"})


@pytest.fixture
def bench(
    config_home: Any, estate_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Bench:
    config_home.mkdir(parents=True, exist_ok=True)
    save()
    made = Bench(Tenant(), estate_client)
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    monkeypatch.setattr(writes.time, "sleep", lambda seconds: None)
    return made


PRO = "Pro workspace: 8 refreshes a day"
PAST = "the start time is in the past — the tenant can start a run at once"
REACHES_ANA = "ana: the model owner, who gets the refresh failure mail"
REACHES_BO = "bo: the schedule owner now — the signed-in account becomes the owner"


def changes(*rows: tuple[str, str, str]) -> list[dict[str, str]]:
    return [{"what": w, "before": b, "after": a} for w, b, a in rows]


# -- the write ---------------------------------------------------------------


def test_a_schedule_change_plans_sends_one_request_and_reads_it_back(
    bench: Bench,
) -> None:
    """A model: one PATCH of its refresh schedule. A run item: one PATCH of
    its one schedule, or one POST of a new one when it has none. Each plan
    names who it reaches, by handle; the verify reads the schedule back; the
    journal row keeps the old value. `executionData` goes back exactly as it
    was read. A start in the past is warned. A tenant that keeps the old
    schedule fails, and a POST is verified on the id it answered only."""
    ny = "America/New_York"
    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    data = {"tableName": "Orders", "optimizeSettings": {"vOrder": False}}
    with_data = {PIPE_LIST: [{**pipe_row(), "executionData": data}], BOOK_LIST: []}
    rows = [
        # (tenant lists, args, operation, changes, reaches, warnings, method,
        #  path, body, exit)
        (None, ("acme/Sales", "--times", "07:00,19:00"), "model.schedule",
         changes(("state", "on", "on"), ("days", "Mon, Wed", "Mon, Wed"),
                 ("times", "06:00, 18:30", "07:00, 19:00"), ("zone", ny, ny)),
         REACHES_ANA,
         [PRO, "collision · Orders Ingest (pipeline) starts in the same hour: 07:00"],
         "PATCH", MODEL_PATH,
         {"value": {"days": ["Monday", "Wednesday"],
                    "localTimeZoneId": "Eastern Standard Time",
                    "times": ["07:00", "19:00"]}}, 0),
        # `--off` sends `enabled: false` and nothing else, as the API asks.
        (None, ("acme/Sales", "--off"), "model.schedule",
         changes(("state", "on", "off"), ("days", "Mon, Wed", "Mon, Wed"),
                 ("times", "06:00, 18:30", "06:00, 18:30"), ("zone", ny, ny)),
         REACHES_ANA, [PRO], "PATCH", MODEL_PATH, {"value": {"enabled": False}}, 0),
        (None,
         ("acme/Orders Ingest", "--days", "mon,tue,wed,thu,fri", "--times", "08:00"),
         "item.schedule",
         changes(("state", "on", "on"),
                 ("days", "every day", "Mon, Tue, Wed, Thu, Fri"),
                 ("times", "07:00", "08:00"), ("zone", ny, ny)),
         REACHES_BO, [PAST], "PATCH", f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "configuration": {
             "type": "Weekly", "weekdays": weekdays, "times": ["08:00"],
             "localTimeZoneId": "Eastern Standard Time",
             "startDateTime": "2026-08-01T00:00:00",
             "endDateTime": "2099-08-01T00:00:00"}}, 0),
        (with_data, ("acme/Orders Ingest", "--times", "08:00", "--tz", "Europe/London"),
         "item.schedule",
         changes(("state", "on", "on"), ("days", "every day", "every day"),
                 ("times", "07:00", "08:00"), ("zone", ny, "Europe/London")),
         REACHES_BO, [PAST], "PATCH", f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "executionData": data, "configuration": {
             "type": "Daily", "times": ["08:00"],
             "localTimeZoneId": "GMT Standard Time",
             "startDateTime": "2026-08-01T00:00:00",
             "endDateTime": "2099-08-01T00:00:00"}}, 0),
    ]  # fmt: skip
    for lists, args, operation, rows_, reaches, warnings, method, path, body, code in (
        rows
    ):
        bench.tenant = Tenant(lists=copy.deepcopy(lists)) if lists else Tenant()
        planned = bench.fs("schedule", "set", *args)
        assert planned.exit_code == 2, planned.output
        plan = json.loads(planned.stdout)
        assert (plan["operation"], plan["changes"]) == (operation, rows_), args
        assert (plan["reaches"], plan["warnings"]) == (reaches, warnings), args
        assert len(plan["slots"]) == 24 and bench.tenant.sent == [], args
        # `--plan` (#87): the same plan and slots, exit 0, nothing sent.
        only = bench.fs("schedule", "set", *args, "--plan")
        assert only.exit_code == 0, (args, only.output)
        assert json.loads(only.stdout)["slots"] == plan["slots"], args
        assert bench.tenant.sent == [], args
        done = bench.fs("schedule", "set", *args, "--plan-hash", plan["plan_hash"])
        assert done.exit_code == code, (args, done.output)
        assert bench.tenant.sent == [(method, path, body)], args
        row = journal()[-1]
        assert (row["operation"], row["method"], row["path"], row["status"]) == (
            operation, method, path, "done"
        ), args
        assert json.loads(row["old_value"])["times"] == rows_[2]["before"], args

    # No schedule yet: one POST of the list path, starting tomorrow 00:00 UTC.
    bench.tenant = Tenant()
    planned = json.loads(bench.fs("schedule", "set", "acme/Clean Up", "--times",
                                  "09:00").stdout)  # fmt: skip
    assert planned["reaches"] == "the signed-in account: the owner of the new schedule"
    assert planned["changes"][0] == {"what": "state", "before": "no schedule",
                                     "after": "on"}  # fmt: skip
    assert re.fullmatch(
        r"a new schedule: it starts \d{4}-\d\d-\d\d 00:00 UTC and ends "
        r"\d{4}-\d\d-\d\d 00:00 UTC", planned["warnings"][0]
    )
    done = bench.fs("schedule", "set", "acme/Clean Up", "--times", "09:00",
                    "--plan-hash", planned["plan_hash"])  # fmt: skip
    assert done.exit_code == 0, done.output
    ((method, path, body),) = bench.tenant.sent
    assert (method, path, body["enabled"]) == ("POST", BOOK_LIST, True)
    assert body["configuration"]["startDateTime"].endswith("T00:00:00Z")

    # A tenant that keeps the old schedule: exit 2, the row stays `sent`.
    bench.tenant = Tenant(deaf=True)
    args = ("schedule", "set", "acme/Sales", "--times", "07:00")
    planned = json.loads(bench.fs(*args).stdout)
    done = bench.fs(*args, "--plan-hash", planned["plan_hash"])
    assert done.exit_code == 2
    row = journal()[-1]
    assert (row["status"], row["detail"]) == (
        "sent",
        "the verify did not see: the schedule reads on · Mon, Wed · 07:00 · "
        "America/New_York",
    )

    # A POST answered with no id, or with an id the list does not hold (a
    # schedule that matches is there, filed under another id): never done.
    args = ("schedule", "set", "acme/Clean Up", "--times", "09:00")
    for made, detail in [
        ("none", "the verify did not see: schedule id not returned"),
        ("other", "the verify did not see: the schedule reads on · every day · "
                  "09:00 · America/New_York"),
    ]:  # fmt: skip
        bench.tenant = Tenant(made=made)
        planned = json.loads(bench.fs(*args).stdout)
        done = bench.fs(*args, "--plan-hash", planned["plan_hash"])
        assert done.exit_code == 2, made
        assert (journal()[-1]["status"], journal()[-1]["detail"]) == ("sent", detail)


#: The documented error body of the Power BI API, and of the Fabric API.
POWERBI_400 = {
    "error": {
        "code": "InvalidRequest",
        "message": "Invalid refresh schedule, ask ana@acme.example",
        "pbi.error": {"code": "ModelRefreshScheduleInvalid", "details": []},
    }
}
FABRIC_400 = {
    "requestId": "aaaaaaaa-0000-0000-0000-000000000001",
    "errorCode": "InvalidInput",
    "message": "The start time must be in the future. " + "x" * 400,
    "moreDetails": [],
}


def test_a_refused_send_names_the_tenant_error(bench: Bench) -> None:
    """Live, v1.0: a refresh schedule PATCH answered 400 and fs said only
    "the tenant answered status 400 to step 1". The line now holds the
    tenant's error code and message (Power BI `error.code`, `pbi.error.code`,
    `error.message`; Fabric `errorCode`, `message`), redacted and cut to
    `gate.TENANT_ERROR_MAX` characters, in the stderr line, the journal row
    and `--json` as `tenant_error`. Nothing more is sent."""
    rows = [
        # (the tenant's answer, args, the tenant error)
        ((400, POWERBI_400), ("acme/Sales", "--times", "07:00"),
         "InvalidRequest / ModelRefreshScheduleInvalid: Invalid refresh "
         "schedule, ask [email]"),
        ((400, FABRIC_400), ("acme/Clean Up", "--times", "09:00"),
         None),
        ((500, ["not an error object"]), ("acme/Sales", "--times", "07:00"), ""),
    ]  # fmt: skip
    for answer, args, want in rows:
        bench.tenant = Tenant(refuse=answer)
        cmd = ("schedule", "set", *args)
        planned = json.loads(bench.fs(*cmd).stdout)
        done = bench.fs(*cmd, "--plan-hash", planned["plan_hash"])
        assert done.exit_code == 2, done.output
        assert len(bench.tenant.sent) == 1
        body = json.loads(done.stdout)
        got = body.get("tenant_error", "")
        if want is None:
            assert got.startswith("InvalidInput: The start time must be in the future.")
            assert len(got) <= gate.TENANT_ERROR_MAX and got.endswith("…")
        else:
            assert got == want
        line = f"the tenant answered status {answer[0]} to step 1"
        assert body["error"].startswith(line + (f": {got}" if got else " "))
        assert journal()[-1]["detail"] == line + (f": {got}" if got else "")
        assert "acme.example" not in done.output


def test_a_model_schedule_that_stays_off_is_changed_without_enabled(
    bench: Bench,
) -> None:
    """Live, v1.0: `fs schedule set "<model>" --days sun --times 05:00 --tz
    UTC` on a schedule that was off sent `{"value": {"enabled": false, "days":
    ["Sunday"], "times": ["05:00"], "localTimeZoneId": "UTC"}}` and the tenant
    answered 400: "A request that disables the refresh schedule should
    contain no other changes". `enabled` goes only when the state changes:
    the schedule stays off, gets its new days, times and zone, and the read
    back holds them. `--on` with the same flags sends `enabled: true`."""
    live = {"enabled": False, "days": ["Sunday"], "times": ["05:00"],
            "localTimeZoneId": "UTC"}  # fmt: skip
    args = ("acme/Sales", "--days", "sun", "--times", "05:00", "--tz", "UTC")
    rows = [
        # (extra flags, the value sent, enabled after)
        ((), {k: v for k, v in live.items() if k != "enabled"}, False),
        (("--on",), {**live, "enabled": True}, True),
    ]
    for extra, value, enabled in rows:
        model = {**model_schedule(), "enabled": False}
        bench.tenant = Tenant(model=model)
        cmd = ("schedule", "set", *args, *extra)
        planned = json.loads(bench.fs(*cmd).stdout)
        done = bench.fs(*cmd, "--plan-hash", planned["plan_hash"])
        assert done.exit_code == 0, done.output
        assert bench.tenant.sent == [("PATCH", MODEL_PATH, {"value": value})]
        assert bench.tenant.sent[0][2]["value"] != live
        held = bench.tenant.model
        assert held is not None
        assert (held["enabled"], held["days"], held["times"]) == (
            enabled, ["Sunday"], ["05:00"]
        ), extra


def test_a_tenant_error_that_cannot_be_read_keeps_the_status_line(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tenant error is extra: when reading it fails, the step still ends
    `the tenant answered status 400 to step 1`, not a failed send."""
    from fabricsensei.fabric import send

    def broken(body: Any) -> str:
        raise RuntimeError("a bug in the reader")

    monkeypatch.setattr(send, "tenant_error_of", broken)
    bench.tenant = Tenant(refuse=(400, POWERBI_400))
    cmd = ("schedule", "set", "acme/Sales", "--times", "07:00")
    planned = json.loads(bench.fs(*cmd).stdout)
    done = bench.fs(*cmd, "--plan-hash", planned["plan_hash"])
    assert done.exit_code == 2, done.output
    assert "tenant_error" not in json.loads(done.stdout)
    assert journal()[-1]["detail"] == "the tenant answered status 400 to step 1"


def test_a_schedule_change_is_refused_before_anything_is_sent(bench: Bench) -> None:
    """Every refusal exits 2 with its own `unanswered` word and sends nothing:
    a bad flag, `--off` with another change, nothing to change, the Pro
    limit, a zone with no Windows id, an item with two schedules."""
    two = {PIPE_LIST: [pipe_row(), {**pipe_row(), "id": NEW}], BOOK_LIST: []}
    every = {"type": "Cron", "interval": 10, "localTimeZoneId": "UTC"}
    cron = {PIPE_LIST: [{**pipe_row(), "configuration": every}], BOOK_LIST: []}
    nine = ",".join(f"{hour:02d}:00" for hour in range(9))
    rows = [
        # (tenant, args, unanswered, a piece of the error)
        (Tenant(), ("acme/Sales", "--times", "06:15"), "schedule", "on :00 or :30"),
        (Tenant(), ("acme/Sales", "--days", "funday"), "schedule", "invalid day"),
        (Tenant(), ("acme/Sales", "--tz", "Mars/Base"), "schedule", "IANA"),
        (Tenant(), ("acme/Sales", "--off", "--times", "06:00"), "schedule",
         "--off changes nothing else"),
        (Tenant(), ("acme/Sales",), "schedule", "name what to change"),
        (Tenant(model=None), ("acme/Sales", "--off"), "schedule",
         "has no schedule"),
        (Tenant(), ("acme/Sales", "--times", nine), "limit",
         "a Pro workspace takes 8 scheduled refreshes a day — the plan asks 9"),
        (Tenant(), ("acme/Sales", "--times", "06:00", "--tz", "Asia/Tokyo"),
         "zone", "fs knows none for Asia/Tokyo"),
        (Tenant(lists=two), ("acme/Orders Ingest", "--times", "06:00"),
         "schedules", f"has 2 schedules — pass --schedule <id>: {SCHED}, {NEW}"),
        (Tenant(lists=two), ("acme/Orders Ingest", "--times", "06:00",
                             "--schedule", "aaaaaaaa"), "schedules",
         "has no schedule aaaaaaaa"),
        # `--tz` alone would move the real run time.
        (Tenant(), ("acme/Sales", "--tz", "Europe/London"), "zone",
         "--tz moves the real run time"),
        (Tenant(lists=cron), ("acme/Orders Ingest", "--tz", "UTC"), "schedule",
         "runs on a cron schedule, which keeps its own zone here"),
        # The plan must fit the budget above its reserve of 10: a model reads
        # 4 paths and 10 neighbours at most.
        (Tenant(budget=Budget(23)), ("acme/Sales", "--times", "07:00"), "budget",
         "this write can spend 14 calls, and the budget has 13 above its reserve"),
    ]  # fmt: skip
    for tenant, args, reason, words in rows:
        bench.tenant = tenant
        result = bench.fs("schedule", "set", *args)
        assert result.exit_code == 2, (args, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], (args, body)
        assert words in body["error"], (args, body)
        assert tenant.sent == [], args
    # On a capacity the same nine times are a plan, with no Pro warning.
    bench.tenant = Tenant(capacity="aaaaaaaa-aaaa-aaaa-aaaa-00000000c0c0")
    plan = json.loads(bench.fs("schedule", "set", "acme/Sales", "--times", nine).stdout)
    assert PRO not in plan["warnings"] and "plan_hash" in plan
    # The same times again: already in the planned state, nothing sent.
    bench.tenant = Tenant()
    same = bench.fs("schedule", "set", "acme/Sales", "--times", "06:00,18:30")
    assert same.exit_code == 0 and json.loads(same.stdout)["status"] == "noop"


@dataclass
class SpendingTenant(Tenant):
    """A tenant whose every read spends one call of its budget, as the real
    reader does."""

    reads: int = 0

    def read(self, path: str) -> Any:
        self.reads += 1
        self.budget.take()
        return super().read(path)

    def personal(self, workspace_id: str) -> bool:
        """The "My workspace" check of each connect: one read of the list."""
        self.budget.take()
        return False

    def session(self, profile: Profile) -> cli_gate.Session:
        return dataclasses.replace(super().session(profile), personal=self.personal)


def test_the_budget_check_of_a_schedule_change_is_its_real_worst_case(
    bench: Bench,
) -> None:
    """Live, v1.0: a schedule change was refused with 31 calls above the
    reserve, for an estimate of 32: two plans with 10 neighbour reads each,
    in a workspace with fewer items. The gate now checks each stage: the
    most one plan reads before the plan, then the reads that plan made, the
    send and the verify before the send. Nothing is sent when a stage does
    not fit."""
    from fabricsensei.core.writes import schedule as schedule_write

    args = ("schedule", "set", "acme/Sales", "--times", "07:00")
    # The plan-time estimate is one plan of a model, at most.
    write = schedule_write.ChangeSchedule(
        item_id=SALES, item="Sales", item_type="SemanticModel",
        wanted=schedule_write.Wanted(times=("07:00",)),
    )  # fmt: skip
    plan_max = schedule_write.MODEL_READS + schedule_write.MAX_NEIGHBOURS
    assert write.calls == plan_max
    tenant = Tenant()

    def reader(path: str) -> Any:
        """The gate's reader: a failed read is a refusal with its status."""
        try:
            return tenant.read(path)
        except RestError as exc:
            raise gate.GateRefused("read", "failed", status=exc.status_code) from None

    gate.make_plan(write, gate.Target(save(), "dev"), reader)
    read = write.plan_reads
    assert read is not None and 4 < read < plan_max
    assert write.calls == read + 1 + schedule_write.VERIFY_ATTEMPTS

    # The live case: 41 left, 31 above the reserve. The plan-only run and
    # the run of the hash both fit, and the change is done.
    bench.tenant = SpendingTenant(budget=Budget(41))
    planned = bench.fs(*args)
    assert planned.exit_code == 2, planned.output
    done = bench.fs(*args, "--plan-hash", json.loads(planned.stdout)["plan_hash"])
    assert done.exit_code == 0, done.output
    assert len(bench.tenant.sent) == 1

    # A plan that fits, and a rest that does not: refused after the plan,
    # before the send. Each connect also reads the workspace list for the
    # "My workspace" check: one call more in each stage.
    left = 10 + plan_max + 1
    bench.tenant = SpendingTenant(budget=Budget(left))
    planned = bench.fs(*args)
    plan_hash = json.loads(planned.stdout)["plan_hash"]
    bench.tenant = SpendingTenant(budget=Budget(left))
    refused = bench.fs(*args, "--plan-hash", plan_hash)
    assert refused.exit_code == 2, refused.output
    body = json.loads(refused.stdout)
    assert body["unanswered"] == ["budget"]
    assert f"this write can spend {read + 4 + 1} calls" in body["error"]
    assert bench.tenant.sent == []
    # One call short of the plan stage: refused before anything is read.
    bench.tenant = SpendingTenant(budget=Budget(left - 1))
    short = bench.fs(*args)
    assert json.loads(short.stdout)["unanswered"] == ["budget"]
    assert f"can spend {plan_max + 1} calls" in json.loads(short.stdout)["error"]
    assert bench.tenant.reads == 0 and bench.tenant.budget.left == left - 1


def test_the_plan_prints_a_reaches_line_and_the_slot_strip(bench: Bench) -> None:
    """The text plan pins `reaches` under `does`, warns a collision, and ends
    with the 24-hour strip of the days it runs. `--json` gives the strip as
    `slots` and the collisions as `collisions`, never as text."""
    args = ("schedule", "set", "acme/Sales", "--times", "07:00,19:00")
    printed = bench.fs(*args, lead=())
    assert printed.exit_code == 2
    strip = "· · · · · · · × · · · · · · · · · · · ■ · · · ·"
    assert all(cell_len(cell) == 1 for cell in strip.split()), "one cell each"
    assert (
        "plan · model.schedule · acme/dev · stage dev\n"
        "  change the schedule of Sales (model)\n"
        f"  reaches {REACHES_ANA}\n"
        f"  ⚠ {PRO}\n"
        "  ⚠ collision · Orders Ingest (pipeline) starts in the same hour: 07:00\n"
        "  state: on → on\n"
        "  days: Mon, Wed → Mon, Wed\n"
        "  times: 06:00, 18:30 → 07:00, 19:00\n"
        "  zone: America/New_York → America/New_York\n"
        "  slots · America/New_York · Mon, Wed\n"
        "    00    03    06    09    12    15    18    21\n"
        f"    {strip}\n"
        f"{schedule_cmd.STRIP_KEY}\n"
    ) in printed.stdout
    plan = json.loads(bench.fs(*args).stdout)
    states = {slot["hour"]: slot["state"] for slot in plan["slots"]}
    assert (states["07:00"], states["19:00"], states["06:00"]) == (
        "collision", "this", "free"
    )
    assert plan["slots"][7]["items"] == ["Orders Ingest"]
    assert plan["collisions"] == [
        {"item": "Orders Ingest", "type": "pipeline", "hours": ["07:00"]}
    ]


def test_extra_json_keys_never_overwrite_the_gates_keys(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`more_json` adds keys to the `--json` object of a write and changes
    none of the gate's."""
    real = cli_gate.run_write

    def forged(*args: Any, **kwargs: Any) -> int:
        def extra(plan: gate.Plan) -> dict[str, Any]:
            return {"operation": "forged", "status": "done", "slots": ["kept"]}

        return real(*args, **{**kwargs, "more_json": extra})

    monkeypatch.setattr(cli_gate, "run_write", forged)
    # A forged object is no shape of `fs`: it is not held to the pin (#104).
    import pins

    monkeypatch.setattr(pins, "fits", lambda *args: None)
    line = ("schedule", "set", "acme/Sales", "--times", "07:00")
    plan = json.loads(bench.fs(*line).stdout)
    assert (plan["operation"], plan["status"], plan["slots"]) == (
        "model.schedule", "planned", ["kept"]
    )


def test_a_collision_read_that_fails_is_counted_never_hidden(bench: Bench) -> None:
    """A neighbour that answers `403`, a neighbour past the cap of 10, and
    an item list cut after its first page each warn that a collision can be
    hidden. Only a model that answers `404` has no schedule."""
    hidden = "a collision can be hidden"
    more = [
        {"id": f"aaaaaaaa-aaaa-aaaa-aaaa-0000000004{n:02d}", "displayName": f"M{n}",
         "type": "SemanticModel"}
        for n in range(9)
    ]  # fmt: skip
    rows = [
        # (tenant, the warnings about reads)
        (Tenant(), []),
        (Tenant(margin=403), [f"1 neighbours not read — {hidden}"]),
        (Tenant(extra=more), [f"2 neighbours not read — {hidden}"]),
        (Tenant(cut=True), [f"the item list was cut after its first page — {hidden}"]),
    ]  # fmt: skip
    for tenant, notes in rows:
        bench.tenant = tenant
        plan = json.loads(
            bench.fs("schedule", "set", "acme/Sales", "--times", "09:00").stdout
        )
        got = [line for line in plan["warnings"] if hidden in line]
        assert got == notes, notes


# -- the gate change ---------------------------------------------------------


def test_the_send_step_takes_a_patch_on_the_two_schedule_paths_only() -> None:
    """A PATCH is the refresh schedule of one model or one schedule of one
    run item, in the checked workspace, with the documented body keys only.
    Every other path, workspace, query or key is refused before a send."""
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        return httpx.Response(200)

    http = httpx.Client(
        transport=httpx.MockTransport(answer), base_url="https://tenant.invalid",
        headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
    )  # fmt: skip
    model = {"value": {"enabled": False}}
    item = {"enabled": True, "configuration": {"type": "Daily", "times": ["06:00"]}}
    rows = [
        # (path, body, the refusal or "" for a send)
        (MODEL_PATH, model, ""),
        (f"{PIPE_LIST}/{SCHED}", item, ""),
        (MODEL_PATH.replace(DEV_ID, OTHER_ID), model, "not inside"),
        (f"{PIPE_LIST}/{SCHED}".replace(DEV_ID, OTHER_ID), item, "not inside"),
        (f"{MODEL_PATH}?x=1", model, "a query or a fragment"),
        (f"{MODEL_PATH}/more", model, "one schedule"),
        (f"{GROUP}/{SALES}", model, "one schedule"),
        (f"{GROUP}/{SALES}/refreshes", model, "one schedule"),
        (PIPE_LIST, item, "one schedule"),
        (f"{PIPE_LIST}/{SCHED}/more", item, "one schedule"),
        (f"/workspaces/{DEV_ID}/items/{PIPE}", item, "one schedule"),
        (f"/workspaces/{DEV_ID}", item, "not inside"),
        (MODEL_PATH, {"value": {"enabled": False, "owner": "x"}}, "one schedule"),
        # No flag changes who gets the failure mail: the key is refused.
        (MODEL_PATH, {"value": {"notifyOption": "MailOnFailure"}}, "one schedule"),
        (MODEL_PATH, {"value": {"enabled": "false"}}, "one schedule"),
        (MODEL_PATH, {"value": {"times": [{"at": "06:00"}]}}, "one schedule"),
        (MODEL_PATH, {"enabled": False}, "one schedule"),
        (MODEL_PATH, {"value": {}}, "one schedule"),
        (f"{PIPE_LIST}/{SCHED}", {**item, "owner": {}}, "one schedule"),
        (f"{PIPE_LIST}/{SCHED}", {}, "one schedule"),
        (f"{PIPE_LIST}/{SCHED}", {"enabled": True}, "one schedule"),
        (f"{PIPE_LIST}/{SCHED}", {**item, "executionData": "x"}, "one schedule"),
        # `executionData` goes back as JSON data it was read as: bounded.
        (f"{PIPE_LIST}/{SCHED}",
         {**item, "executionData": {"parameters": {"a": [1, "b", None, 2.5]}}}, ""),
        (f"{PIPE_LIST}/{SCHED}",
         {**item, "executionData": {"a": {"b": {"c": {"d": {"e": 1}}}}}},
         "one schedule"),
        (f"{PIPE_LIST}/{SCHED}",
         {**item, "executionData": {"big": "x" * 20_000}}, "one schedule"),
        (f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "configuration": {"type": "Hourly", "times": []}},
         "one schedule"),
        (f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "configuration": {"type": "Daily", "owner": "x"}},
         "one schedule"),
        (f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "configuration": {"type": "Cron", "interval": True}},
         "one schedule"),
        (f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "configuration": {"type": "Daily", "times": [["06:00"]]}},
         "one schedule"),
        (f"{PIPE_LIST}/{SCHED}",
         {"enabled": True, "configuration": {"type": "Monthly", "recurrence": 1,
                                              "occurrence": {"dayOfMonth": 2}}},
         ""),
        ("/deploymentPipelines/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/deploy", item,
         "only the deploy"),
    ]  # fmt: skip
    for path, body, refusal in rows:
        request = gate.WriteRequest("PATCH", path, body)
        bound = {"workspace_id": DEV_ID, "tenant_id": gate.PLACEHOLDER_TENANT}
        if refusal:
            with pytest.raises(ValueError, match=refusal):
                send_step.send_write(http, request, **bound)
            continue
        assert send_step.send_write(http, request, **bound).status == 200, path
    assert sent == [f"PATCH {MODEL_PATH}", *[f"PATCH {PIPE_LIST}/{SCHED}"] * 3]


# -- the read ----------------------------------------------------------------


def test_the_read_shows_each_schedule_in_the_clients_time_zone(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fs schedule <client>/<item>` is `fs schedule show`. The clock times
    are moved into the profile's zone, a day too when they cross midnight;
    the tenant's own zone is kept. A model with no schedule is an answer."""
    monkeypatch.setattr(schedule_cmd, "_today", lambda: date(2026, 1, 5))
    save(time_zone="UTC")
    model = schedule.model_slots(model_schedule())
    rows = [
        # (args, queued schedule answer, the schedules)
        (("acme/Sales",), (200, model_schedule()), [{
            "id": None, "enabled": True, "kind": "weekly",
            "days": ["Monday", "Wednesday"], "times": ["06:00", "18:30"],
            "interval": None, "tenant_zone": "Eastern Standard Time",
            "local": [{"days": ["Monday", "Wednesday"], "times": ["11:00", "23:30"]}],
            "notify": "MailOnFailure", "owner": None, "ends": None}]),
        (("show", "acme/Sales"), (404, {}), []),
        (("acme/Orders Ingest",), (200, {"value": [
            {**pipe_row(), "configuration": {**pipe_row()["configuration"],
                                             "times": ["21:30"]}},
            {"id": NEW, "enabled": False, "configuration": {
                "type": "Cron", "interval": 10, "localTimeZoneId": "UTC"}}]}), [
            {"id": SCHED, "enabled": True, "kind": "weekly",
             "days": list(schedule.DAY_NAMES), "times": ["21:30"], "interval": None,
             "tenant_zone": "Eastern Standard Time",
             "local": [{"days": list(schedule.DAY_NAMES), "times": ["02:30"]}],
             "notify": None, "owner": "bo", "ends": "2099-08-01T00:00:00Z"},
            {"id": NEW, "enabled": False, "kind": "cron", "days": [], "times": [],
             "interval": 10, "tenant_zone": "UTC", "local": [], "notify": None,
             "owner": None, "ends": None}]),
    ]  # fmt: skip
    assert model is not None
    for args, (status, answer), schedules in rows:
        bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
        bench.rest.queue(status, body=answer)
        result = runner.invoke(app, ["--json", "schedule", *args])
        assert result.exit_code == 0, (args, result.output)
        body = json.loads(result.stdout)
        assert (body["zone"], body["schedules"]) == ("UTC", schedules), args
    bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
    bench.rest.queue(200, body=model_schedule())
    text = runner.invoke(app, ["schedule", "acme/Sales"], env={"COLUMNS": "200"})
    assert text.stdout == (
        "schedule · acme/dev/Sales · model · times in UTC\n"
        "✓ on · Mon, Wed 11:00, 23:30\n"
        "  set in Eastern Standard Time: Mon, Wed · 06:00, 18:30 · failure mail on\n"
    )
    # The end of a run item schedule is printed: one that stops can be seen.
    bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
    bench.rest.queue(200, body={"value": [pipe_row()]})
    text = runner.invoke(app, ["schedule", "acme/Orders Ingest"])
    assert (
        f"  set in Eastern Standard Time: every day · 07:00 · id {SCHED} · "
        "ends 2099-08-01\n"
    ) in text.stdout


def test_the_slot_grid_lists_every_watched_workspace_within_the_budget(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fs schedule list <client>` (AC1 of #78): one item list read for each
    watched workspace, one schedule read for each model and run item, and a
    24-hour strip of each, in the client's time zone. Two items that start in
    the same hour collide (exit 1). At the reserve of the budget the reads
    stop, and the rest are counted as not read."""
    from fabricsensei.fabric.client import RateBudget

    six = {"days": ["Monday"], "times": ["06:00"], "enabled": True,
           "localTimeZoneId": "Eastern Standard Time"}  # fmt: skip
    pipe = {"value": [{**pipe_row(), "configuration": {
        **pipe_row()["configuration"], "times": ["06:00", "09:00"]}}]}  # fmt: skip
    answers = [(200, six), (404, {}), (200, pipe), (200, {"value": []})]
    rows = [
        # (budget left, exit, Sales cells at 06 and 09, all row, unread)
        (None, 1, ("collision", "free"), ("collision", "other"), 0),
        (10, 0, None, None, 4),
    ]  # fmt: skip
    for left, code, sales, total, unread in rows:
        if left is not None:
            monkeypatch.setattr(
                RateBudget, "remaining", lambda self, _left=left, **_: _left
            )
        bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
        for status, answer in answers:
            bench.rest.queue(status, body=answer)
        result = runner.invoke(app, ["--json", "--fresh", "schedule", "list", "acme"])
        assert result.exit_code == code, (left, result.output)
        (entry,) = json.loads(result.stdout)["workspaces"]
        assert entry["unread"] == unread, left
        if sales is None:
            assert entry["items"] == [], left
            bench.rest.scripted.clear()
            continue
        first = entry["items"][0]
        assert (first["item"], first["slots"][6], first["slots"][9]) == (
            "Sales", *sales
        )
        assert (entry["slots"][6], entry["slots"][9]) == total
    bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
    text = runner.invoke(
        app, ["--fresh", "schedule", "list", "acme"], env={"COLUMNS": "200"}
    )
    assert "⚠ 4 items not read" in text.stdout


# -- the time zone and the hours ---------------------------------------------


def test_the_time_zone_is_a_profile_field_set_by_clients_edit(bench: Bench) -> None:
    """Unset is UTC and is not written; `--time-zone` takes an IANA name and
    nothing else; a hand-edited bad zone is a corrupt profile."""
    assert Profile("x", "t", "c", microsoft_account="a@b.invalid").zone == "UTC"
    assert "time_zone" not in save(time_zone="").to_dict()
    for value, code, kept in [
        ("Europe/Paris", 0, "Europe/Paris"), ("Mars/Base", 2, "Europe/Paris"),
        ("", 0, ""),  # an empty value unsets the zone
    ]:  # fmt: skip
        result = runner.invoke(
            app, ["--json", "clients", "edit", "acme", "--time-zone", value]
        )
        assert result.exit_code == code, (value, result.output)
        assert ProfileStore.load().get("acme").time_zone == kept, value
    data = save().to_dict()
    with pytest.raises(ProfileError, match="time_zone"):
        Profile.from_dict({**data, "time_zone": "Mars/Base"})


def test_a_zone_fs_cannot_map_is_cut_in_the_plan_rows() -> None:
    """The v0.7 audit, F3 on the schedule write: a tenant zone id fs cannot
    map stays the tenant's text. The plan rows (the print, `--json`, the
    journal) cut it as tenant text and keep it short; a known zone shows as
    it is. A revert of `zone_words` in `_changes` shows the raw zone."""
    write = schedule.ChangeSchedule("a", "Sales", "SemanticModel", schedule.Wanted())
    rows = [
        # (the tenant's zone id, what must not show, what shows)
        ("Zone https://evil.invalid/x", "evil.invalid", None),
        ("Zone ops@acme.example", "ops@acme.example", None),
        ("Zone Password=hunter2", "hunter2", None),
        ("America/New_York", None, "America/New_York"),
    ]
    for zone, hidden, shown in rows:
        slots = schedule.model_slots(
            {"enabled": True, "days": ["Monday"], "times": ["06:00"],
             "localTimeZoneId": zone}
        )  # fmt: skip
        assert slots is not None
        changes = write._changes(slots, slots)
        text = json.dumps([[c.what, c.before, c.after] for c in changes])
        if hidden:
            assert hidden not in text and hidden not in slots.words(), zone
            assert len(slots.zone_words()) <= 40
        else:
            assert changes[-1].before == shown


def test_every_known_zone_maps_both_ways_and_hours_cross_midnight() -> None:
    """The Windows id fs sends is the one `core.refresh` reads back. A clock
    time moves to the hour (and the day) of the zone it is shown in."""
    for iana, windows in schedule.IANA_TO_WINDOWS.items():
        assert WINDOWS_ZONES[windows.casefold()] == iana, iana
        assert schedule.iana_of(windows) == iana, iana
    monday = date(2026, 1, 5)
    late = schedule.Slots(True, (0,), ("23:30",), "America/New_York")
    rows = [
        # (slots, zone, (weekday, hour) set)
        (late, "America/New_York", {(0, 23)}),
        (late, "UTC", {(1, 4)}),
        (schedule.Slots(False, (0,), ("06:00",), "UTC"), "UTC", set()),
        (schedule.Slots(True, kind="cron", interval=30, zone="UTC"), "UTC",
         {(day, hour) for day in range(7) for hour in range(24)}),
        (schedule.Slots(True, kind="cron", interval=720, zone="UTC"), "UTC",
         {(day, hour) for day in range(7) for hour in (0, 12)}),
        (schedule.Slots(True, kind="monthly", zone="UTC"), "UTC", set()),
    ]  # fmt: skip
    for slots, zone, hours in rows:
        assert schedule.hours_in(slots, zone, monday) == hours, (slots, zone)
    for text, want in [("mon,Tue,sunday", (0, 1, 6)), ("18:30,06:00", None)]:
        if want is None:
            assert schedule.parse_times(text) == ("06:00", "18:30")
        else:
            assert schedule.parse_days(text) == want
