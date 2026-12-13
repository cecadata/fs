"""The first writes (#76, #147): refresh a model, run an item, cancel a run.

Every write runs the whole gate of #145 on a fake tenant: the real send step
of `fabric/send.py`, behind an `httpx.MockTransport`, reached through the
session factory of `cli/gate.py`. The tenant answers in the documented shapes
of `fixtures/rest_recorded/write_answers.json` (marked: not recorded). The
item lists are the recorded transport of `conftest.estate_client`. Nothing
here sends a request, and no wait sleeps: `time.sleep` is replaced.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate, writes
from fabricsensei.core.contract import SCHEMA_VERSION
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.writes.refresh import RefreshModel
from fabricsensei.core.writes.run import RunItem
from fabricsensei.fabric.client import ThrottledError
from test_gate import REAL_LOOKING, journal, token_for

runner = CliRunner()

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
MODEL_ID = "aaaaaaaa-aaaa-aaaa-aaaa-000000000001"
#: The run the tenant holds before the write.
OLD = "aaaa0000-0000-0000-0000-000000000000"
#: A run that is going when the command starts.
RUNNING = "cccc0001-0000-0000-0000-000000000000"
ANSWERS = load_rest_fixture("write_answers")

RUN_ITEMS = {
    # (name, type) → the job type the documented API names it by
    ("Nightly Load", "Notebook"): "RunNotebook",
    ("Copy Orders", "DataPipeline"): "Pipeline",
    ("Clean Data", "Dataflow"): "Execute",
    ("Spark Batch", "SparkJobDefinition"): "sparkjob",
    ("Mirror Copy", "CopyJob"): "Execute",
}
ITEMS = [
    {"id": MODEL_ID, "displayName": "Sales", "type": "SemanticModel"},
    *(
        {"id": f"aaaaaaaa-aaaa-aaaa-aaaa-00000000001{n}", "displayName": name,
         "type": kind}
        for n, (name, kind) in enumerate(RUN_ITEMS)
    ),
]  # fmt: skip


def item_id(name: str) -> str:
    return next(row["id"] for row in ITEMS if row["displayName"] == name)


def fill(value: Any, **names: str) -> Any:
    """A documented shape with its `{placeholders}` filled."""
    text = json.dumps(value)
    for key, word in names.items():
        text = text.replace("{" + key + "}", word)
    return json.loads(text)


def ended_row(run_id: str, status: str = "Completed") -> dict[str, Any]:
    return {
        "requestId": run_id, "id": run_id, "refreshType": "Scheduled",
        "startTime": "2026-10-13T02:00:00Z", "endTime": "2026-10-13T02:05:00Z",
        "startTimeUtc": "2026-10-13T02:00:00Z", "endTimeUtc": "2026-10-13T02:05:00Z",
        "status": status,
    }  # fmt: skip


def running_rows() -> tuple[list[dict], list[dict]]:
    """A refresh history and a job history whose newest run is going."""
    refresh = fill(ANSWERS["refresh_row"], id=RUNNING)
    job = fill(ANSWERS["job_row"], id=RUNNING, item="x", job_type="RunNotebook")
    return [refresh, ended_row(OLD)], [job, ended_row(OLD)]


@dataclass
class Tenant:
    """One workspace with one model and its run items. A send changes it as
    the documented answers say; `then` is the status of the newest run at
    each history read after a send (the last one stays)."""

    capacity: bool = True
    refreshes: list[dict] = field(default_factory=lambda: [ended_row(OLD)])
    jobs: list[dict] = field(default_factory=lambda: [ended_row(OLD)])
    then: list[str] = field(default_factory=lambda: ["Completed"])
    sent: list[tuple[str, str, bytes]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    #: How many history reads after a send the tenant throttles, with a
    #: `Retry-After` of 30 s.
    throttles: int = 0
    #: The end time the newest run gets after a send, when it is set.
    ended: str | None = None

    def _advance(self, rows: list[dict]) -> list[dict]:
        if self.sent and self.throttles:
            self.throttles -= 1
            raise ThrottledError(
                "GET refreshes stayed throttled", status_code=429, retry_after=30
            )
        if self.sent and rows:
            rows[0]["status"] = self.then.pop(0) if len(self.then) > 1 else self.then[0]
            if self.ended is not None:
                rows[0]["endTimeUtc"] = rows[0]["endTime"] = self.ended
        return copy.deepcopy(rows)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if path.startswith("/v1.0/myorg/") and "/refreshes?" in path:
            return {"value": self._advance(self.refreshes)}
        if path.endswith("/jobs/instances"):
            return {"value": self._advance(self.jobs)}
        if path == f"/workspaces/{DEV_ID}" or path == f"/workspaces/{PROD_ID}":
            name = "workspace_on_capacity" if self.capacity else "workspace_pro"
            return fill(ANSWERS[name], workspace=path.rsplit("/", 1)[1])
        raise AssertionError(f"the fake tenant has no answer for {path}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.sent.append((request.method, path, request.content))
        if request.method == "DELETE":
            answer = ANSWERS["refresh_cancelled"]
        elif path.endswith("/refreshes"):
            name = "refresh_accepted" if self.capacity else "refresh_accepted_pro"
            answer = ANSWERS[name]
            new = answer["headers"]["x-ms-request-id"]
            self.refreshes.insert(0, fill(ANSWERS["refresh_row"], id=new))
        elif path.endswith("/cancel"):
            answer = ANSWERS["job_cancel_accepted"]
        else:
            answer = ANSWERS["job_accepted"]
            new = answer["headers"]["Location"].rsplit("/", 1)[1]
            row = fill(ANSWERS["job_row"], id=new, item="x", job_type="x")
            self.jobs.insert(0, row)
        headers = fill(answer["headers"], workspace="x", model="x", item="x")
        return httpx.Response(answer["status"], headers=headers)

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
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": "operator@example.invalid",
        "workspace_map": {"dev": DEV_ID, "prod": PROD_ID},
        "writes": {"dev": DEV_ID, "prod": PROD_ID},
        "stage": {DEV_ID: "dev"},
        "read_only": False,
        "writes_allowed_tenant": gate.PLACEHOLDER_TENANT,
    }
    return Profile(**{**fields, **overrides})


@dataclass
class Bench:
    tenant: Tenant
    rest: Any
    slept: list[float]

    def fs(
        self,
        *args: str,
        items: int = 1,
        lead: tuple[str, ...] = ("--json",),
        rows: list[dict] | None = None,
    ):
        for _ in range(items):
            self.rest.queue(200, body={"value": copy.deepcopy(rows or ITEMS)})
        return runner.invoke(app, [*lead, *args], env={"COLUMNS": "200"})

    def write(self, *args: str):
        """Plan (exit 2 with a hash), then run that plan."""
        planned = self.fs(*args)
        assert planned.exit_code == 2, planned.output
        body = json.loads(planned.stdout)
        assert self.tenant.sent == [], args
        # `--plan` (#87): the same plan, exit 0, and nothing sent.
        only = self.fs(*args, "--plan")
        assert only.exit_code == 0, only.output
        assert json.loads(only.stdout)["changes"] == body["changes"], args
        assert self.tenant.sent == [], args
        done = self.fs(*args, "--plan-hash", body["plan_hash"])
        return body, done


@pytest.fixture
def bench(
    config_home: Any, estate_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Bench:
    config_home.mkdir(parents=True, exist_ok=True)
    store = ProfileStore()
    store.profiles["acme"] = make_profile()
    store.save()
    tenant = Tenant()
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    made = Bench(tenant, estate_client, slept)
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


def save(**overrides: Any) -> None:
    store = ProfileStore.load()
    store.profiles["acme"] = make_profile(**overrides)
    store.save()


# -- refresh ---------------------------------------------------------------


def test_refresh_run_plans_sends_one_post_and_verifies_through_the_gate(
    bench: Bench,
) -> None:
    """Before: the last refresh. After: a refresh starts. A Pro workspace
    gets the plain body and the warning row; a capacity the enhanced body.
    Without `--wait` the postcondition is the new refresh in the history, not
    failed at once; with `--wait` it is a refresh that ended `Completed`, on
    a poll that reads every 60 s for an hour at most (ADR 0004 §6). A read
    the tenant throttles waits its `Retry-After` and reads again."""
    group = f"/v1.0/myorg/groups/{DEV_ID}/datasets/{MODEL_ID}/refreshes"
    still = ["Unknown"]
    full = b'{"type":"Full"}'
    rows = [
        # (capacity, --wait, then, throttles, exit, body, warnings, journal
        #  detail, waits)
        (True, False, ["Unknown"], 0, 0, full, [], "", []),
        (False, False, ["Unknown"], 0, 0, b'{"notifyOption":"NoNotification"}',
         ["Pro workspace: 8 refreshes a day"], "", []),
        (True, False, ["Failed"], 0, 2, full, [],
         "the verify did not see: the refresh started (it ended Failed)", []),
        (True, False, ["Unknown"], 1, 0, full, [], "", [30.0, 5.0]),
        (True, True, ["Unknown", "Completed"], 0, 0, full, [], "", [60.0]),
        (True, True, ["Failed"], 0, 2, full, [],
         "the verify did not see: the refresh completed (it ended Failed)", []),
        (True, True, still, 0, 2, full, [],
         "the verify did not see: the refresh ended within an hour",
         [60.0] * 59),
    ]  # fmt: skip
    for capacity, wait, then, throttles, code, body, warnings, detail, waits in rows:
        bench.tenant = Tenant(capacity=capacity, then=list(then), throttles=throttles)
        bench.slept.clear()
        flags = ("--wait",) if wait else ()
        line = ("refresh", "run", "acme/Sales", "--workspace", "dev", *flags)
        plan, done = bench.write(*line)
        assert (plan["does"], plan["warnings"], plan["stage"]) == (
            "start a refresh of Sales", warnings, "dev"
        ), capacity
        assert plan["changes"] == [{
            "what": "refresh", "before": "Completed · 2026-10-13 02:00 UTC",
            "after": "a refresh starts",
        }]  # fmt: skip
        assert done.exit_code == code, (capacity, wait, then, done.output)
        assert bench.tenant.sent == [("POST", group, body)], capacity
        row = journal()[-1]
        assert (row["operation"], row["method"], row["path"]) == (
            "model.refresh", "POST", group
        )
        status = "done" if code == 0 else "sent"
        assert (row["detail"], row["status"]) == (detail, status)
        assert bench.slept == waits, (capacity, wait, then)
    # The printed plan shows the warning row of a Pro workspace.
    bench.tenant = Tenant(capacity=False)
    printed = bench.fs("refresh", "run", "acme/Sales", "--workspace", "dev", lead=())
    assert printed.exit_code == 2
    assert (
        "plan · model.refresh · acme/dev · stage dev\n"
        "  start a refresh of Sales\n"
        "  ⚠ Pro workspace: 8 refreshes a day\n"
        "  refresh: Completed · 2026-10-13 02:00 UTC → a refresh starts\n"
    ) in printed.stdout
    # A refresh that is going: the hint keeps the flags that found the model.
    bench.tenant = Tenant(refreshes=running_rows()[0])
    busy = bench.fs("refresh", "run", "acme/Sales", "--workspace", "dev")
    assert busy.exit_code == 2
    assert json.loads(busy.stdout)["unanswered"] == ["running"]
    assert "`fs cancel acme/Sales --workspace dev`." in json.loads(busy.stdout)["error"]


#: A last run status that holds what no plan may show: (the status, what
#: must not appear). Fictional values.
HOSTILE_STATUSES = [
    ("Failed mail ops@acme.example now", "ops@acme.example"),
    ("Failed https://evil.invalid/x?sig=abc", "evil.invalid"),
    ("Failed Bearer eyJhbGciOi.payload.sig", "eyJhbGciOi"),
    ("Password=hunter2;Server=db1", "hunter2"),
]


def test_a_hostile_last_run_status_is_cut_in_the_plan_json_and_journal(
    bench: Bench,
) -> None:
    """The v0.7 audit, F3: the `before` of a refresh or a run is the last
    run's status, tenant text. It goes through `status_word` (`core.redact`),
    so the printed plan, `--json` and the journal never hold an email, a
    URL, a bearer value or a connection string secret. A revert of
    `last_run_words` to the raw status shows each of them."""
    commands = [
        (("refresh", "run", "acme/Sales"), "refreshes"),
        (("run", "acme/Nightly Load"), "jobs"),
    ]
    for status, secret in HOSTILE_STATUSES:
        for args, history in commands:
            bench.tenant = Tenant(**{history: [ended_row(OLD, status)]})
            line = (*args, "--workspace", "dev")
            printed = bench.fs(*line, lead=())
            plan, done = bench.write(*line)
            assert done.exit_code == 0, (status, done.output)
            assert plan["changes"][0]["before"].endswith(" · 2026-10-13 02:00 UTC")
            seen = [
                printed.stdout,
                json.dumps(plan),
                done.stdout,
                json.dumps(journal()[-1]),
            ]
            for text in seen:
                assert secret not in text, (status, args)


def test_a_run_that_is_going_refuses_the_start_or_waits_on_the_clock_it_is_given(
) -> None:
    """Without `--wait`: exit 2 at plan time, nothing sent. With `--wait`:
    read again after a growing, bounded wait, on an injected clock."""
    target = gate.Target(make_profile(), "dev")
    rows = [
        # (write type, --wait, reads that stay running, waits, the refusal)
        ("refresh", False, 99, [], "a refresh of Sales is running — nothing was "
         "sent. Add --wait to start one after it, or stop it with "
         "`fs cancel acme/Sales`."),
        ("run", True, 2, [5, 10], ""),
        ("refresh", True, 99, list(writes.COLLISION_WAITS),
         "a refresh of Sales is still running after 7 minutes — nothing was sent."),
    ]  # fmt: skip
    for kind, wait, busy, waits, refusal in rows:
        refreshes, jobs = running_rows()
        reads = {"count": 0}

        def read(path: str, refreshes=refreshes, jobs=jobs, busy=busy, reads=reads):
            if path.startswith("/workspaces/") and path.count("/") == 2:
                return {"id": DEV_ID, "capacityId": "c"}
            reads["count"] += 1
            history = refreshes if "/refreshes" in path else jobs
            if reads["count"] > busy:
                history[0]["status"] = "Completed"
            return {"value": copy.deepcopy(history)}

        slept: list[float] = []
        write: Any = (
            RefreshModel(MODEL_ID, "Sales", "acme/Sales", wait=wait, sleep=slept.append)
            if kind == "refresh"
            else RunItem(item_id("Nightly Load"), "Nightly Load", "Notebook",
                         "acme/Nightly Load", wait=wait, sleep=slept.append)
        )  # fmt: skip
        if refusal:
            with pytest.raises(gate.GateRefused) as refused:
                gate.make_plan(write, target, read)
            assert (refused.value.reason, refused.value.message) == (
                writes.REFUSED_RUNNING, refusal
            )
        else:
            plan = gate.make_plan(write, target, read)
            assert plan.changes[0].before == "Completed · 2026-10-14 09:15 UTC"
        assert slept == waits, (kind, wait)


def test_run_now_starts_each_run_item_by_its_documented_job_type(bench: Bench) -> None:
    """The first status read waits the `Retry-After` of the answer (60 s in
    the documented shape). A job the tenant deduped ends the verify at once:
    it started nothing, and fs does not wait an hour for it."""
    for (name, kind), job in RUN_ITEMS.items():
        bench.tenant = Tenant()
        bench.slept.clear()
        plan, done = bench.write("run", f"acme/{name}", "--workspace", "dev")
        assert done.exit_code == 0, (name, done.output)
        assert bench.slept == [60.0], name
        word = {"DataPipeline": "pipeline", "SparkJobDefinition": "spark job",
                "CopyJob": "copy job"}.get(kind, kind.lower())  # fmt: skip
        assert plan["does"] == f"start a run of {name} ({word})"
        assert plan["changes"][0]["after"] == "a run starts"
        path = f"/workspaces/{DEV_ID}/items/{item_id(name)}/jobs/{job}/instances"
        assert bench.tenant.sent == [("POST", path, b"")], name
        assert journal()[-1]["status"] == "done"
    for flags in ((), ("--wait",)):
        bench.tenant = Tenant(then=["Deduped"])
        bench.slept.clear()
        _, done = bench.write("run", "acme/Nightly Load", "--workspace", "dev", *flags)
        assert done.exit_code == 2, flags
        assert journal()[-1]["detail"] == (
            "the verify did not see: the tenant deduped the job: a run like it is "
            "already going"
        )
        assert bench.slept == [60.0], flags
    # A model is no run item, and a run item is no model.
    for args, noun in (
        (("run", "acme/Sales"), "run item"),
        (("refresh", "run", "acme/Nightly Load"), "model"),
    ):
        result = bench.fs(*args, "--workspace", "dev")
        assert result.exit_code == 2
        assert json.loads(result.stdout)["unanswered"] == ["item"]
        assert f"has no {noun} named" in json.loads(result.stdout)["error"]


# -- cancel ----------------------------------------------------------------


def test_cancel_stops_the_running_refresh_or_run_and_verifies_it_ended_cancelled(
    bench: Bench,
) -> None:
    group = f"/v1.0/myorg/groups/{DEV_ID}/datasets/{MODEL_ID}/refreshes"
    notebook = f"/workspaces/{DEV_ID}/items/{item_id('Nightly Load')}/jobs/instances"
    not_enhanced = [
        "this refresh did not start through the enhanced API — the tenant can "
        "refuse the cancel"
    ]
    rows = [
        # (name, refresh type, then, exit, the request, warnings, the detail)
        ("Sales", "ViaEnhancedApi", ["Cancelled"], 0,
         ("DELETE", f"{group}/{RUNNING}"), [], ""),
        ("Sales", "OnDemand", ["Cancelled"], 0,
         ("DELETE", f"{group}/{RUNNING}"), not_enhanced, ""),
        ("Nightly Load", "ViaEnhancedApi", ["Cancelled"], 0,
         ("POST", f"{notebook}/{RUNNING}/cancel"), [], ""),
        ("Sales", "ViaEnhancedApi", ["Completed"], 2,
         ("DELETE", f"{group}/{RUNNING}"), [],
         "the verify did not see: the refresh ended as cancelled (it ended "
         "Completed)"),
    ]  # fmt: skip
    for name, kind, then, code, request, warnings, detail in rows:
        refreshes, jobs = running_rows()
        refreshes[0]["refreshType"] = kind
        bench.tenant = Tenant(refreshes=refreshes, jobs=jobs, then=then)
        plan, done = bench.write("cancel", f"acme/{name}", "--workspace", "dev")
        assert plan["warnings"] == warnings, (name, kind)
        assert plan["changes"][0]["before"] == "running since 2026-10-14 09:15 UTC"
        assert plan["changes"][0]["after"] == "cancelled"
        assert done.exit_code == code, (name, done.output)
        assert [s[:2] for s in bench.tenant.sent] == [request], name
        assert journal()[-1]["detail"] == detail


def test_a_stopped_notebook_that_fabric_marks_completed_verifies_as_cancelled(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fabric marks a notebook job it stopped on a cancel `Completed`, not
    `Cancelled` (live, v1.0). A run item's cancel verifies on `Cancelled`, or
    on `Completed` with an end time after the cancel was sent, and says so in
    one plain line. `Completed` before the send, `Failed` and a run still
    going stay unmet. A model refresh keeps the strict rule."""
    from datetime import UTC, datetime

    from fabricsensei.fabric import send as send_step

    sent_at = datetime(2026, 10, 14, 9, 16, 4, tzinfo=UTC)
    monkeypatch.setattr(send_step, "sent_clock", lambda: sent_at)
    after, before = "2026-10-14T09:16:19.0000000", "2026-10-14T09:16:00.0000000"
    line = (
        "Fabric reports a stopped notebook as Completed: this run ended after "
        "the cancel was sent, so fs takes it as cancelled."
    )
    rows = [
        # (name, then, end time, exit, journal detail)
        ("Nightly Load", ["Completed"], after, 0, line),
        ("Nightly Load", ["Cancelled"], after, 0, ""),
        ("Nightly Load", ["Completed"], before, 2,
         "the verify did not see: the run ended as cancelled (it ended "
         "Completed before the cancel was sent)"),
        ("Nightly Load", ["Completed"], None, 2,
         "the verify did not see: the run ended as cancelled (it ended "
         "Completed before the cancel was sent)"),
        ("Nightly Load", ["Failed"], after, 2,
         "the verify did not see: the run ended as cancelled (it ended Failed)"),
        ("Nightly Load", ["InProgress"], None, 2,
         "the verify did not see: the run ended as cancelled (it is still "
         "running)"),
        ("Sales", ["Completed"], after, 2,
         "the verify did not see: the refresh ended as cancelled (it ended "
         "Completed)"),
    ]  # fmt: skip
    for name, then, ended, code, detail in rows:
        refreshes, jobs = running_rows()
        bench.tenant = Tenant(refreshes=refreshes, jobs=jobs, then=then, ended=ended)
        _, done = bench.write("cancel", f"acme/{name}", "--workspace", "dev")
        assert done.exit_code == code, (name, then, ended, done.output)
        assert journal()[-1]["detail"] == detail, (name, then, ended)
    # The text run prints the line under the done line.
    refreshes, jobs = running_rows()
    bench.tenant = Tenant(refreshes=refreshes, jobs=jobs, then=["Completed"],
                          ended=after)  # fmt: skip
    planned = bench.fs("cancel", "acme/Nightly Load", "--workspace", "dev", "--plan")
    plan_hash = json.loads(planned.stdout)["plan_hash"]
    text = bench.fs(
        "cancel", "acme/Nightly Load", "--workspace", "dev", "--plan-hash", plan_hash,
        lead=(),
    )  # fmt: skip
    assert text.exit_code == 0, text.output
    assert line in " ".join(text.stdout.split())


def test_refresh_run_and_cancel_name_the_calls_of_each_stage() -> None:
    """The budget check of each stage (`gate.calls_of`): before the plan,
    the most one plan reads (a history read, the capacity read of a refresh,
    and with `--wait` the reads of a wait on a run that is going); after it,
    the plan of the send, the send and the verify reads until the run is
    accepted (a start) or ended (a cancel). The end polls of `--wait` are
    not held: the verify stops at the reserve with `budget spent`."""
    from fabricsensei.core.writes.cancel import CancelRefresh, CancelRun

    waits = len(writes.COLLISION_WAITS)
    accept, cancel = writes.ACCEPT_ATTEMPTS, writes.CANCEL_ATTEMPTS
    nightly = item_id("Nightly Load")
    refreshes, jobs = running_rows()
    rows = [
        # (write, the tenant, calls before the plan, after it)
        (RefreshModel(dataset_id=MODEL_ID, model="Sales", scope="acme/Sales"),
         Tenant(), 2, 2 + 1 + accept),
        (RefreshModel(dataset_id=MODEL_ID, model="Sales", scope="acme/Sales",
                      wait=True), Tenant(), 2 + waits, 2 + waits + 1 + accept),
        (RunItem(item_id=nightly, item="Nightly Load", item_type="Notebook",
                 scope="acme/Nightly Load"), Tenant(), 1, 1 + 1 + accept),
        (RunItem(item_id=nightly, item="Nightly Load", item_type="Notebook",
                 scope="acme/Nightly Load", wait=True), Tenant(), 1 + waits,
         1 + waits + 1 + accept),
        (CancelRefresh(dataset_id=MODEL_ID, model="Sales"),
         Tenant(refreshes=refreshes, jobs=jobs), 1, 1 + 1 + cancel),
        (CancelRun(item_id=nightly, item="Nightly Load", item_type="Notebook"),
         Tenant(refreshes=refreshes, jobs=jobs), 1, 1 + 1 + cancel),
    ]  # fmt: skip
    target = gate.Target(make_profile(), "dev")
    for write, tenant, before, after in rows:
        assert gate.calls_of(write) == before, write
        gate.make_plan(write, target, tenant.read)
        assert gate.calls_of(write) == after, write


def test_cancel_with_nothing_running_exits_2_at_plan_time_and_sends_nothing(
    bench: Bench,
) -> None:
    for name in ("Sales", "Nightly Load"):
        for lead in (("--json",), ()):
            result = bench.fs("cancel", f"acme/{name}", "--workspace", "dev", lead=lead)
            assert result.exit_code == 2, (name, lead)
            line = f"nothing is running on {name} — nothing to cancel."
            assert f"✗ {line}" in result.stderr
            if lead:
                body = json.loads(result.stdout)
                assert body == {"error": line, "unanswered": ["nothing-running"],
                                "schema_version": SCHEMA_VERSION}  # fmt: skip
            else:
                assert "plan hash" not in result.stdout
    assert bench.tenant.sent == [] and journal() == []


# -- the target -------------------------------------------------------------


def test_the_scope_names_one_item_and_a_refused_tenant_is_never_read(
    bench: Bench,
) -> None:
    """`client/name`, in every linked workspace. Two places exit 2 and name
    them. The write opt-in and the flag come before the item lists are read;
    the switch comes after, in the gate. A model and a run item with one
    name in one workspace: `--type` picks one."""
    twins = [*ITEMS, {"id": "aaaaaaaa-aaaa-aaaa-aaaa-000000000099",
                      "displayName": "Sales", "type": "Notebook"}]  # fmt: skip
    rows = [
        # (profile overrides, args, item reads, unanswered, words of the error,
        #  the item lists)
        ({}, ("refresh", "run", "acme/Sales"), 2, "ambiguous",
         "'Sales' is in more than one place: dev (model), prod (model) — pass "
         "--workspace <linked name>.", None),
        ({}, ("cancel", "acme/Sales", "--workspace", "dev"), 1, "ambiguous",
         "'Sales' is in more than one place: dev (model), dev (notebook) — pass "
         "--type <word>.", twins),
        ({}, ("cancel", "acme/Sales", "--workspace", "dev", "--type", "notebook"),
         1, "nothing-running", "nothing is running on Sales", twins),
        ({}, ("run", "acme/Sales", "--type", "notbook"), 0, "scope",
         "--type takes one of: model, notebook, pipeline, dataflow, spark job, "
         "copy job.", None),
        ({}, ("cancel", "acme/Sales", "--workspace", "nope"), 0, "workspace",
         "acme links no workspace named 'nope'.", None),
        ({}, ("run", "acme/Nope", "--workspace", "dev"), 1, "item",
         "acme has no run item named 'Nope' in a linked workspace.", None),
        ({}, ("run", "acme"), 0, "scope",
         "name one run item: `fs run <client>/<name>`.", None),
        ({}, ("cancel", "nobody/Sales"), 0, "profile", "nobody", None),
        ({"tenant_id": REAL_LOOKING}, ("refresh", "run", "acme/Sales"), 0,
         "tenant", "writes are not allowed for this client", None),
        ({"writes_allowed_tenant": ""}, ("refresh", "run", "acme/Sales"), 0,
         "tenant", "a person allows them with `fs clients edit acme", None),
        ({"read_only": True}, ("run", "acme/Nightly Load"), 0, "read-only",
         "acme is read-only", None),
        ({"writes": {}}, ("refresh", "run", "acme/Sales", "--workspace", "dev"), 1,
         "writes-off", "writes are off for acme/dev", None),
    ]  # fmt: skip
    for overrides, args, reads, reason, words, items in rows:
        save(**overrides)
        before = len(bench.rest.requests)
        result = bench.fs(*args, items=reads, rows=items)
        body = json.loads(result.stdout)
        assert (result.exit_code, body["unanswered"]) == (2, [reason]), args
        assert words in body["error"], (args, body["error"])
        assert len(bench.rest.requests) - before == reads, args
        assert bench.rest.scripted == [], args
    assert bench.tenant.sent == [] and journal() == []


def test_a_client_with_no_write_opt_in_is_refused_on_every_write(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that never ran `fs clients edit --allow-writes` (#145), down
    the real path of each write command: `acme` exits 2 with `tenant`, no
    session opens, and nothing is read or sent."""
    save(writes_allowed_tenant="")
    opened: list[str] = []
    monkeypatch.setattr(cli_gate, "open_session", lambda p: opened.append(p.name))
    for args in (
        ("refresh", "run", "acme/Sales", "--workspace", "dev"),
        ("run", "acme/Nightly Load", "--workspace", "dev"),
        ("cancel", "acme/Sales", "--workspace", "dev"),
        ("refresh", "run", "acme/Sales", "--workspace", "dev",
         "--plan-hash", "aaaaaaaaaaaaaaaa"),
    ):  # fmt: skip
        before = len(bench.rest.requests)
        result = bench.fs(*args, items=0)
        body = json.loads(result.stdout)
        assert (result.exit_code, body["unanswered"]) == (2, ["tenant"]), args
        assert len(bench.rest.requests) == before, args
    assert opened == [] and bench.tenant.sent == [] and journal() == []


# -- `--plan` (#87) -----------------------------------------------------------

#: One `--plan` line of each write command (#87), on `acme`.
PLAN_LINES = [
    ("refresh", "run", "acme/Sales", "--workspace", "dev"),
    ("run", "acme/Nightly Load", "--workspace", "dev"),
    ("cancel", "acme/Sales", "--workspace", "dev"),
    ("sql-sync", "acme/dev/Sales_LH"),
    ("rebind", "acme/Sales", "--to", "acme/Sales", "--workspace", "dev"),
    ("git", "commit", "acme/dev"),
    ("git", "update", "acme/dev"),
    ("pipeline", "acme/Release", "--to", "1"),
    ("params", "acme/Sales", "--workspace", "dev", "--set", "MaxId=1"),
    ("takeover", "acme/Sales", "--workspace", "dev"),
    ("access", "acme/dev", "--set", "ana@acme.example", "--role", "viewer"),
    ("schedule", "set", "acme/Sales", "--workspace", "dev", "--times", "06:00"),
    ("deploy", "acme/dev"),
]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [({"writes_allowed_tenant": ""}, "tenant"), ({"read_only": True}, "read-only")],
    ids=["no opt-in", "read-only"],
)
def test_plan_runs_gate_steps_1_and_2_before_any_read(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    reason: str,
) -> None:
    """`--plan` is a read for an agent, and still the gate's: a client with
    no write opt-in (#145), or a read-only client, refuses it on every write
    command. No session opens, and nothing is read or sent."""
    save(**overrides)
    opened: list[str] = []
    monkeypatch.setattr(cli_gate, "open_session", lambda p: opened.append(p.name))
    for args in PLAN_LINES:
        before = len(bench.rest.requests)
        result = bench.fs(*args, "--plan", items=0)
        body = json.loads(result.stdout)
        assert (result.exit_code, body["unanswered"]) == (2, [reason]), args
        assert len(bench.rest.requests) == before, args
    assert opened == [] and bench.tenant.sent == [] and journal() == []


def test_plan_prints_the_plan_and_a_hash_exits_0_and_sends_nothing(
    bench: Bench,
) -> None:
    """`--plan` is a read for an agent: the plan and a hash, exit 0, and no
    send and no journal row. The hash it prints runs that plan later."""
    line = ("refresh", "run", "acme/Sales", "--workspace", "dev")
    planned = bench.fs(*line, "--plan")
    assert planned.exit_code == 0, planned.output
    body = json.loads(planned.stdout)
    assert (body["status"], body["operation"]) == ("planned", "model.refresh")
    assert "unanswered" not in body and len(body["plan_hash"]) == 16
    assert bench.tenant.sent == [] and journal() == []
    printed = bench.fs(*line, "--plan", lead=())
    assert printed.exit_code == 0, printed.output
    assert "plan · model.refresh · acme/dev · stage dev" in printed.stdout
    assert "plan only — nothing was sent." in printed.stdout
    assert bench.tenant.sent == [] and journal() == []
    done = bench.fs(*line, "--plan-hash", body["plan_hash"])
    assert done.exit_code == 0, done.output
    assert len(bench.tenant.sent) == 1


def test_plan_on_a_terminal_asks_nothing_and_exits_0(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a terminal a write asks for the typed confirm. `--plan` never
    asks: it prints the plan and the hash and stops."""

    def asked(*_: Any, **__: Any) -> str:
        raise AssertionError("--plan asked a question")

    monkeypatch.setattr(cli_gate, "ask", asked)
    profile = ProfileStore.load().profiles["acme"]
    write = RefreshModel(dataset_id=MODEL_ID, model="Sales", scope="acme/Sales")
    code = cli_gate.run_write(
        write,
        gate.Target(profile, "dev"),
        json_mode=False,
        interactive=True,
        plan_only=True,
    )
    assert code == 0
    assert bench.tenant.sent == [] and journal() == []


def test_plan_with_a_plan_hash_is_a_usage_error_before_any_read(
    bench: Bench,
) -> None:
    """On every write command, `deploy` too, and with an empty hash too
    (`--plan-hash ""` is a hash that was given)."""
    for args in PLAN_LINES:
        for given in ("a" * 16, ""):
            before = len(bench.rest.requests)
            result = bench.fs(*args, "--plan", "--plan-hash", given, items=0)
            body = json.loads(result.stdout)
            case = (args, given)
            assert (result.exit_code, body["unanswered"]) == (2, ["usage"]), case
            assert "--plan-hash" in body["error"], case
            assert len(bench.rest.requests) == before, case
    assert bench.tenant.sent == [] and bench.tenant.reads == [] and journal() == []


def test_check_params_is_refused_with_the_plan_flags_before_any_read(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 2: `deploy --check-params --plan --plan-hash ""` read the
    repo before the usage refusal. The flags are checked first."""
    from fabricsensei.cli import deploy as deploy_cmd

    def read(*_: object, **__: object) -> int:
        raise AssertionError("the repo was read")

    monkeypatch.setattr(deploy_cmd, "check_params", read)
    for flags in (("--plan", "--plan-hash", ""), ("--plan", "--confirm")):
        result = bench.fs("deploy", "--check-params", *flags, items=0)
        body = json.loads(result.stdout)
        assert (result.exit_code, body["unanswered"]) == (2, ["usage"]), flags


def test_an_empty_plan_hash_is_refused_never_a_new_plan(bench: Bench) -> None:
    """`--plan-hash ""` is redeemed and refused: it never falls back to a
    new hash (exit 2 `confirm`) and never sends."""
    line = ("refresh", "run", "acme/Sales", "--workspace", "dev")
    result = bench.fs(*line, "--plan-hash", "")
    body = json.loads(result.stdout)
    assert (result.exit_code, body["unanswered"]) == (2, ["plan-hash"]), body
    assert "plan_hash" not in body
    assert bench.tenant.sent == []


def test_plan_on_the_radar_pane_is_a_usage_refusal(bench: Bench) -> None:
    """The pane has no plan-only confirm: its own reason and line, before any
    read."""
    from fabricsensei.cli.screens.radar_writes import PaneConfirm

    said: list[str] = []
    profile = ProfileStore.load().profiles["acme"]
    write = RefreshModel(dataset_id=MODEL_ID, model="Sales", scope="acme/Sales")
    pane = PaneConfirm(show=lambda plan, answer: None, forget=lambda a: None, wait=1)
    code = cli_gate.run_write(
        write,
        gate.Target(profile, "dev"),
        json_mode=False,
        plan_only=True,
        screen=pane,
        say=said.append,
    )
    assert code == 2
    assert said == [f"✗ {cli_gate.PLAN_ON_SCREEN}"]
    assert bench.tenant.reads == [] and bench.tenant.sent == []


def test_every_write_command_takes_plan() -> None:
    """A command with `--plan-hash` is a write: each one has `--plan` too."""
    import typer.main

    def walk(command: Any, path: tuple[str, ...]) -> Any:
        for name, sub in getattr(command, "commands", {}).items():
            yield from walk(sub, (*path, name))
        flags = {
            flag for param in command.params for flag in getattr(param, "opts", [])
        }
        if "--plan-hash" in flags:
            yield path, flags

    found = list(walk(typer.main.get_command(app), ()))
    assert len(found) >= 13
    for path, flags in found:
        assert "--plan" in flags, path


# -- the history: a read ------------------------------------------------------


def test_refresh_history_reads_the_runs_with_the_exit_codes_of_a_read(
    bench: Bench,
) -> None:
    failed = load_rest_fixture("refresh_history_failed")
    # The tenant's error text can hold a secret: `--json` gets it cut.
    leak = copy.deepcopy(failed)
    leak["value"][0]["serviceExceptionJson"] = json.dumps({
        "errorCode": "DM_GWPipeline_Gateway_DataSourceAccessError",
        "password": "fixture-not-a-secret",
        "detail": "Bearer abc.def.ghi at https://db.example.invalid/x?sig=zzz",
    })  # fmt: skip
    rows = [
        # (the scripted history answer, exit, state)
        (None, 0, "ok"),
        ((200, failed), 1, "failed"),
        ((200, leak), 1, "failed"),
        ((403, {}), 2, None),
    ]
    for answer, code, state in rows:
        args = ("refresh", "history", "acme/Sales", "--workspace", "prod")
        bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
        if answer is not None:
            bench.rest.queue(answer[0], body=answer[1])
        result = runner.invoke(app, ["--json", *args])
        assert result.exit_code == code, result.output
        body = json.loads(result.stdout)
        if state is None:
            assert body["unanswered"] == ["refresh"]
            assert "acme/Sales: the refresh history could not be read (GET " in (
                body["error"]
            )
            continue
        assert (body["state"], body["workspace"], body["model"]) == (
            state, "prod", "Sales"
        )
        assert body["count"] == len(body["runs"]) > 0
        error = json.dumps(body["runs"])
        for secret in ("fixture-not-a-secret", "abc.def.ghi", "example.invalid",
                       "sig=zzz"):  # fmt: skip
            assert secret not in error, secret
    printed = bench.fs(*args, lead=())
    assert printed.exit_code == 0
    lines = printed.stdout.splitlines()
    assert "refresh history · acme/prod/Sales · 2 run(s)" in lines
    assert "✓ 2026-08-28 02:00 UTC · Completed · 6m 31s · Scheduled" in lines
    assert {request.method for request in bench.rest.requests} == {"GET"}
    assert bench.tenant.sent == [] and journal() == []
