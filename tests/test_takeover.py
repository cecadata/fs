"""`fs takeover` (#155): make the client account the owner of a model,
through the gate.

A fake tenant answers the Power BI reads ("Datasets - Get Dataset In Group":
`configuredBy`, `isRefreshable`; "Datasets - Get Datasources In Group":
`gatewayId`; "Datasets - Get Refresh Schedule In Group": `enabled`) and the
one POST ("Datasets - Take Over In Group", no body), behind the real send
step, reached through the session factory of `cli/gate.py`. The item lists
are the recorded transport of `conftest.estate_client`. The bodies follow the
documented shapes on learn.microsoft.com. Every name and id here is
fictional. Nothing here sends a request.
"""

from __future__ import annotations

import base64
import copy
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.redact import redact_text
from fabricsensei.core.writes import takeover
from fabricsensei.fabric.client import RestError
from test_gate import REAL_LOOKING, journal, token_for

runner = CliRunner()

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
MODEL = "aaaaaaaa-aaaa-aaaa-aaaa-000000000301"
NOTEBOOK = "aaaaaaaa-aaaa-aaaa-aaaa-000000000302"
GATEWAY_ID = "aaaaaaaa-aaaa-aaaa-aaaa-000000000303"
ACCOUNT = "operator@example.invalid"
OLD_OWNER = "ana@acme.example"

DEV_ITEMS = [
    {"id": MODEL, "displayName": "Sales", "type": "SemanticModel"},
    {"id": NOTEBOOK, "displayName": "Nightly Load", "type": "Notebook"},
]
PROD_ITEMS: list[dict[str, Any]] = []
MODEL_PATH = f"/v1.0/myorg/groups/{DEV_ID}/datasets/{MODEL}"
TAKEOVER_PATH = f"{MODEL_PATH}/Default.TakeOver"

#: Two data sources: one on a gateway, one in the cloud (the documented shape).
SOURCES = [
    {"datasourceType": "Sql", "datasourceId": "a1", "gatewayId": GATEWAY_ID,
     "connectionDetails": {"server": "sql.example.invalid", "database": "db"}},
    {"datasourceType": "Web", "datasourceId": "a2",
     "connectionDetails": {"url": "https://data.example.invalid"}},
]  # fmt: skip

CREDENTIALS = (
    "the data source credentials do not move to the new owner: enter them "
    "again for {n} data source(s)"
)
GATEWAY = (
    "check the gateway binding: the new owner must be a user of each gateway "
    "data source, or the model must be bound again"
)
SCHEDULE_ON = (
    "the scheduled refresh is on: it can fail until the new owner enters the "
    "credentials"
)
SCHEDULE_UNKNOWN = (
    "a scheduled refresh can fail until the new owner enters the credentials"
)
REACHES = (
    "{old}: no longer the owner — the credentials they stored for the data "
    "sources stop being used"
)
NEXT = (
    "next: enter the data source credentials of Sales as the new owner — "
    "the Power BI service: the model's settings, then Data source credentials"
)


def token(user: dict[str, str]) -> str:
    """A fake token of the placeholder tenant with the user claims `user`
    (`upn`, `preferred_username`): `test_gate.token_for`, its claims swapped."""
    head, _, sign = token_for(gate.PLACEHOLDER_TENANT, upn=None).split(".")
    claims = {"tid": gate.PLACEHOLDER_TENANT, **user}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"{head}.{body.decode()}.{sign}"


@dataclass
class Tenant:
    """One model in `dev`, owned by `owner`. A POST to its `Default.TakeOver`
    makes the signed-in account its owner, unless the tenant is `deaf`.
    `schedule` is the answer of the schedule read: a bool, or a status the
    read fails with. `body` replaces the whole data source answer. `users`
    are the token users of the sessions opened, in turn: the profile's
    account when it runs out."""

    owner: str = OLD_OWNER
    sources: list[dict[str, Any]] = field(
        default_factory=lambda: copy.deepcopy(SOURCES)
    )
    body: Any = "unset"
    schedule: bool | int = True
    refreshable: bool = True
    deaf: bool = False
    users: list[dict[str, str]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    sent: list[tuple[str, str, bytes]] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if path == MODEL_PATH:
            return {"id": MODEL, "name": "Sales", "configuredBy": self.owner,
                    "isRefreshable": self.refreshable}  # fmt: skip
        if path == f"{MODEL_PATH}/datasources":
            return {"value": self.sources} if self.body == "unset" else self.body
        if path == f"{MODEL_PATH}/refreshSchedule":
            if isinstance(self.schedule, bool):
                return {"enabled": self.schedule, "days": ["Monday"],
                        "times": ["02:00"], "localTimeZoneId": "UTC"}  # fmt: skip
            raise RestError("GET schedule failed", status_code=self.schedule)
        raise AssertionError(f"an unplanned read: {path}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append((request.method, request.url.path, request.content))
        if not self.deaf:
            self.owner = ACCOUNT.upper()
        return httpx.Response(200)

    def session(self, profile: Profile) -> cli_gate.Session:
        self.opened.append(profile.name)
        user = self.users.pop(0) if self.users else {"upn": ACCOUNT}
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            headers={"Authorization": f"Bearer {token(user)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


def save(**overrides: Any) -> Profile:
    fields: dict[str, Any] = {
        "name": "acme",
        "tenant_id": gate.PLACEHOLDER_TENANT,
        "writes_allowed_tenant": gate.PLACEHOLDER_TENANT,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": ACCOUNT,
        "workspace_map": {"dev": DEV_ID, "prod": PROD_ID},
        "writes": {"dev": DEV_ID},
        "stage": {DEV_ID: "dev"},
        "read_only": False,
    }
    store = ProfileStore()
    store.profiles["acme"] = Profile(**{**fields, **overrides})
    store.save()
    return store.profiles["acme"]


@dataclass
class Bench:
    tenant: Tenant
    rest: Any

    def fs(self, *args: str, lists: int = 2, lead: tuple[str, ...] = ("--json",)):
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


# -- the write ---------------------------------------------------------------


def test_a_takeover_plans_sends_one_post_and_reads_the_owner_back(
    bench: Bench,
) -> None:
    """The plan names the old owner, the new one (the client account), who
    it reaches and the warnings. One POST with no body; the verify reads
    `configuredBy` back, without case; the journal keeps the old owner, its
    handle and its full account, which the plan and `--json` never show.
    The next step is printed after a write that ran, and only then."""
    every = [CREDENTIALS.format(n=1), GATEWAY, SCHEDULE_ON]
    rows = [
        # (deaf, exit, journal detail, next step printed)
        (False, 0, "", True),
        (True, 2, "the verify did not see: the owner of model Sales is operator "
         "(it is ana)", False),
    ]  # fmt: skip
    for deaf, code, detail, next_step in rows:
        bench.tenant = Tenant(deaf=deaf)
        planned = bench.fs("takeover", "acme/Sales")
        assert planned.exit_code == 2, planned.output
        plan = json.loads(planned.stdout)
        assert (plan["operation"], plan["workspace"], plan["warnings"]) == (
            "model.takeover", "dev", every
        )
        assert plan["does"] == (
            "take over model Sales: the client account operator becomes its owner"
        )
        assert plan["reaches"] == REACHES.format(old="ana")
        assert plan["changes"] == [
            {"what": "owner", "before": "ana", "after": "operator"}
        ]
        assert bench.tenant.sent == [] and OLD_OWNER not in planned.stdout
        # `--plan` (#87): the same plan, exit 0, nothing sent, no next step.
        only = bench.fs("takeover", "acme/Sales", "--plan")
        assert only.exit_code == 0, only.output
        assert json.loads(only.stdout)["changes"] == plan["changes"]
        assert bench.tenant.sent == [] and "next:" not in only.stderr
        done = bench.fs("takeover", "acme/Sales", "--plan-hash", plan["plan_hash"])
        assert done.exit_code == code, done.output
        assert bench.tenant.sent == [("POST", TAKEOVER_PATH, b"")], deaf
        row = journal()[-1]
        assert (row["operation"], row["method"], row["path"], row["detail"]) == (
            "model.takeover", "POST", TAKEOVER_PATH, detail
        )
        # The journal keeps the old owner redacted, never the whole email.
        assert json.loads(row["old_value"]) == {
            "owner": "ana", "owner account": "[email]"
        }
        assert OLD_OWNER not in row["old_value"]
        assert json.loads(row["new_value"]) == {"owner": "operator"}
        assert OLD_OWNER not in done.stdout + done.stderr
        assert bench.tenant.reads[-1] == MODEL_PATH
        assert (NEXT in done.stderr) is next_step, done.stderr
    # The printed plan: the reaches line sits under the plan line.
    bench.tenant = Tenant()
    printed = bench.fs("takeover", "acme/Sales", lead=())
    assert printed.exit_code == 2
    assert (
        "plan · model.takeover · acme/dev · stage dev\n"
        "  take over model Sales: the client account operator becomes its owner\n"
        f"  reaches {REACHES.format(old='ana')}\n"
        f"  ⚠ {CREDENTIALS.format(n=1)}\n  ⚠ {GATEWAY}\n  ⚠ {SCHEDULE_ON}\n"
        "  owner: ana → operator\n"
    ) in printed.stdout


def test_the_plan_warns_from_what_it_reads_and_refuses_what_it_cannot(
    bench: Bench,
) -> None:
    """Each warning comes from a read: the data sources (only the ones with
    no `gatewayId` count for the credentials), a `gatewayId`, the schedule.
    A data source answer of another shape refuses with `read`: it is never
    zero data sources. A model that does not refresh spends no schedule
    read; a schedule the tenant has none of (`400`, `404`) warns in general
    words, any other failure refuses the plan with `read`. The client
    account that owns the model already reads once and is the planned
    state. Two accounts with one handle never read as the planned state.
    The journal keeps the old owner redacted, as other tenant text. A
    `gatewayId` that is no id (`[]`, `""`, `0`, a word) refuses with
    `read`: it is never "no gateway"."""
    target = gate.Target(save(), "dev")
    write = takeover.TakeOver(MODEL, "Sales")
    cloud = [SOURCES[1]]
    gateway = [SOURCES[0]]
    rows = [
        # (tenant, warnings or the refusal reason, reads, before)
        (Tenant(), [CREDENTIALS.format(n=1), GATEWAY, SCHEDULE_ON], 3, "ana"),
        (Tenant(sources=gateway), [GATEWAY, SCHEDULE_ON], 3, "ana"),
        (Tenant(sources=cloud * 2), [CREDENTIALS.format(n=2), SCHEDULE_ON], 3,
         "ana"),
        (Tenant(body={}), "read", 2, None),
        (Tenant(body=None), "read", 2, None),
        (Tenant(body={"value": None}), "read", 2, None),
        (Tenant(body={"value": {"a": 1}}), "read", 2, None),
        (Tenant(body={"value": ["x"]}), "read", 2, None),
        (Tenant(body=[]), "read", 2, None),
        *[(Tenant(sources=[{**SOURCES[0], "gatewayId": bad}]), "read", 2, None)
          for bad in ([], "", 0, "not-a-gateway-id", False, {"id": GATEWAY_ID},
                      [GATEWAY_ID], "   ", f"{{{GATEWAY_ID}}}")],
        (Tenant(sources=[{**SOURCES[1], "gatewayId": None}]),
         [CREDENTIALS.format(n=1), SCHEDULE_ON], 3, "ana"),
        (Tenant(sources=cloud), [CREDENTIALS.format(n=1), SCHEDULE_ON], 3, "ana"),
        (Tenant(sources=[], schedule=False), [], 3, "ana"),
        (Tenant(sources=cloud, schedule=404),
         [CREDENTIALS.format(n=1), SCHEDULE_UNKNOWN], 3, "ana"),
        (Tenant(sources=cloud, schedule=400),
         [CREDENTIALS.format(n=1), SCHEDULE_UNKNOWN], 3, "ana"),
        (Tenant(sources=cloud, refreshable=False), [CREDENTIALS.format(n=1)], 2,
         "ana"),
        (Tenant(schedule=500), "read", 3, None),
        (Tenant(schedule=403), "read", 3, None),
        (Tenant(owner="Operator@Example.Invalid"), [], 1, "operator"),
        (Tenant(owner="operator@another.invalid", sources=[], schedule=False), [], 3,
         "operator (another account)"),
        (Tenant(owner="", sources=[], schedule=False), [], 3, "no owner"),
        (Tenant(owner="aaaaaaaa-aaaa-aaaa-aaaa-00000000ffff", sources=[],
                schedule=False), [], 3, "aaaaaaaa-aaaa-aaaa-aaaa-00000000ffff"),
    ]  # fmt: skip
    for tenant, want, reads, before in rows:
        bench.tenant = tenant
        connection = cli_gate.connect(target)
        if isinstance(want, str):
            with pytest.raises(gate.GateRefused) as refused:
                gate.make_plan(write, target, connection.read)
            assert refused.value.reason == want, tenant
            assert len(tenant.reads) == reads, tenant
            continue
        plan = gate.make_plan(write, target, connection.read)
        assert list(plan.draft.warnings) == want, tenant
        assert len(tenant.reads) == reads, tenant
        assert plan.changes[0].before == before, tenant
        assert plan.noop is (reads == 1), tenant
        assert (plan.draft.reaches == "") is plan.noop, tenant
        journal_owner = (
            {} if plan.noop else {"owner account": redact_text(tenant.owner)}
        )
        assert dict(plan.draft.journal) == journal_owner, tenant
    # An upper-case gateway id is the same gateway: the same plan digest.
    digests = []
    for gateway_id in (GATEWAY_ID, GATEWAY_ID.upper()):
        bench.tenant = Tenant(sources=[{**SOURCES[0], "gatewayId": gateway_id}])
        connection = cli_gate.connect(target)
        plan = gate.make_plan(write, target, connection.read)
        assert GATEWAY in plan.draft.warnings, gateway_id
        digests.append(plan.digest)
    assert digests[0] == digests[1]
    # A gateway id that turns malformed between the plan and the send: the
    # second plan refuses, and nothing is sent.
    bench.tenant = Tenant()
    first = bench.fs("takeover", "acme/Sales")
    assert first.exit_code == 2, first.output
    plan_hash = json.loads(first.stdout)["plan_hash"]
    bench.tenant.sources[0]["gatewayId"] = "not-a-gateway-id"
    second = bench.fs("takeover", "acme/Sales", "--plan-hash", plan_hash)
    assert second.exit_code == 2, second.output
    assert "names a gateway in a shape fs does not know" in second.output
    assert bench.tenant.sent == []
    # Already the owner: exit 0, nothing sent, and the next step still shows.
    bench.tenant = Tenant(owner=ACCOUNT)
    same = bench.fs("takeover", "acme/Sales")
    assert same.exit_code == 0, same.output
    assert json.loads(same.stdout)["status"] == "noop"
    assert NEXT in same.stderr
    assert bench.tenant.sent == [] and journal() == []
    # Tenant text is cut: an owner is a handle, a model name loses a URL.
    assert takeover.handle("ana https://leak.example.invalid@x.example") == (
        "ana [url]"
    )


def test_a_run_item_or_a_refused_tenant_is_never_taken_over(bench: Bench) -> None:
    """A run item is found and refused with one plain line (`item`): no
    session opens. A refused tenant reads no item list. A missing model,
    writes off: exit 2, nothing sent."""
    rows = [
        # (profile overrides, name, item lists, unanswered, words)
        ({}, "Nightly Load", 2, "item",
         "Nightly Load is a notebook: only a model has an owner to take over — "
         "nothing was sent."),
        ({"tenant_id": REAL_LOOKING}, "Sales", 0, "tenant", "writes are not allowed"),
        ({"read_only": True}, "Sales", 0, "read-only", "read-only"),
        ({}, "Nope", 2, "item", "acme has no model named 'Nope'"),
        ({"writes": {"prod": PROD_ID}}, "Sales", 2, "writes-off",
         "writes are off for acme/dev"),
    ]  # fmt: skip
    for overrides, name, lists, reason, words in rows:
        save(**overrides)
        bench.tenant = Tenant()
        before = len(bench.rest.requests)
        result = bench.fs("takeover", f"acme/{name}", lists=lists)
        assert result.exit_code == 2, (name, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], (name, body)
        assert words in body["error"], (name, body)
        assert len(bench.rest.requests) - before == lists, name
        assert bench.tenant.sent == [], name
        assert bench.tenant.opened == [] and bench.tenant.reads == [], name
    assert journal() == []


def test_a_reaches_line_is_bound_printed_and_in_json_only_when_set(
    bench: Bench,
) -> None:
    """The gate change of #155: `Draft.reaches`. Two plans that differ only
    in it have two digests; a plan with none prints no `reaches` line and
    has no `reaches` key, so the digest of every older write is unchanged."""
    target = gate.Target(save(), "dev")
    request = gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/x")

    def plan(reaches: str) -> gate.Plan:
        draft = gate.Draft("d", (gate.Change("a", 0, 1),), (request,),
                           reaches=reaches)  # fmt: skip
        digest = gate._digest("test.op", target, {}, draft)
        return gate.Plan("test.op", target, {}, draft, digest)

    none, some, other = plan(""), plan("ana"), plan("bea")
    assert len({none.digest, some.digest, other.digest}) == 3
    # The digest of a write with no `reaches`, pinned: the one it had before.
    assert none.digest == PINNED_DIGEST
    rows = [(none, None), (some, "ana")]
    for one, want in rows:
        lines = cli_gate.plan_lines(one)
        assert ("  reaches ana" in lines) is (want is not None), lines
        assert cli_gate.plan_payload(one, "planned").get("reaches") == want
    # One line: a line break is refused, so it cannot fake a plan row.
    for bad in ("ana\n  owner: x → y", "ana\r", "\n"):
        with pytest.raises(ValueError, match="one line"):
            gate.Draft("d", (gate.Change("a", 0, 1),), (request,), reaches=bad)


#: The digest of `test.op` with no `reaches` and no `journal` on the profile
#: of `save()`. Re-pinned when the digest bound the Microsoft account (the
#: gate audit): every digest gained that one key.
PINNED_DIGEST = "05820dc0073fd82b31fc26d23966550e90377dd60de47c4c8628d5fcb5128787"


def test_a_token_of_another_user_of_the_tenant_is_refused_before_the_send(
    bench: Bench,
) -> None:
    """The gate change of #155, for every write: the token's user (`upn`,
    else `preferred_username`, without case) must be the profile's account,
    before the plan and again after the reload, right before the send. A
    token of another user of the same tenant exits 2 with `account`, and
    nothing is sent or journalled. The token is never printed."""
    other = {"upn": "someone@example.invalid"}
    rows = [
        # (users of the sessions in turn, exit of the run with the hash)
        ([], 0),
        ([{"upn": ACCOUNT.upper()}, {"upn": ACCOUNT.upper()},
          {"upn": ACCOUNT.upper()}], 0),
        ([{"preferred_username": ACCOUNT}] * 3, 0),
        ([{"upn": ACCOUNT}, {"upn": ACCOUNT}, other], "account"),
    ]  # fmt: skip
    for users, want in rows:
        bench.tenant = Tenant(users=list(users))
        planned = bench.fs("takeover", "acme/Sales")
        assert json.loads(planned.stdout)["unanswered"] == ["confirm"], users
        done = bench.fs("takeover", "acme/Sales", "--plan-hash",
                        json.loads(planned.stdout)["plan_hash"])  # fmt: skip
        if want == 0:
            assert done.exit_code == 0, (users, done.output)
            continue
        assert done.exit_code == 2, (users, done.output)
        assert json.loads(done.stdout)["unanswered"] == [want], users
        assert bench.tenant.sent == [], users
    # Before the plan: no read, nothing sent. No user claim is refused too.
    for user in (other, {"preferred_username": "someone@example.invalid"}, {}):
        bench.tenant = Tenant(users=[user])
        result = bench.fs("takeover", "acme/Sales")
        assert result.exit_code == 2, (user, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["account"], (user, body)
        assert "Bearer" not in result.output and "eyJ" not in result.output
        assert bench.tenant.reads == [] and bench.tenant.sent == [], user
    assert [row["status"] for row in journal()] == ["done", "done", "done"]


def test_a_write_checks_its_budget_before_it_reads_an_item_list(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before `find` reads the item lists, the budget must hold them, the
    plan reads of the write and one send above the reserve: else exit 2,
    `budget`, and nothing is read. Shared by every write that uses `find`:
    `fs run` needs no plan read. A read command (`fs refresh history`) is
    not held."""
    from fabricsensei.fabric import client as fabric_client

    # Writes off: a command whose budget held finds its item, then the gate
    # stops it before any session, so no plan read runs here.
    save(writes={})
    reserve = 10
    rows = [
        # (calls left, the command, item lists read, unanswered)
        (reserve + 2 + 3 + 1, ("takeover", "acme/Sales"), 2, "writes-off"),
        (reserve + 2 + 3, ("takeover", "acme/Sales"), 0, "budget"),
        (reserve + 2 + 0 + 1, ("run", "acme/Nightly Load"), 2, "writes-off"),
        (reserve + 2, ("run", "acme/Nightly Load"), 0, "budget"),
        (reserve, ("refresh", "history", "acme/Sales"), 2, None),
    ]  # fmt: skip
    for left, line, lists, reason in rows:
        monkeypatch.setattr(
            fabric_client.RateBudget, "remaining", lambda self, now=None, n=left: n
        )
        bench.tenant = Tenant()
        before = len(bench.rest.requests)
        result = bench.fs(*line, lists=lists)
        read = len(bench.rest.requests) - before
        if reason is None:
            # The read is not held: its item lists and its history are read.
            assert read > lists, (left, line)
            continue
        assert read == lists, (left, line)
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], (left, line, body)
        if reason == "budget":
            assert f"has {left} calls left" in body["error"], body
        assert bench.tenant.opened == [], (left, line)
