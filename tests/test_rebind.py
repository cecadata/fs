"""`fs rebind` (#151): point a report at another model, through the gate.

A fake tenant answers the Power BI reads ("Reports - Get Report In Group",
"Datasets - Get Dataset In Group") and the one POST ("Reports - Rebind
Report In Group"), behind the real send step, reached through the session
factory of `cli/gate.py`. The item lists are the recorded transport of
`conftest.estate_client`. The bodies follow the documented shapes on
learn.microsoft.com: the documented report has no `datasetWorkspaceId`, so
the fake gives one only where a row says so. Every name and id here is
fictional. Nothing here sends a request.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.writes import rebind
from fabricsensei.fabric.client import RestError
from test_gate import OTHER_ID, REAL_LOOKING, journal, token_for

runner = CliRunner()

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
REPORT = "aaaaaaaa-aaaa-aaaa-aaaa-000000000101"
PAGED = "aaaaaaaa-aaaa-aaaa-aaaa-000000000102"
OLD = "aaaaaaaa-aaaa-aaaa-aaaa-000000000201"
V2 = "aaaaaaaa-aaaa-aaaa-aaaa-000000000202"
GOLD = "aaaaaaaa-aaaa-aaaa-aaaa-000000000203"
TWIN_DEV = "aaaaaaaa-aaaa-aaaa-aaaa-000000000204"
TWIN_PROD = "aaaaaaaa-aaaa-aaaa-aaaa-000000000205"

#: The item lists of the two workspaces ("Items - List Items").
DEV_ITEMS = [
    {"id": REPORT, "displayName": "Sales Report", "type": "Report"},
    {"id": PAGED, "displayName": "Paged", "type": "PaginatedReport"},
    {"id": OLD, "displayName": "Sales", "type": "SemanticModel"},
    {"id": V2, "displayName": "Sales v2", "type": "SemanticModel"},
    {"id": TWIN_DEV, "displayName": "Twin", "type": "SemanticModel"},
]
PROD_ITEMS = [
    {"id": GOLD, "displayName": "Sales Gold", "type": "SemanticModel"},
    {"id": TWIN_PROD, "displayName": "Twin", "type": "SemanticModel"},
]
#: The models the tenant holds: id → (workspace id, name).
MODELS = {
    OLD: (DEV_ID, "Sales"), V2: (DEV_ID, "Sales v2"), GOLD: (PROD_ID, "Sales Gold"),
    TWIN_DEV: (DEV_ID, "Twin"), TWIN_PROD: (PROD_ID, "Twin"),
}  # fmt: skip
REBIND_PATH = f"/v1.0/myorg/groups/{DEV_ID}/reports/{REPORT}/Rebind"
DATASET = re.compile(r"/v1\.0/myorg/groups/([^/]+)/datasets/([^/]+)")


def report_body(model: str, workspace: str | None, kind: str) -> dict[str, Any]:
    """The answer of "Get Report In Group"."""
    body = {
        "id": REPORT, "name": "Sales Report", "datasetId": model,
        "reportType": kind, "webUrl": "https://app.example.invalid/r",
    }  # fmt: skip
    if workspace is not None:
        body["datasetWorkspaceId"] = workspace
    return body


@dataclass
class Tenant:
    """One report in `dev`. A POST to its `Rebind` binds it to the model of
    its body, unless the tenant is `deaf`. A model read in a workspace that
    does not hold the model answers `404`. `fail` makes a model read fail
    with a status (`None`: no status, a timeout)."""

    model: str = OLD
    model_workspace: str | None = None
    kind: str = "PowerBIReport"
    deaf: bool = False
    gone: set[str] = field(default_factory=set)
    fail: dict[str, int | None] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)
    sent: list[tuple[str, str, bytes]] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if path == f"/v1.0/myorg/groups/{DEV_ID}/reports/{REPORT}":
            return report_body(self.model, self.model_workspace, self.kind)
        if path == f"/workspaces/{PROD_ID}/items":
            return {"value": copy.deepcopy(PROD_ITEMS)}
        found = DATASET.fullmatch(path)
        assert found, f"an unplanned read: {path}"
        workspace, model = found.groups()
        if model in self.fail:
            raise RestError("GET dataset failed", status_code=self.fail[model])
        if model in self.gone or MODELS[model][0] != workspace:
            raise RestError("GET dataset: status 404", status_code=404)
        name = self.names.get(model, MODELS[model][1])
        return {"id": model, "name": name, "configuredBy": "a@example.invalid"}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append((request.method, request.url.path, request.content))
        if not self.deaf:
            self.model = json.loads(request.content)["datasetId"]
        return httpx.Response(200)

    def session(self, profile: Profile) -> cli_gate.Session:
        self.opened.append(profile.name)
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


def make_profile(**overrides: Any) -> Profile:
    """Writes on in `dev` only: the model's workspace `prod` is only read."""
    fields: dict[str, Any] = {
        "name": "acme",
        "tenant_id": gate.PLACEHOLDER_TENANT,
        "writes_allowed_tenant": gate.PLACEHOLDER_TENANT,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": "operator@example.invalid",
        "workspace_map": {"dev": DEV_ID, "prod": PROD_ID},
        "writes": {"dev": DEV_ID},
        "stage": {DEV_ID: "dev"},
        "read_only": False,
    }
    return Profile(**{**fields, **overrides})


def save(**overrides: Any) -> Profile:
    store = ProfileStore()
    store.profiles["acme"] = make_profile(**overrides)
    store.profiles["beta"] = make_profile(name="beta")
    store.save()
    return store.profiles["acme"]


@dataclass
class Bench:
    tenant: Tenant
    rest: Any

    def fs(self, *args: str, lists: int = 0, lead: tuple[str, ...] = ("--json",)):
        """Run `fs`. `lists` item lists are queued, dev then prod, in turn."""
        for n in range(lists):
            rows = DEV_ITEMS if n % 2 == 0 else PROD_ITEMS
            self.rest.queue(200, body={"value": copy.deepcopy(rows)})
        return runner.invoke(app, [*lead, *args], env={"COLUMNS": "200"})


@pytest.fixture
def bench(
    config_home: Any, estate_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Bench:
    config_home.mkdir(parents=True, exist_ok=True)
    save()
    made = Bench(Tenant(), estate_client)
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


IN_PROD = (
    "the report reads a model in prod — fs only reads prod, so its writes may "
    "stay off"
)
SHARED = "a rebind across workspaces makes a shared model in the report's workspace"
LIVE = (
    "a live-connection report loses its live connection and binds to the "
    "model directly"
)
VISUALS = (
    "visuals can break when the two models' tables differ — "
    "fs cannot compare them with a read"
)


# -- the write ---------------------------------------------------------------


def test_a_rebind_plans_sends_one_post_and_reads_the_report_back(
    bench: Bench,
) -> None:
    """Same workspace and across workspaces: the target is the report's
    workspace, the model's workspace is only read (writes off there). One
    POST with the new id; the verify reads the report's `datasetId` back;
    the journal row keeps the old model id."""
    rows = [
        # (--to, item lists, deaf, warnings, after, exit, journal detail)
        ("acme/dev/Sales v2", 3, False, [LIVE, VISUALS], ("Sales v2", "dev", V2),
         0, ""),
        ("acme/Sales Gold", 4, False, [IN_PROD, SHARED, LIVE, VISUALS],
         ("Sales Gold", "prod", GOLD), 0, ""),
        ("acme/Sales Gold", 4, True, [IN_PROD, SHARED, LIVE, VISUALS],
         ("Sales Gold", "prod", GOLD), 2,
         f"the verify did not see: the report reads model Sales Gold (it reads {OLD})"),
    ]  # fmt: skip
    for to, lists, deaf, warnings, (model, where, new_id), code, detail in rows:
        bench.tenant = Tenant(deaf=deaf)
        line = ("rebind", "acme/Sales Report", "--to", to)
        planned = bench.fs(*line, lists=lists)
        assert planned.exit_code == 2, planned.output
        plan = json.loads(planned.stdout)
        assert (plan["operation"], plan["workspace"], plan["warnings"]) == (
            "report.rebind", "dev", warnings
        ), to
        assert plan["does"] == f"rebind report Sales Report to model {model}"
        assert plan["changes"] == [
            {"what": "model", "before": "Sales (dev)", "after": f"{model} ({where})"},
            {"what": "model id", "before": OLD, "after": new_id},
        ], to
        assert bench.tenant.sent == []
        # `--plan` (#87): the same plan, exit 0, and nothing sent.
        only = bench.fs(*line, "--plan", lists=lists)
        assert only.exit_code == 0, only.output
        assert json.loads(only.stdout)["changes"] == plan["changes"]
        assert bench.tenant.sent == []
        done = bench.fs(*line, "--plan-hash", plan["plan_hash"], lists=lists)
        assert done.exit_code == code, (to, done.output)
        body = f'{{"datasetId":"{new_id}"}}'.encode()
        assert bench.tenant.sent == [("POST", REBIND_PATH, body)], to
        row = journal()[-1]
        assert (row["operation"], row["path"], row["detail"]) == (
            "report.rebind", REBIND_PATH, detail
        ), to
        assert json.loads(row["old_value"])["model id"] == OLD
        assert bench.tenant.reads[-1] == f"/v1.0/myorg/groups/{DEV_ID}/reports/{REPORT}"
    # The printed plan.
    bench.tenant = Tenant()
    printed = bench.fs(
        "rebind", "acme/Sales Report", "--to", "acme/Sales Gold", lists=4, lead=()
    )
    assert printed.exit_code == 2
    assert (
        "plan · report.rebind · acme/dev · stage dev\n"
        "  rebind report Sales Report to model Sales Gold\n"
        f"  ⚠ {IN_PROD}\n  ⚠ {SHARED}\n  ⚠ {LIVE}\n  ⚠ {VISUALS}\n"
        "  model: Sales (dev) → Sales Gold (prod)\n"
        f"  model id: {OLD} → {GOLD}\n"
    ) in printed.stdout


def test_the_plan_finds_the_old_model_and_refuses_what_it_cannot_read(
    bench: Bench,
) -> None:
    """With no `datasetWorkspaceId` (the documented shape) the old model is
    looked for in the report's workspace, then in `reads_in`: only a `404`
    moves on. Any other failed read refuses the plan with `read`. A model
    found nowhere is `workspace unknown`, never a guessed workspace."""
    target = gate.Target(save(), "dev")
    write = rebind.Rebind(REPORT, "Sales Report", GOLD, "Sales Gold", "prod", ("prod",))
    unknown = f"model {OLD} (workspace unknown)"
    rows = [
        # (tenant, the old model text, or the refusal reason)
        (Tenant(), "Sales (dev)"),
        (Tenant(model=TWIN_PROD), "Twin (prod)"),
        (Tenant(model=TWIN_PROD, model_workspace=PROD_ID), "Twin (prod)"),
        (Tenant(model_workspace=OTHER_ID),
         f"model {OLD} (a workspace acme does not link)"),
        (Tenant(gone={OLD}), unknown),
        (Tenant(gone={OLD}, model_workspace=DEV_ID), f"model {OLD} (dev, not found)"),
        (Tenant(fail={OLD: 429}), "read"),
        (Tenant(fail={OLD: 401}), "read"),
        (Tenant(fail={OLD: 403}), "read"),
        (Tenant(fail={OLD: 500}), "read"),
        (Tenant(fail={OLD: None}), "read"),
        (Tenant(kind="PaginatedReport"), "report"),
        (Tenant(model=""), "report"),
    ]  # fmt: skip
    for tenant, want in rows:
        bench.tenant = tenant
        connection = cli_gate.connect(target, also_read=write.reads_in)
        if " " not in want:
            with pytest.raises(gate.GateRefused) as refused:
                gate.make_plan(write, target, connection.read)
            assert refused.value.reason == want, tenant
            continue
        plan = gate.make_plan(write, target, connection.read)
        assert plan.changes[0].before == want, tenant
    # Refused before any read: a paginated item, a model outside `reads_in`.
    for one, reason in (
        (rebind.Rebind(REPORT, "Paged", GOLD, "Sales Gold", "prod", ("prod",),
                       "PaginatedReport"), "report"),
        (rebind.Rebind(REPORT, "Sales Report", GOLD, "Sales Gold", "prod"),
         "workspace"),
    ):  # fmt: skip
        bench.tenant = Tenant()
        connection = cli_gate.connect(target, also_read=one.reads_in)
        with pytest.raises(gate.GateRefused) as refused:
            gate.make_plan(one, target, connection.read)
        assert refused.value.reason == reason
        assert all("/datasets/" not in path for path in bench.tenant.reads)
    # Tenant text is cut in the rows and the does line.
    bench.tenant = Tenant(names={GOLD: "Gold https://leak.example.invalid x"})
    leaky = rebind.Rebind(
        REPORT, "Rep someone@example.invalid", GOLD, "Gold sub.leak.example.invalid",
        "prod", ("prod",),
    )  # fmt: skip
    reader = cli_gate.connect(target, also_read=("prod",)).read
    plan = gate.make_plan(leaky, target, reader)
    assert plan.changes[0].after == "Gold [url] x (prod)"
    assert plan.draft.does == "rebind report Rep [email] to model Gold [host]"
    # The model it reads already: nothing to send.
    bench.tenant = Tenant()
    same = bench.fs("rebind", "acme/Sales Report", "--to", "acme/dev/Sales", lists=3)
    assert same.exit_code == 0, same.output
    assert json.loads(same.stdout)["status"] == "noop"
    assert bench.tenant.sent == [] and journal() == []


def test_the_scope_stays_in_one_client_and_a_refused_tenant_is_never_read(
    bench: Bench,
) -> None:
    """A model of another client is refused with `scope` before any read: no
    item list, no session. A refused tenant reads nothing. A paginated
    report is found and refused by the plan (`report`). A model name in two
    workspaces names the `--to` form that picks one."""
    rows = [
        # (profile overrides, report, --to, item lists, unanswered, words)
        ({}, "Sales Report", "beta/Sales", 0, "scope",
         "a report rebinds to a model of its own client only"),
        ({}, "Sales Report", "acme", 0, "scope", "invalid --to 'acme'"),
        ({}, "Sales Report", "acme/a/b/c", 0, "scope", "invalid --to"),
        ({"tenant_id": REAL_LOOKING}, "Sales Report", "acme/Sales Gold", 0,
         "tenant", "writes are not allowed"),
        ({"read_only": True}, "Sales Report", "acme/Sales Gold", 0, "read-only",
         "read-only"),
        ({}, "Sales Report", "acme/Twin", 4, "ambiguous",
         "'Twin' is a model in more than one workspace: dev, prod — pass "
         "--to acme/<workspace>/Twin."),
        ({}, "Sales Report", "acme/Nope", 4, "item",
         "acme has no model named 'Nope'"),
        ({}, "Sales Report", "acme/nope/Sales", 2, "workspace",
         "acme links no workspace named 'nope'"),
        ({}, "Sales Report", "acme/Sales Report", 4, "item",
         "no model named 'Sales Report'"),
        ({}, "Paged", "acme/Sales Gold", 4, "report",
         "Paged is a paginated report: it takes no rebind"),
        ({"writes": {"prod": PROD_ID}}, "Sales Report", "acme/Sales Gold", 4,
         "writes-off", "writes are off for acme/dev"),
    ]  # fmt: skip
    for overrides, report, to, lists, reason, words in rows:
        save(**overrides)
        bench.tenant = Tenant()
        before = len(bench.rest.requests)
        result = bench.fs("rebind", f"acme/{report}", "--to", to, lists=lists)
        assert result.exit_code == 2, (to, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], (to, body)
        assert words in body["error"], (to, body)
        assert len(bench.rest.requests) - before == lists, to
        assert bench.tenant.sent == [], to
        if reason in {"scope", "tenant", "read-only"}:
            assert bench.tenant.opened == [] and bench.tenant.reads == [], to
    assert journal() == []


def test_the_model_list_and_the_default_reads_in_are_the_clients_own() -> None:
    """For the command and the v0.6 model picker: every model of the linked
    workspaces (or of one), sorted; and every other linked workspace."""
    profile = make_profile()
    lists = {DEV_ID: DEV_ITEMS, PROD_ID: PROD_ITEMS, OTHER_ID: PROD_ITEMS}
    looked: list[str] = []

    def items(workspace_id: str) -> list[dict[str, Any]]:
        looked.append(workspace_id)
        return lists[workspace_id]

    every = rebind.client_models(profile, items)
    assert [(m.workspace, m.name) for m in every] == [
        ("dev", "Sales"), ("dev", "Sales v2"), ("dev", "Twin"),
        ("prod", "Sales Gold"), ("prod", "Twin"),
    ]  # fmt: skip
    assert looked == [DEV_ID, PROD_ID]
    assert [m.model_id for m in rebind.client_models(profile, items, workspace="prod")
            ] == [GOLD, TWIN_PROD]  # fmt: skip
    rows = [("dev", ("prod",)), ("prod", ("dev",)), ("nope", ("dev", "prod"))]
    for workspace, want in rows:
        assert rebind.default_reads_in(profile, workspace) == want, workspace


@dataclass
class Peek:
    """A write type that reads in `reads_in` and keeps it out of `params`."""

    reads_in: tuple[str, ...]
    operation: str = "test.peek"

    @property
    def params(self) -> dict[str, Any]:
        return {"a": 1}

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        path = f"/workspaces/{target.workspace_id}/x"
        return gate.Draft("peek", (gate.Change("a", 0, 1),),
                          (gate.WriteRequest("POST", path),))  # fmt: skip

    def verify(self, plan: gate.Plan, read: gate.Reader, sent: Any) -> list[str]:
        return []


def test_a_write_reads_in_a_linked_workspace_it_names_and_sends_to_none(
    bench: Bench,
) -> None:
    """The gate change of #151: `reads_in` lets the reader GET in another
    linked workspace of the same client. It never widens the send, a name
    the client does not link is refused before a session opens, and the
    gate binds `reads_in` into the digest even when `params` leaves it out."""
    target = gate.Target(save(), "dev")
    plain = cli_gate.connect(target)
    wider = cli_gate.connect(target, also_read=("prod",))
    gold = f"/v1.0/myorg/groups/{PROD_ID}/datasets/{GOLD}"
    rows = [
        # (path, read with no reads_in, read with reads_in prod)
        (gold, False, True),
        (f"/workspaces/{PROD_ID}/items", False, True),
        (f"/v1.0/myorg/groups/{OTHER_ID}/datasets/{GOLD}", False, False),
        (f"/v1.0/myorg/groups/{PROD_ID}x/datasets", False, False),
        (f"/v1.0/myorg/groups/{PROD_ID}/../{OTHER_ID}", False, False),
    ]  # fmt: skip
    for path, alone, widened in rows:
        for connection, allowed in ((plain, alone), (wider, widened)):
            if allowed:
                connection.read(path)
                continue
            with pytest.raises(gate.GateRefused, match="outside the target"):
                connection.read(path)
    assert bench.tenant.reads == [gold, f"/workspaces/{PROD_ID}/items"]
    request = gate.WriteRequest(
        "POST", f"/v1.0/myorg/groups/{PROD_ID}/reports/{REPORT}/Rebind", {"a": 1}
    )
    with pytest.raises(ValueError, match="not inside the target workspace"):
        wider.transmit(request, lambda: None)
    assert bench.tenant.sent == []
    opened = list(bench.tenant.opened)
    for names in (("nope",), ("prod", "nope")):
        with pytest.raises(gate.GateRefused) as refused:
            cli_gate.connect(target, also_read=names)
        assert refused.value.reason == "workspace", names
    assert bench.tenant.opened == opened
    digests = {
        gate.make_plan(Peek(names), target, plain.read).digest
        for names in ((), ("prod",))
    }
    assert len(digests) == 2
