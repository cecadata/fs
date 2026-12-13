"""`fs params` (#150): read the parameters of a model, and change them
through the write gate.

The write runs the whole gate of #145 on a fake tenant: the real send step of
`fabric/send.py`, behind an `httpx.MockTransport`, reached through the session
factory of `cli/gate.py`. The parameters are the documented shape of
`fixtures/rest_recorded/model_parameters.json` (marked: not recorded). The
item lists are the recorded transport of `conftest.estate_client`. Nothing
here sends a request, and no wait sleeps.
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
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.writes import params
from test_gate import REAL_LOOKING, journal, token_for
from test_writes import DEV_ID, ITEMS, MODEL_ID, make_profile, save
from test_writes import Bench as WriteBench

runner = CliRunner()

ROWS = load_rest_fixture("model_parameters")["value"]
WARN = (
    "the new values apply after the next refresh — a model without enhanced "
    "metadata can take about 30 minutes before a refresh applies them"
)
UPDATE = f"/v1.0/myorg/groups/{DEV_ID}/datasets/{MODEL_ID}/Default.UpdateParameters"
#: A connection string with a secret pair, and a parameter named as a secret.
#: Fictional: no tenant holds them.
CONNECTION = "Server=sql-dev.example.invalid;Password=fixture-not-a-secret"
SECRETS = [
    {"name": "Source", "type": "Text", "isRequired": True, "currentValue": CONNECTION},
    {"name": "ApiKey", "type": "Text", "isRequired": True,
     "currentValue": "fixture-not-a-secret-key"},
]  # fmt: skip


@dataclass
class Tenant:
    """One model with parameters. An update sets the values it names,
    unless `keeps` holds the name (a tenant that did not take it)."""

    rows: list[dict] = field(default_factory=lambda: copy.deepcopy([*ROWS, *SECRETS]))
    keeps: set[str] = field(default_factory=set)
    unreadable: bool = False
    #: How many reads after a send the tenant throttles.
    throttles: int = 0
    sent: list[tuple[str, str, bytes]] = field(default_factory=list)

    def read(self, path: str) -> Any:
        assert path == UPDATE.removesuffix("/Default.UpdateParameters") + "/parameters"
        if self.unreadable:
            raise gate.GateRefused(
                cli_gate.REFUSED_READ,
                cli_gate.READ_FAILED.format(call="GET parameters status 400"),
            )
        if self.sent and self.throttles:
            self.throttles -= 1
            raise gate.GateRefused(
                cli_gate.REFUSED_READ, "throttled", retry_after=30
            )
        return {"value": copy.deepcopy(self.rows)}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append((request.method, request.url.path, request.content))
        for change in json.loads(request.content)["updateDetails"]:
            for row in self.rows:
                if row["name"] == change["name"] and row["name"] not in self.keeps:
                    row["currentValue"] = change["newValue"]
        return httpx.Response(200)

    def session(self, profile: Profile) -> cli_gate.Session:
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


@pytest.fixture
def bench(
    config_home: Any, estate_client: Any, monkeypatch: pytest.MonkeyPatch
) -> WriteBench:
    """`acme` opted in to writes, with writes on (`test_writes.make_profile`),
    a fake tenant behind the session factory, and a clock that never sleeps."""
    config_home.mkdir(parents=True, exist_ok=True)
    store = ProfileStore()
    store.profiles["acme"] = make_profile()
    store.save()
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    made = WriteBench(Tenant(), estate_client, slept)  # type: ignore[arg-type]
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


def setting(bench: WriteBench, *sets: str, lead: tuple[str, ...] = ("--json",)):
    """`fs params acme/Sales --workspace dev --set ...`, plan only."""
    args = ["params", "acme/Sales", "--workspace", "dev"]
    for one in sets:
        args += ["--set", one]
    return bench.fs(*args, lead=lead)


def ran(bench: WriteBench, *sets: str):
    args = ["params", "acme/Sales", "--workspace", "dev"]
    for one in sets:
        args += ["--set", one]
    return bench.write(*args)


# -- the read ----------------------------------------------------------------


def test_the_read_lists_each_parameter_with_its_value_and_cuts_secrets_only(
    bench: WriteBench,
) -> None:
    """A server name stays: the person must see it. A secret pair and a
    parameter named as a secret are cut. A read that fails exits 2 and names
    the documented cases."""
    rows = [
        # (the parameter answer, exit, unanswered)
        ((200, {"value": [*ROWS, *SECRETS]}), 0, None),
        ((200, {"value": []}), 0, None),
        ((400, {}), 2, "read"),
        ((200, {"nothing": 1}), 2, "read"),
    ]
    for answer, code, reason in rows:
        bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
        bench.rest.queue(answer[0], body=answer[1])
        result = bench.fs("params", "acme/Sales", "--workspace", "dev", items=0)
        assert result.exit_code == code, result.output
        body = json.loads(result.stdout)
        if reason:
            assert body["unanswered"] == [reason]
            assert body["error"].startswith("the parameters of Sales could not be read")
            assert "DirectQuery source on SQL, Oracle, Teradata or SAP HANA" in (
                body["error"]
            )
            continue
        assert body["count"] == len(answer[1]["value"])
    bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
    bench.rest.queue(200, body={"value": [*ROWS, *SECRETS]})
    body = json.loads(bench.fs("params", "acme/Sales", "--workspace", "dev",
                               items=0).stdout)  # fmt: skip
    by_name = {row["name"]: row for row in body["parameters"]}
    assert by_name["ServerName"] == {
        "name": "ServerName", "type": "Text", "required": True,
        "value": "sql-dev.example.invalid",
        "suggested_values": ["sql-dev.example.invalid", "sql-prod.example.invalid"],
    }  # fmt: skip
    assert by_name["Source"]["value"] == (
        "Server=sql-dev.example.invalid;Password=<redacted>"
    )
    assert by_name["ApiKey"]["value"] == "<redacted>"
    assert "fixture-not-a-secret" not in json.dumps(body)


def test_a_read_refused_for_the_sign_in_permission_or_throttle_gives_the_status_hint(
    bench: WriteBench,
) -> None:
    """A 401, a 403 or a 429 is no fact about the model (dogfood gap 10): the
    line names what to do, from `status_hint`, and never the DirectQuery
    cases. Reverting `cli/params.py` to `UNSUPPORTED` fails every row."""
    rows = [
        # (the status of the parameter read, the hint)
        (401, "the sign-in was refused: run `fs auth login acme`"),
        (403, "this account has no permission for the read: ask a tenant admin"),
        (429, "the tenant is throttling: run it again later"),
    ]
    for status, hint in rows:
        bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
        for _ in range(10):
            bench.rest.queue(status, body={})
        result = bench.fs("params", "acme/Sales", "--workspace", "dev", items=0)
        bench.rest.scripted.clear()
        assert result.exit_code == 2, result.output
        error = json.loads(result.stdout)["error"]
        assert hint in error, status
        assert "DirectQuery" not in error, status
    bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
    printed = bench.fs("params", "acme/Sales", "--workspace", "dev", lead=(), items=0)
    assert printed.exit_code == 0
    lines = printed.stdout.splitlines()
    assert "parameters · acme/dev/Sales · 7" in lines
    assert "  ServerName · text · sql-dev.example.invalid" in lines
    assert "  Note · text · (empty)" in lines
    assert bench.tenant.sent == [] and journal() == []


def test_the_read_follows_personal_workspace_and_never_caches_parameters(
    bench: WriteBench,
) -> None:
    """`fs params` on a personal workspace ("My workspace") retries on
    `/v1.0/myorg/datasets/<id>/parameters` after a 401 on `/groups/<id>/`, and
    never writes raw parameter payloads to the snapshot store (#298)."""
    from fabricsensei.core.state import state

    bench.rest.queue(200, body={"value": copy.deepcopy(ITEMS)})
    bench.rest.queue(401, body={})
    personal = {"id": DEV_ID, "displayName": "My workspace", "type": "Personal"}
    bench.rest.queue(200, body={"value": [personal]})
    bench.rest.queue(200, body={"value": [*ROWS, *SECRETS]})

    result = bench.fs("params", "acme/Sales", "--workspace", "dev", items=0)
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["count"] == len(ROWS) + len(SECRETS)
    assert "fixture-not-a-secret" not in json.dumps(body)
    paths = [req.url.path for req in bench.rest.requests]
    assert f"/v1.0/myorg/datasets/{MODEL_ID}/parameters" in paths
    # Raw parameter responses must never be cached in SQLite.
    with state() as conn:
        cached = conn.execute("SELECT endpoint, payload FROM rest_cache").fetchall()
    assert all("fixture-not-a-secret" not in str(row[1]) for row in cached)


# -- the write ---------------------------------------------------------------


def test_set_plans_before_and_after_sends_one_post_and_reads_the_values_back(
    bench: WriteBench,
) -> None:
    """The plan names each value before and after, warns that a refresh
    applies them, and the done line offers `fs refresh run`. The journal keeps
    the old values. A logical value is sent in capitals."""
    bench.tenant = Tenant()
    plan, done = ran(bench, "ServerName=sql-prod.example.invalid", "FilterBlanks=false")
    assert (plan["does"], plan["warnings"]) == ("change 2 parameters of Sales", [WARN])
    assert plan["changes"] == [
        {"what": "ServerName", "before": "sql-dev.example.invalid",
         "after": "sql-prod.example.invalid"},
        {"what": "FilterBlanks", "before": "TRUE", "after": "FALSE"},
    ]  # fmt: skip
    assert done.exit_code == 0, done.output
    sent = json.loads(done.stdout)
    assert sent["next_command"] == "fs refresh run acme/Sales --workspace dev"
    assert bench.tenant.sent == [("POST", UPDATE, json.dumps({"updateDetails": [
        {"name": "ServerName", "newValue": "sql-prod.example.invalid"},
        {"name": "FilterBlanks", "newValue": "FALSE"},
    ]}, sort_keys=True, separators=(",", ":")).encode())]  # fmt: skip
    row = journal()[-1]
    assert (row["operation"], row["method"], row["path"], row["status"]) == (
        "model.parameters", "POST", UPDATE, "done"
    )
    assert json.loads(row["old_value"]) == {
        "ServerName": "sql-dev.example.invalid", "FilterBlanks": "TRUE"
    }
    # The printed plan and the done line.
    bench.tenant = Tenant()
    printed = setting(bench, "MaxId=78", lead=())
    assert (
        "plan · model.parameters · acme/dev · stage dev\n"
        "  change 1 parameter of Sales\n"
        f"  ⚠ {WARN}\n"
        "  MaxId: 77 → 78\n"
    ) in printed.stdout
    # A number is sent as it was checked: stripped.
    hashed = json.loads(setting(bench, "MaxId= 78 ").stdout)["plan_hash"]
    line = ["params", "acme/Sales", "--workspace", "dev", "--set", "MaxId= 78 "]
    done = bench.fs(*line, "--plan-hash", hashed, lead=())
    assert done.exit_code == 0, done.output
    assert (
        "✓ done and verified · journal row 2 · next: "
        "`fs refresh run acme/Sales --workspace dev`"
    ) in done.stdout
    assert bench.tenant.sent[-1][2] == (
        b'{"updateDetails":[{"name":"MaxId","newValue":"78"}]}'
    )


def test_a_parameter_changed_outside_the_set_after_the_plan_is_drift(
    bench: WriteBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan binds every value of the model, not only the ones it sets: a
    change to another parameter between the plan and the confirm sends
    nothing."""
    bench.tenant = Tenant()
    write = params.SetParameters(MODEL_ID, "Sales", "acme/Sales", (("MaxId", "78"),))
    asked: list[str] = []

    def typed(question: str) -> str:
        """The person types the workspace name; meanwhile the tenant moves."""
        asked.append(question)
        row = next(row for row in bench.tenant.rows if row["name"] == "DatabaseName")
        row["currentValue"] = "SalesOther"
        return "dev"

    refused: list[str] = []

    def refuse(exc: gate.GateRefused, say: Any = None) -> int:
        refused.append(exc.reason)
        return 2

    monkeypatch.setattr(cli_gate, "ask", typed)
    monkeypatch.setattr(cli_gate, "refuse", refuse)
    code = cli_gate.run_write(
        write, gate.Target(make_profile(), "dev"), json_mode=False, interactive=True
    )
    assert (code, len(asked), refused) == (2, 1, [gate.REFUSED_DRIFT])
    assert bench.tenant.sent == [] and journal() == []


def test_a_value_the_plan_cannot_send_is_refused_at_plan_time(
    bench: WriteBench,
) -> None:
    """Each documented limit, before any send: a name the model lacks (names
    are case-sensitive), a value of the wrong type, a type the API cannot
    change, an empty required value, a model with no parameters, and a model
    whose parameters the API cannot read."""
    rows = [
        # (sets, tenant, unanswered, error)
        (["Server=x"], Tenant(), "parameters",
         "Sales has no parameter named 'Server' — nothing was sent."),
        (["servername=x"], Tenant(), "parameters",
         "Sales has no parameter named 'servername' — names are case-sensitive: "
         "ServerName — nothing was sent."),
        (["MaxId=many"], Tenant(), "set",
         "MaxId is a number parameter — its new value is no plain decimal — "
         "nothing was sent."),
        (["MaxId=1e3"], Tenant(), "set",
         "MaxId is a number parameter — its new value is no plain decimal — "
         "nothing was sent."),
        (["FilterBlanks=yes"], Tenant(), "set",
         "FilterBlanks is a logical parameter — it takes TRUE or FALSE — "
         "nothing was sent."),
        (["FromDate=31/31/2002"], Tenant(), "set",
         "FromDate is a DateTime parameter — its new value is no DateTime fs can "
         "read — nothing was sent."),
        (["AnyParam=x"], Tenant(), "parameters",
         "AnyParam is of type Any — the API changes no parameter of type Any or "
         "Binary — nothing was sent."),
        (["DatabaseName="], Tenant(), "set",
         "DatabaseName is required — it takes no empty value — nothing was sent."),
        (["DatabaseName=   "], Tenant(), "set",
         "DatabaseName is required — it takes no empty value — nothing was sent."),
        (["=fixture-not-a-secret"], Tenant(), "set",
         "--set takes name=value, not '=<value>': the name is empty."),
        (["MaxId=1"], Tenant(rows=[]), "parameters",
         "Sales has no parameters — nothing was sent."),
        (["MaxId=1"], Tenant(unreadable=True), "read",
         "the parameters of Sales could not be read (GET parameters status 400) — "
         "a model with a DirectQuery source on SQL, Oracle, Teradata or SAP HANA, "
         "or one changed over the XMLA endpoint, has no parameters the API reads "
         "— nothing was sent."),
        (["MaxId"], Tenant(), "set", "--set takes name=value, not 'MaxId'."),
        (["MaxId=1", "MaxId=2"], Tenant(), "set", "--set names 'MaxId' twice."),
        ([f"P{n}=1" for n in range(101)], Tenant(), "set",
         "--set takes 100 names at most."),
    ]  # fmt: skip
    for sets, tenant, reason, error in rows:
        bench.tenant = tenant
        result = setting(bench, *sets)
        assert result.exit_code == 2, sets
        body = json.loads(result.stdout)
        assert (body["unanswered"], body["error"]) == ([reason], error), sets
        assert "plan_hash" not in body
        # No line repeats a `--set` value: it can be a secret.
        assert "fixture-not-a-secret" not in result.output, sets
    hashed = bench.fs("params", "acme/Sales", "--plan-hash", "a" * 16, items=0)
    assert json.loads(hashed.stdout)["unanswered"] == ["set"]
    # `--plan` plans a write: with no `--set` there is none (#87).
    planned = bench.fs("params", "acme/Sales", "--plan", items=0)
    assert planned.exit_code == 2
    assert json.loads(planned.stdout)["unanswered"] == ["set"]
    assert bench.tenant.sent == [] and journal() == []


def test_the_scope_and_the_tenant_are_checked_before_a_set_is_read(
    bench: WriteBench,
) -> None:
    """The order of AGENTS.md: `scope`, `profile`, `tenant` and `read-only`
    come before `set`, and none of them reads the tenant."""
    rows = [
        # (profile overrides, scope, unanswered)
        ({}, "acme", "scope"),
        ({}, "nobody/Sales", "profile"),
        ({"tenant_id": REAL_LOOKING}, "acme/Sales", "tenant"),
        ({"read_only": True}, "acme/Sales", "read-only"),
        ({}, "acme/Sales", "set"),
    ]
    for overrides, scope, reason in rows:
        save(**overrides)
        before = len(bench.rest.requests)
        result = bench.fs("params", scope, "--set", "=x", items=0)
        assert (result.exit_code, json.loads(result.stdout)["unanswered"]) == (
            2, [reason]
        ), scope
        assert len(bench.rest.requests) == before, scope


def test_an_unchanged_value_is_dropped_and_all_unchanged_sends_nothing(
    bench: WriteBench,
) -> None:
    """`77` is `77.0` and `true` is `TRUE`: no change. One real change keeps
    only that one in the plan and the body."""
    rows = [
        # (sets, the names the plan changes, or None: already in the state)
        (["MaxId=77.0", "FilterBlanks=true", "Note="], None),
        (["FromDate=2002-02-08T00:00:00"], None),
        (["FromDate=2/8/2002 12:00 AM"], None),
        (["MaxId=77", "DatabaseName=SalesProd"], ["DatabaseName"]),
        (["FromDate=2002-02-09"], ["FromDate"]),
    ]
    for sets, changed in rows:
        bench.tenant = Tenant()
        result = setting(bench, *sets)
        body = json.loads(result.stdout)
        if changed is None:
            assert (result.exit_code, body["status"]) == (0, "noop"), sets
            continue
        assert [change["what"] for change in body["changes"]] == changed
    printed = setting(bench, "MaxId=77", lead=())
    assert printed.exit_code == 0
    assert "✓ already in the planned state — nothing was sent." in printed.stdout
    assert bench.tenant.sent == [] and journal() == []


def test_a_secret_never_reaches_the_plan_the_json_or_the_journal(
    bench: WriteBench,
) -> None:
    """The host of a connection string shows; its password does not. A new
    secret that cuts to the same text is still a change: the after says so."""
    bench.tenant = Tenant()
    new = "Server=sql-prod.example.invalid;Password=fixture-not-a-secret-2"
    plan, done = ran(bench, f"Source={new}", "ApiKey=fixture-not-a-secret-key-2")
    assert done.exit_code == 0, done.output
    assert plan["changes"] == [
        {"what": "Source",
         "before": "Server=sql-dev.example.invalid;Password=<redacted>",
         "after": "Server=sql-prod.example.invalid;Password=<redacted>"},
        {"what": "ApiKey", "before": "<redacted>",
         "after": "<redacted> (a new value)"},
    ]  # fmt: skip
    kept = json.dumps([plan, json.loads(done.stdout), journal()])
    assert "fixture-not-a-secret" not in kept
    # The tenant got the real values.
    assert b"fixture-not-a-secret-2" in bench.tenant.sent[0][2]


def test_the_verify_reads_the_values_back_and_fails_when_one_did_not_change(
    bench: WriteBench,
) -> None:
    """A value the tenant did not take is unmet: exit 2, the journal row stays
    `sent` and names it. A throttled read waits its `Retry-After`."""
    rows = [
        # (tenant, exit, detail, waits)
        (Tenant(keeps={"ServerName"}), 2,
         "the verify did not see: ServerName reads the new value (it reads [host])",
         [5.0] * 5),
        (Tenant(throttles=1), 0, "", [30.0, 5.0]),
    ]  # fmt: skip
    for tenant, code, detail, waits in rows:
        bench.tenant = tenant
        bench.slept.clear()
        _, done = ran(bench, "ServerName=sql-prod.example.invalid")
        assert done.exit_code == code, done.output
        row = journal()[-1]
        status = "done" if code == 0 else "sent"
        assert (row["status"], row["detail"]) == (status, detail)
        assert bench.slept == waits
        # A failed write offers no next step, and says the journal keeps no
        # secret value.
        body = json.loads(done.stdout)
        assert ("next_command" in body) is (code == 0)
        if code:
            assert "It keeps no secret value, so a secret cannot be restored" in (
                body["error"]
            )


def test_the_plan_parts_hold_the_documented_rules() -> None:
    """The pure rules, without a tenant: the type check, the same check, and
    what a person may see of a value."""
    def one(kind: str, value: str) -> params.Parameter:
        return params.Parameter("P", kind, True, value)

    bad = params.BadValue
    rows = [
        # (parameter, value, sent value or error, same as now)
        (one("Number", "77"), " 078 ", "078", False),
        (one("Number", "77"), "077", "077", True),
        (one("Number", "77"), "1e3", bad, None),
        (one("Number", "77"), "NaN", bad, None),
        (one("Number", "77"), "Infinity", bad, None),
        (one("Logical", "TRUE"), " false ", "FALSE", False),
        (one("Text", "a"), "a", "a", True),
        (one("Text", "a"), "A", "A", False),
        (one("Text", "a"), " ", bad, None),
        (one("DateTime", "2/8/2002 12:00:00 AM"), "2002-02-08 00:00",
         "2002-02-08 00:00", True),
        (one("DateTime", "2/8/2002 12:00:00 AM"), "2/8/2002 1:00:00 PM",
         "2/8/2002 1:00:00 PM", False),
        (one("DateTime", "2/8/2002 12:00:00 AM"), "tomorrow", bad, None),
        (one("Date", "2/8/2002"), "2002-02-08", "2002-02-08", True),
        (one("Date", "2/8/2002"), "2002-02-30", bad, None),
        (one("Time", "1:30:00 PM"), "13:30", "13:30", True),
        (one("DateTimeZone", "2/8/2002 12:00:00 AM +01:00"),
         "2002-02-07T23:00:00+00:00", "2002-02-07T23:00:00+00:00", True),
        (one("DateTimeZone", "2/8/2002 12:00:00 AM +01:00"), "2002-02-08", bad,
         None),
        (one("Duration", "1.02:00:00"), "P1DT2H", "P1DT2H", True),
        (one("Duration", "1.02:00:00"), "26:00:00", "26:00:00", True),
        (one("Duration", "1.02:00:00"), "25:00:00", "25:00:00", False),
        (one("Duration", "1.02:00:00"), "P", bad, None),
        (one("Any", "x"), "y", ValueError, None),
    ]  # fmt: skip
    for parameter, value, want, alike in rows:
        if isinstance(want, type):
            try:
                params.checked(parameter, value)
            except ValueError as exc:
                assert type(exc) is want, (parameter.kind, value)
                continue
            raise AssertionError((parameter.kind, value))
        assert params.checked(parameter, value) == want, (parameter.kind, value)
        assert params.same(parameter, want) is alike, (parameter.kind, value)


def test_a_parameter_named_like_a_secret_shows_no_value() -> None:
    """`key` and `token` count as a whole part or a known compound only."""
    rows = [
        # (name, value shows)
        ("ApiKey", False), ("api_key", False), ("SasToken", False),
        ("Database Password", False), ("db-pwd", False), ("Token", False),
        ("Storage.Key", False), ("ClientSecret", False),
        ("PartitionKey", True), ("KeyDate", True), ("MonkeyCount", True),
        ("TokenLimit", True), ("ServerName", True),
    ]  # fmt: skip
    for name, shows in rows:
        assert (params.shown(name, "abc") == "abc") is shows, name


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("https://h.example.invalid/x?sig=abc", "https://h.example.invalid/x?sig="),
        ("Bearer abc.def", "Bearer "),
        ("Server=s.example.invalid;Password=abc", "Server=s.example.invalid;"),
        ('Server=s;Password="a;b"', "Server=s;"),
        ("Server=s;Password='x y'", "Server=s;"),
        ('{"password": "x y"}', '{"password": '),
    ],
)  # fmt: skip
def test_a_value_shows_its_hosts_and_never_its_secret(value: str, kept: str) -> None:
    """The secret part is cut, the rest stays as the tenant gave it."""
    seen = params.shown("Source", value)
    assert seen.startswith(kept)
    assert "<redacted>" in seen
    for secret in ("abc", "a;b", "x y"):
        assert secret not in seen.removeprefix(kept).replace("<redacted>", ""), value
