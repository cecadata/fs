"""`fs sql-sync` (#148): sync a lakehouse SQL endpoint through the write gate.

A fake tenant (`FakeLake`) answers the reads and the one POST, behind the
real send step, reached through the session factory of `cli/gate.py` as in
`tests/test_gate.py`. Nothing here sends a request, and nothing sleeps.

The bodies follow the documented shapes of the Fabric REST API on
learn.microsoft.com ("Lakehouse - Get Lakehouse", "SQL Endpoint - Refresh Sql
Endpoint Metadata", "Long Running Operations - Get Operation State"). Every
name and id here is fictional.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import budget, gate
from fabricsensei.core.profiles import Profile
from fabricsensei.core.writes import sql_sync
from fabricsensei.fabric import send as send_step
from test_gate import DEV_ID, PROD_ID, journal, make_profile, save, token_for

runner = CliRunner()

OPERATION_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa0f"
ENDPOINT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaae0"
NAMES = ("Sales_LH", "Twin_LH", "Broken_LH", "Other_LH")


def lake_id(name: str) -> str:
    return f"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaa{NAMES.index(name):02d}"


# -- documented shapes, fictional values -----------------------------------


def listed(workspace_id: str, name: str) -> dict[str, Any]:
    """One row of "List Lakehouses"."""
    return {
        "id": lake_id(name),
        "type": "Lakehouse",
        "displayName": name,
        "description": "A fictional lakehouse.",
        "workspaceId": workspace_id,
    }


def lakehouse(workspace_id: str, name: str, status: str) -> dict[str, Any]:
    """The answer of "Get Lakehouse"."""
    return {
        **listed(workspace_id, name),
        "properties": {
            "oneLakeTablesPath": "https://onelake.example.invalid/a/b/Tables",
            "oneLakeFilesPath": "https://onelake.example.invalid/a/b/Files",
            "sqlEndpointProperties": {
                "connectionString": "aaaa.datawarehouse.example.invalid",
                "id": ENDPOINT_ID,
                "provisioningStatus": status,
            },
        },
    }


def table(name: str, status: str, code: str | None = None) -> dict[str, Any]:
    """One row of the result of "Refresh Sql Endpoint Metadata"."""
    row = {
        "tableName": name,
        "startDateTime": "2026-10-14T10:31:22.2708973Z",
        "endDateTime": "2026-10-14T10:36:54.9651741Z",
        "status": status,
        "lastSuccessfulSyncDateTime": "2026-10-14T10:36:54.9651741Z",
    }
    if code:
        row["error"] = {"errorCode": code, "message": "A fictional message."}
    return row


TABLES_OK = {"value": [table("Orders", "Success"), table("Daily", "NotRun")]}


def state(status: str, code: str | None = None) -> dict[str, Any]:
    """The answer of "Get Operation State"."""
    body: dict[str, Any] = {
        "status": status,
        "createdTimeUtc": "2026-10-14T10:31:18.477Z",
        "lastUpdatedTimeUtc": "2026-10-14T10:36:10.532Z",
        "percentComplete": 100 if status == "Succeeded" else 25,
    }
    if code:
        body["error"] = {"errorCode": code, "message": "A fictional message."}
    return body


# -- the fake tenant --------------------------------------------------------


class Throttled(Exception):
    """A read the tenant throttled, with its `Retry-After`, as the reader's
    `ThrottledError` carries it."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("throttled")
        self.retry_after = retry_after


@dataclass
class FakeLake:
    """Lakehouses by workspace id, the answer to the POST, the operation
    states in order (the last one repeats) and the operation result."""

    lakehouses: dict[str, list[str]] = field(
        default_factory=lambda: {DEV_ID: ["Sales_LH"]}
    )
    endpoint: str = "Success"
    answer: int = 202
    headers: dict[str, str] = field(
        default_factory=lambda: {
            "Location": f"https://tenant.invalid/v1/operations/{OPERATION_ID}",
            "x-ms-operation-id": OPERATION_ID,
        }
    )
    states: list[Any] = field(default_factory=lambda: [state("Succeeded")])
    result: dict[str, Any] = field(default_factory=lambda: TABLES_OK)
    #: The JSON body of the answer to the POST, with a JSON content type.
    body: Any = None
    #: A next page on the lakehouse list.
    paged: bool = False
    #: Each read spends one call of the budget, as the real reader does.
    spend: bool = False
    #: The `Retry-After` of each throttled operation read, in order.
    throttles: list[float] = field(default_factory=list)
    #: A read of a path that starts with this raises.
    broken: str = ""
    reads: list[str] = field(default_factory=list)
    posts: list[str] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(f"{request.method} {request.url.path}")
        if self.body is None:
            return httpx.Response(self.answer, headers=self.headers)
        return httpx.Response(self.answer, headers=self.headers, json=self.body)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if self.spend:
            budget.record("acme", datetime.now(UTC))
        if self.broken and path.startswith(self.broken):
            raise RuntimeError("the fake tenant is down")
        found = re.fullmatch(r"/workspaces/([^/]+)/lakehouses(?:/([^/]+))?", path)
        if found:
            workspace, item = found.groups()
            names = self.lakehouses.get(workspace, [])
            if item is None:
                page = {"value": [listed(workspace, name) for name in names]}
                return {**page, "continuationToken": "a"} if self.paged else page
            (name,) = [name for name in names if lake_id(name) == item]
            return lakehouse(workspace, name, self.endpoint)
        if path == f"/operations/{OPERATION_ID}":
            if self.throttles:
                raise Throttled(self.throttles.pop(0))
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if path == f"/operations/{OPERATION_ID}/result":
            return self.result
        raise AssertionError(f"an unplanned read: {path}")

    def open(self, profile: Profile) -> cli_gate.Session:
        self.opened.append(profile.name)
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid/v1",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


@pytest.fixture
def lake(monkeypatch: pytest.MonkeyPatch) -> FakeLake:
    fake = FakeLake()
    monkeypatch.setattr(cli_gate, "open_session", fake.open)
    return fake


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits between two polls, recorded: nothing sleeps."""
    seen: list[float] = []
    monkeypatch.setattr(sql_sync, "_wait", seen.append)
    return seen


def hash_for(fake: FakeLake, profile: Profile, workspace: str, name: str) -> str:
    """The plan hash a person would have seen. The reads of that plan are
    not counted."""
    plan = gate.make_plan(
        sql_sync.SqlSync(name), gate.Target(profile, workspace), fake.read
    )
    fake.reads.clear()
    return gate.issue_hash(plan)


def sync(*args: str):
    return runner.invoke(app, ["--json", "sql-sync", *args])


ENDPOINT_PATH = f"/workspaces/{DEV_ID}/sqlEndpoints/{ENDPOINT_ID}/refreshMetadata"


# -- the plan ---------------------------------------------------------------


def test_the_plan_reads_the_lakehouse_and_names_it() -> None:
    """GET only: the list, then the lakehouse. One POST with no body, under
    the workspace. A missing name, an endpoint not ready, a list with more
    pages or a read that fails is refused before any confirm."""
    target = gate.Target(make_profile(), "dev")
    fake = FakeLake()
    plan = gate.make_plan(sql_sync.SqlSync("Sales_LH"), target, fake.read)
    assert fake.reads == [
        f"/workspaces/{DEV_ID}/lakehouses",
        f"/workspaces/{DEV_ID}/lakehouses/{lake_id('Sales_LH')}",
    ]
    assert plan.operation == "lakehouse.sql-sync"
    assert plan.params == {"lakehouse": "Sales_LH"}
    assert plan.draft.does == (
        "sync the SQL endpoint of lakehouse Sales_LH with its tables"
    )
    assert plan.changes == (
        gate.Change(
            "SQL endpoint of Sales_LH",
            "unknown",
            "the SQL endpoint reads the lakehouse tables again",
        ),
    )
    assert plan.draft.requests == (gate.WriteRequest("POST", ENDPOINT_PATH),)
    assert not plan.noop
    rows = [
        # (the fake, the lakehouse, the refusal)
        (FakeLake(), "Nope_LH", "acme/dev has no lakehouse named 'Nope_LH'"),
        (FakeLake(), "sales_lh", "has no lakehouse named"),
        (FakeLake(endpoint="InProgress"), "Sales_LH", "is not ready (InProgress)"),
        (FakeLake(endpoint="Failed"), "Sales_LH", "is not ready (Failed)"),
        (FakeLake(broken="/workspaces"), "Sales_LH",
         "the lakehouses of acme/dev could not be read (RuntimeError)"),
        # A next page: refused, also when the name is on page one.
        (FakeLake(paged=True), "Sales_LH",
         "the lakehouse list of acme/dev was cut after its first page"),
        (FakeLake(paged=True), "Nope_LH", "was cut after its first page"),
    ]  # fmt: skip
    for fake, name, refusal in rows:
        with pytest.raises(gate.GateRefused, match=re.escape(refusal)) as refused:
            gate.make_plan(sql_sync.SqlSync(name), target, fake.read)
        assert refused.value.reason == "lakehouse", refusal
        assert refused.value.message.endswith("— nothing was sent."), refusal
    uri = {"value": [], "continuationUri": "https://tenant.invalid/next"}
    with pytest.raises(gate.GateRefused, match="was cut after its first page"):
        gate.make_plan(sql_sync.SqlSync("Sales_LH"), target, lambda path: uri)


def test_the_operation_id_comes_from_the_header_or_the_location() -> None:
    rows = [
        # (status, location, operation id header, the id)
        (202, None, OPERATION_ID, OPERATION_ID),
        (202, f"https://tenant.invalid/v1/operations/{OPERATION_ID}", None,
         OPERATION_ID),
        (202, f"https://tenant.invalid/operations/{OPERATION_ID}/result", None,
         OPERATION_ID),
        (202, "https://tenant.invalid/v1/operations/", None, None),
        (202, None, "../workspaces/x", None),
        (202, None, "op-1", None),
        (202, None, OPERATION_ID + "\n", None),
        (202, None, OPERATION_ID + "/result", None),
        (202, None, f"{OPERATION_ID[:-1]}g", None),
        (202, None, None, None),
    ]  # fmt: skip
    for status, location, header, want in rows:
        sent = gate.Sent(status, location, header)
        assert sql_sync.operation_of(sent) == want, (location, header)


# -- the whole command ------------------------------------------------------


def test_a_sync_goes_through_the_gate_and_waits_for_the_operation(
    lake: FakeLake, waits: list[float]
) -> None:
    """No hash: the plan and a hash, nothing sent. With the hash: one POST,
    then a wait on the operation until it ends, and a journal row `done`."""
    lake.states = [state("NotStarted"), state("Running"), state("Succeeded")]
    profile = save(make_profile())
    planned = sync("acme/dev/Sales_LH")
    assert planned.exit_code == 2, planned.output
    body = json.loads(planned.stdout)
    assert (body["status"], body["unanswered"]) == ("planned", ["confirm"])
    assert body["changes"] == [
        {
            "what": "SQL endpoint of Sales_LH",
            "before": "unknown",
            "after": "the SQL endpoint reads the lakehouse tables again",
        }
    ]
    assert lake.posts == [] and journal() == []
    # `--plan` (#87): the same plan, exit 0, and nothing sent.
    only = sync("acme/dev/Sales_LH", "--plan")
    assert only.exit_code == 0, only.output
    assert json.loads(only.stdout)["status"] == "planned"
    assert lake.posts == [] and journal() == []
    lake.reads.clear()
    done = sync("acme/dev/Sales_LH", "--plan-hash", body["plan_hash"])
    assert done.exit_code == 0, done.output
    assert json.loads(done.stdout)["status"] == "done"
    assert lake.posts == [f"POST /v1{ENDPOINT_PATH}"]
    assert lake.reads[-4:] == [f"/operations/{OPERATION_ID}"] * 3 + [
        f"/operations/{OPERATION_ID}/result"
    ]
    assert waits == [sql_sync.POLL_INTERVAL] * 2
    (row,) = journal()
    assert (row["status"], row["operation"], row["path"]) == (
        "done", "lakehouse.sql-sync", ENDPOINT_PATH
    )
    assert row["old_value"] == '{"SQL endpoint of Sales_LH": "unknown"}'
    assert profile.writes_on("dev")


def test_a_failed_sync_exits_2_and_names_the_journal_row(
    lake: FakeLake, waits: list[float]
) -> None:
    """The operation did not reach `Succeeded`, it did not end in time, a
    table failed (one line each), or the tenant named no operation. A `200`
    ended in the call: its body holds the table results. Tenant text in a
    line is redacted before stderr, `--json` and the journal."""
    never = [state("Running")]
    failed_tables = {
        "value": [
            table("Orders", "Failure", "DeltaTableNotFound"),
            table("Daily", "Success"),
            table("Items", "Failure"),
        ]
    }
    leaky = {
        "value": [
            table("Orders https://leak.example.invalid/t", "Failure",
                  "Denied for someone@example.invalid"),
        ]
    }  # fmt: skip
    no_headers: dict[str, str] = {}
    rows = [
        # (the fake's overrides, exit, the detail)
        ({"states": [state("Failed", "SqlEndpointBusy")]}, 2,
         "operation Succeeded (it ended Failed, SqlEndpointBusy)"),
        ({"states": [state("Failed", "Busy on sql.leak.example.invalid")]}, 2,
         "operation Succeeded (it ended Failed, Busy on [host])"),
        ({"states": [state("Undefined")]}, 2,
         "operation Succeeded (it ended Undefined)"),
        ({"states": ["not a state"]}, 2,
         "operation Succeeded (it gave no state)"),
        ({"states": never}, 2,
         "the end of the operation (still running after 17 minutes)"),
        ({"result": failed_tables}, 2,
         "table Orders did not sync (DeltaTableNotFound), "
         "table Items did not sync (no error code)"),
        ({"result": leaky}, 2,
         "table Orders [url] did not sync (Denied for [email])"),
        ({"headers": no_headers}, 2,
         "an operation to wait on (the tenant named none)"),
        # A `200`: the table results are its body.
        ({"answer": 200, "headers": no_headers, "body": TABLES_OK}, 0, ""),
        ({"answer": 200, "headers": no_headers, "body": failed_tables}, 2,
         "table Orders did not sync (DeltaTableNotFound), "
         "table Items did not sync (no error code)"),
        ({"answer": 200, "headers": no_headers}, 2,
         "the table results (the answer held none)"),
        ({"answer": 201, "headers": no_headers}, 2,
         "an answer of 200 or 202 (it was 201)"),
    ]  # fmt: skip
    profile = save(make_profile())
    for overrides, code, detail in rows:
        for key, value in {**FakeLake().__dict__, **overrides}.items():
            if key not in {"reads", "posts", "opened"}:
                setattr(lake, key, value)
        plan_hash = hash_for(lake, profile, "dev", "Sales_LH")
        result = sync("acme/dev/Sales_LH", "--plan-hash", plan_hash)
        assert result.exit_code == code, (detail, result.output)
        row = journal()[-1]
        if code == 0:
            assert row["status"] == "done"
            continue
        assert (row["status"], row["detail"]) == (
            "sent", f"the verify did not see: {detail}"
        )
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["write"]
        assert f"journal row {row['id']} keeps the old value" in body["error"]
        assert detail in result.stderr
        seen = result.stdout + result.stderr + row["detail"]
        assert "leak." not in seen and "someone@" not in seen, detail
    assert waits == [sql_sync.POLL_INTERVAL] * (sql_sync.POLL_ATTEMPTS - 1)


def spend(calls: int) -> None:
    """`calls` calls of `acme`, spent now: the ledger the reads write."""
    for _ in range(calls):
        budget.record("acme", datetime.now(UTC))


def test_the_wait_honours_retry_after_and_the_budget(
    lake: FakeLake, waits: list[float]
) -> None:
    """A throttled poll waits the tenant's `Retry-After`, capped by `poll`.
    The plan needs `NEEDED` calls above the reserve, or nothing is sent. A
    budget that runs out during the wait ends it with an unmet `budget` line,
    and nothing is sent again."""
    profile = save(make_profile())
    interval, cap = sql_sync.POLL_INTERVAL, gate.POLL_MAX_INTERVAL
    lake.throttles = [25.0, 3600.0, 1.0]
    plan_hash = hash_for(lake, profile, "dev", "Sales_LH")
    assert sync("acme/dev/Sales_LH", "--plan-hash", plan_hash).exit_code == 0
    assert waits == [25.0 - interval, interval, cap - interval, interval, interval]

    # 180 calls an hour, 10 kept: 155 spent leaves 15 above the reserve.
    lake.posts = []
    for spent, code, reason in [(156, 2, "budget"), (155, 2, "confirm")]:
        budget.clear("acme")
        spend(spent)
        result = sync("acme/dev/Sales_LH")
        assert result.exit_code == code, result.output
        assert json.loads(result.stdout)["unanswered"] == [reason], spent
        if reason == "budget":
            assert (
                "the call budget of acme has 14 calls left above its reserve, "
                "and a sync needs 15 — nothing was sent."
            ) in result.stderr
    assert lake.posts == []

    # The reads spend: the plan twice (4), then the polls run the budget out.
    budget.clear("acme")
    lake.reads, lake.posts, lake.spend = [], [], True
    lake.states = [state("Running")]
    plan_hash = hash_for(lake, profile, "dev", "Sales_LH")
    budget.clear("acme")
    spend(150)
    result = sync("acme/dev/Sales_LH", "--plan-hash", plan_hash)
    assert result.exit_code == 2, result.output
    assert journal()[-1]["detail"] == (
        "the verify did not see: the end of the operation (the call budget ran "
        "out during the wait: budget spent, nothing was sent again)"
    )
    assert len(lake.posts) == 1
    assert f"/operations/{OPERATION_ID}/result" not in lake.reads
    assert budget.spent_since("acme", datetime(2026, 1, 1, tzinfo=UTC)) == 169


def test_the_send_step_keeps_a_small_json_body_of_a_2xx_and_no_header() -> None:
    big = {"value": ["a" * (gate.SENT_BODY_MAX + 1)]}
    rows = [
        # (status, content type, body, the body kept)
        (200, "application/json", TABLES_OK, TABLES_OK),
        (200, "application/json; charset=utf-8", TABLES_OK, TABLES_OK),
        (200, "text/plain", TABLES_OK, None),
        (200, "application/json", big, None),
        (202, "application/json", {"a": 1}, {"a": 1}),
        (500, "application/json", {"a": 1}, None),
    ]
    request = gate.WriteRequest("POST", ENDPOINT_PATH)
    for status, kind, body, want in rows:

        def answer(
            _: httpx.Request, status: int = status, kind: str = kind, body: Any = body
        ) -> httpx.Response:
            headers = {"content-type": kind, "x-secret-header": "a"}
            return httpx.Response(status, headers=headers, content=json.dumps(body))

        http = httpx.Client(
            transport=httpx.MockTransport(answer),
            base_url="https://tenant.invalid/v1",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        sent = send_step.send_write(
            http, request, workspace_id=DEV_ID, tenant_id=gate.PLACEHOLDER_TENANT
        )
        assert sent == gate.Sent(status, None, None, want), (status, kind)
    garbled = httpx.Response(200, headers={"content-type": "application/json"},
                             content=b"{not json")  # fmt: skip
    assert send_step._kept_body(garbled) is None


def test_the_gate_refuses_before_any_read(lake: FakeLake) -> None:
    """A refused tenant, a read-only client or writes off: no session, no
    read, no send, with or without a workspace in the scope."""
    rows = [
        # (profile overrides, the refusal)
        ({"tenant_id": "11111111-2222-3333-4444-555555555555"}, "tenant"),
        ({"read_only": True}, "read-only"),
        ({"writes": {}}, "writes-off"),
    ]
    for overrides, reason in rows:
        save(make_profile(**overrides))
        for scope in ("acme/Sales_LH", "acme/dev/Sales_LH"):
            result = sync(scope)
            assert result.exit_code == 2, (scope, result.output)
            assert json.loads(result.stdout)["unanswered"] == [reason], scope
    assert (lake.opened, lake.reads, lake.posts) == ([], [], [])
    assert journal() == []


def test_a_name_is_found_in_one_workspace_with_writes_on(lake: FakeLake) -> None:
    """The workspaces with writes on are read. A name in two exits 2 and
    names both; a name in none exits 2 and names where it looked. One
    linked workspace is read by the plan alone."""
    both = {DEV_ID: ["Sales_LH", "Twin_LH"], PROD_ID: ["Twin_LH", "Other_LH"]}
    dev_only = {"writes": {"dev": DEV_ID}}
    rows = [
        # (lakehouses, profile overrides, scope, exit, unanswered, the
        # workspace planned or the words of the error)
        (both, {}, "acme/Other_LH", 2, "confirm", "prod"),
        (both, {}, "acme/Twin_LH", 2, "lakehouse",
         "'Twin_LH' is a lakehouse in more than one workspace of acme: dev, prod "
         "— name one: `fs sql-sync acme/<workspace>/Twin_LH`."),
        (both, {}, "acme/Nope_LH", 2, "lakehouse",
         "no workspace of acme with writes on holds a lakehouse named "
         "'Nope_LH' — looked in dev, prod."),
        # Writes are off in prod: it is not read, and not a match.
        (both, dev_only, "acme/Twin_LH", 2, "confirm", "dev"),
        (both, dev_only, "acme/Other_LH", 2, "lakehouse", "looked in dev."),
        (both, {"workspace_map": {"dev": DEV_ID}}, "acme/Sales_LH", 2, "confirm",
         "dev"),
        (both, {}, "acme/prod/Twin_LH", 2, "confirm", "prod"),
        ({DEV_ID: ["Sales_LH"]}, {"workspace_map": {}}, "acme/Sales_LH", 2,
         "workspace", "acme links no workspace."),
        (both, {}, "acme", 2, "scope", "expected <client>/<lakehouse>"),
        (both, {}, "acme//Sales_LH", 2, "scope", "invalid scope"),
        (both, {}, "acme/a/b/c", 2, "scope", "invalid scope"),
        (both, {}, "nobody/Sales_LH", 2, "profile", "nobody"),
    ]  # fmt: skip
    for lakehouses, overrides, scope, code, reason, words in rows:
        lake.lakehouses, lake.reads = lakehouses, []
        save(make_profile(**overrides))
        result = sync(scope)
        assert result.exit_code == code, (scope, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], (scope, body)
        if reason == "confirm":
            assert body["workspace"] == words, (scope, body)
        else:
            assert words in body["error"], (scope, body)
        if overrides.get("workspace_map") == {"dev": DEV_ID}:
            # The plan's two reads, and no search before them.
            assert len(lake.reads) == 2, lake.reads
    # A list with a next page decides nothing, also on a match on page one.
    save(make_profile())
    lake.lakehouses, lake.paged = both, True
    for scope in ("acme/Sales_LH", "acme/Nope_LH"):
        result = sync(scope)
        assert result.exit_code == 2, result.output
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["lakehouse"]
        assert body["error"] == (
            "the lakehouse list of acme/dev was cut after its first page — "
            "fs decides on no part of a list."
        )
    assert lake.posts == [] and journal() == []


# -- the Radar row ----------------------------------------------------------


def test_the_radar_row_finds_the_lakehouse_of_a_direct_lake_model() -> None:
    """No read gives a model's source yet: `None` is the answer for every
    model today."""
    source = sql_sync.ModelSource
    full = {"item_type": "Lakehouse", "workspace_id": DEV_ID,
            "item_id": lake_id("Sales_LH"), "name": "Sales_LH"}  # fmt: skip
    rows = [
        (None, None),
        (source("directLake", **full),
         sql_sync.Lakehouse(DEV_ID, lake_id("Sales_LH"), "Sales_LH")),
        (source("Direct Lake", **full),
         sql_sync.Lakehouse(DEV_ID, lake_id("Sales_LH"), "Sales_LH")),
        (source("import", **full), None),
        (source("directLake", **{**full, "item_type": "Warehouse"}), None),
        (source("directLake", **{**full, "item_id": None}), None),
        (source("directLake"), None),
    ]  # fmt: skip
    for given, want in rows:
        assert sql_sync.lakehouse_to_sync(given) == want, given


@pytest.mark.parametrize("bad", ["abc?x=1", "abc/../x", "abc#frag"])
def test_an_id_with_a_path_character_is_escaped_and_never_sent(bad: str) -> None:
    """An id from the tenant goes into the path as one escaped segment, and
    the send refuses a path with an escape: the path sent is the path planned."""
    from fabricsensei.fabric import send as send_step

    def read(path: str) -> Any:
        if path.endswith("/lakehouses"):
            return {"value": [{**listed(DEV_ID, "Sales_LH"), "id": bad}]}
        body = lakehouse(DEV_ID, "Sales_LH", "Success")
        body["properties"]["sqlEndpointProperties"]["id"] = bad
        return body

    plan = gate.make_plan(
        sql_sync.SqlSync("Sales_LH"), gate.Target(make_profile(), "dev"), read
    )
    (request,) = plan.draft.requests
    assert bad not in request.path
    assert not send_step._path_is_bound(request.path, DEV_ID)
    assert sql_sync.lakehouses_path(bad).count("/") == 3
