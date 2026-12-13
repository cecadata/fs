"""`fs deploy --confirm` (#80): the send, the verify, the journal.

The repo is the fixture of `tests/test_deploy.py`. The tenant is a fake
behind the session factory of `cli/gate.py`: an `httpx.MockTransport` behind
the real send step, in the documented shapes of "Items - Create Item",
"Items - Update Item Definition" and "Items - Get Item Definition"
(learn.microsoft.com). Nothing here sends a request.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import deploy as deploy_cmd
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import activity, gate
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core.deploy.plan import LOGICAL_SWAP, WAITS, WAITS_FOR
from fabricsensei.core.profiles import Profile
from fabricsensei.core.writes import deploy as deploy_write
from fabricsensei.fabric import client as fabric_client
from fabricsensei.fabric import send as send_step
from test_deploy import (
    HEAD,
    MODEL_ID,
    NOTEBOOK_ID,
    SCOPE,
    clean,
    cloud_rows,
    materialize,
)
from test_gate import (
    ACCOUNT,
    DEV_ID,
    OTHER_ACCOUNT,
    OTHER_ID,
    PROD_ID,
    Hooked,
    journal,
    make_profile,
    save,
    token_for,
)

runner = CliRunner()

#: The ids the fake tenant gives a created item, in order.
NEW_IDS = [f"aaaaaaaa-aaaa-aaaa-aaaa-0000000000e{n}" for n in range(1, 10)]
OP = "aaaaaaaa-aaaa-4aaa-8aaa-0000000000f{n}"


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


#: A model definition whose server is computed: a dynamic datasource.
DYNAMIC = [
    {"path": "definition/expressions.tmdl", "payloadType": "InlineBase64",
     "payload": b64('expression Server = "sql." & "x" meta [IsParameterQuery=true]\n')},
    {"path": "definition/tables/Orders.tmdl", "payloadType": "InlineBase64",
     "payload": b64("table Orders\n\tpartition Orders = m\n\t\tsource =\n"
                    "\t\t\tSql.Database(Server, \"SalesDev\")\n")},
]  # fmt: skip


@dataclass
class FakeFabric:
    """One workspace. A create adds an item, an update keeps its definition,
    a definition read gives it back. `lro` answers each send with a `202`."""

    rows: list[dict[str, Any]] = field(default_factory=cloud_rows)
    definitions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    posts: list[tuple[str, bytes]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    lro: bool = False
    #: The status an operation ends with.
    ends: str = "Succeeded"
    #: Answer this status to every send.
    status: int = 0
    #: Give this definition back for every model, in place of the sent one.
    read_back: list[dict[str, Any]] | None = None
    #: A create makes this many items (2: a duplicate).
    copies: int = 1
    results: dict[str, Any] = field(default_factory=dict)
    created: int = 0
    #: A create answers with this id; the item list keeps the real one.
    lie: str = ""
    #: A `202` names no operation.
    no_operation: bool = False
    #: The `Retry-After` of a `202`, and how long each operation runs on the
    #: clock the waits move (`clock`, in seconds).
    retry_after: str = "0"
    op_seconds: float = 0.0
    clock: float = 0.0
    started: dict[str, float] = field(default_factory=dict)

    def _later(self, result: Any) -> httpx.Response:
        if self.no_operation:
            return httpx.Response(202)
        op = OP.format(n=len(self.results))
        self.results[op] = result
        self.started[op] = self.clock
        headers = {"Location": f"https://tenant.invalid/v1/operations/{op}",
                   "x-ms-operation-id": op,
                   "Retry-After": self.retry_after}  # fmt: skip
        return httpx.Response(202, headers=headers)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        self.posts.append((f"{request.method} {path}", request.content))
        if self.status:
            return httpx.Response(self.status)
        base = f"/workspaces/{DEV_ID}/items"
        if path == base:
            body = json.loads(request.content)
            row: dict[str, Any] = {}
            for _ in range(self.copies):
                row = {"id": NEW_IDS[self.created], "type": body["type"],
                       "displayName": body["displayName"]}  # fmt: skip
                self.created += 1
                self.rows.append(row)
            self.definitions[row["id"]] = body["definition"]["parts"]
            told = {**row, "id": self.lie} if self.lie else row
            return self._later(told) if self.lro else httpx.Response(201, json=told)
        item_id = path.removeprefix(f"{base}/").split("/")[0]
        if path.endswith("/updateDefinition"):
            parts = json.loads(request.content)["definition"].get("parts", [])
            self.definitions[item_id] = parts
            return self._later({}) if self.lro else httpx.Response(200)
        if path.endswith("/getDefinition"):
            parts = (
                self.definitions.get(item_id, [])
                if self.read_back is None
                else self.read_back
            )
            answer = {"definition": {"parts": parts}}
            return self._later(answer) if self.lro else httpx.Response(200, json=answer)
        return httpx.Response(404)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if path.startswith("/workspaces/"):
            return {"value": self.rows}
        op = path.split("/operations/")[1].removesuffix("/result")
        if path.endswith("/result"):
            return self.results[op]
        if self.clock - self.started.get(op, 0.0) < self.op_seconds:
            return {"status": "Running"}
        return {"status": self.ends, "error": {"errorCode": "Boom"}}

    def open(self, profile: Profile) -> cli_gate.Session:
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid/v1",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


@pytest.fixture
def fabric(monkeypatch: pytest.MonkeyPatch) -> FakeFabric:
    fake = FakeFabric()
    monkeypatch.setattr(cli_gate, "open_session", fake.open)
    monkeypatch.setattr(deploy_write, "read_git_state", clean)
    monkeypatch.setattr(deploy_write, "real_sleep", lambda _: None)
    save(make_profile())
    return fake


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return materialize(tmp_path / "repo")


def deploy(*args: str, json_mode: bool = True):
    return runner.invoke(
        app, [*(["--json"] if json_mode else []), "deploy", *args],
        env={"COLUMNS": "200"},
    )  # fmt: skip


def planned(repo: Path) -> str:
    result = deploy(SCOPE, "--plan", "--path", str(repo))
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["plan_hash"]


def confirm(repo: Path, plan_hash: str, *, json_mode: bool = True):
    return deploy(
        SCOPE, "--confirm", "--plan-hash", plan_hash, "--path", str(repo),
        json_mode=json_mode,
    )  # fmt: skip


def sent(fake: FakeFabric) -> list[str]:
    return [what for what, _ in fake.posts if not what.endswith("/getDefinition")]


# -- the read that is a POST: a gate change ----------------------------------


def test_a_definition_read_is_one_post_shape_bound_to_the_target(
    fabric: FakeFabric,
) -> None:
    """Get Item Definition is a POST, so it goes through the send step: one
    path shape, `/workspaces/<target id>/items/<uuid>/getDefinition`, no
    query, no body, and only after a send of the run landed (a verify, never
    a plan). Every other path whose last segment is `getDefinition` (any
    case) is refused before a call, by the reader and by the send step. A
    path that holds the word anywhere else (a query, a longer segment) is an
    ordinary GET: it never reaches the send step."""
    item = f"/workspaces/{DEV_ID}/items/{MODEL_ID}"
    good = f"{item}/getDefinition"
    gets = [
        f"/workspaces/{DEV_ID}/items?continuationToken=getDefinition",
        f"{good}/",
        f"{good}/x",
        f"{item}/getDefinitions",
    ]
    refused = [
        f"/workspaces/{OTHER_ID}/items/{MODEL_ID}/getDefinition",
        f"/workspaces/{PROD_ID}/items/{MODEL_ID}/getDefinition",
        f"{good}?format=TMDL",
        f"{good}#x",
        f"/workspaces/{DEV_ID}/items/Sales/getDefinition",
        f"/workspaces/{DEV_ID}/items/getDefinition",
        f"/workspaces/{DEV_ID}/semanticModels/{MODEL_ID}/getDefinition",
        f"/workspaces/{DEV_ID}/items/{MODEL_ID}/../{NOTEBOOK_ID}/getDefinition",
        f"{item}/GETDEFINITION",
        f"{item}/getDefinitio%6E",
        f"/v1.0/myorg/groups/{DEV_ID}/datasets/{MODEL_ID}/getDefinition",
        f"https://other.invalid{good}",
        f"//other.invalid{good}",
        f"/workspaces/{DEV_ID.upper()}/items/{MODEL_ID}/getDefinition",
    ]
    profile = make_profile(workspace_map={"dev": DEV_ID, "prod": PROD_ID})
    connection = cli_gate.connect(
        gate.Target(save(profile), "dev"), also_read=("prod",)
    )
    with pytest.raises(gate.GateRefused) as early:
        connection.read(good)
    assert early.value.message == cli_gate.READ_OUTSIDE
    assert fabric.posts == []
    update = gate.WriteRequest("POST", f"{item}/updateDefinition", {"definition": {}})
    assert connection.transmit(update, lambda: None).status == 200
    fabric.posts.clear()
    fabric.reads.clear()
    for path in [*refused, *gets]:
        with pytest.raises(ValueError, match="only the definition"):
            send_step.read_definition(
                fabric.open(profile).http, path, workspace_id=DEV_ID,
                tenant_id=gate.PLACEHOLDER_TENANT,
            )  # fmt: skip
    for path in refused:
        with pytest.raises(gate.GateRefused) as refusal:
            connection.read(path)
        assert refusal.value.message == cli_gate.READ_OUTSIDE, path
    assert (fabric.posts, fabric.reads) == ([], [])
    for path in gets:
        assert not isinstance(connection.read(path), gate.Sent), path
    assert (fabric.posts, fabric.reads) == ([], gets)
    fabric.reads.clear()
    answer = connection.read(good)
    assert isinstance(answer, gate.Sent) and answer.status == 200
    assert fabric.posts == [(f"POST {good}", b"")]
    assert fabric.reads == []


def test_a_definition_read_keeps_a_body_a_write_drops() -> None:
    """A model definition is far over the body a write keeps
    (`SENT_BODY_MAX`): the definition read keeps up to
    `DEFINITION_BODY_MAX`, and only the definition read does."""
    parts = [{"path": "model.bim", "payload": "a" * (gate.SENT_BODY_MAX + 10)}]
    big = {"definition": {"parts": parts}}

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=big)

    http = httpx.Client(
        transport=httpx.MockTransport(answer), base_url="https://tenant.invalid/v1",
        headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
    )  # fmt: skip
    bound = {"workspace_id": DEV_ID, "tenant_id": gate.PLACEHOLDER_TENANT}
    path = f"/workspaces/{DEV_ID}/items/{MODEL_ID}/getDefinition"
    assert send_step.read_definition(http, path, **bound).body == big
    write = gate.WriteRequest("POST", path)
    assert send_step.send_write(http, write, **bound).body is None
    assert send_step.DEFINITION_BODY_MAX > gate.SENT_BODY_MAX


def landed_connection(
    fabric: FakeFabric,
    monkeypatch: pytest.MonkeyPatch,
    budget: fabric_client.RateBudget | None = None,
) -> tuple[gate.Connection, cli_gate.Session]:
    """A connection to the target whose one update landed: the definition
    read is open. The session is the one `connect` opened."""
    opened: list[cli_gate.Session] = []

    def open_with_budget(profile: Profile) -> cli_gate.Session:
        return replace(fabric.open(profile), budget=budget)

    monkeypatch.setattr(cli_gate, "open_session", open_with_budget)
    connection = cli_gate.connect(gate.Target(make_profile(), "dev"), opened)
    item = f"/workspaces/{DEV_ID}/items/{MODEL_ID}"
    update = gate.WriteRequest("POST", f"{item}/updateDefinition", {"definition": {}})
    assert connection.transmit(update, lambda: None).status == 200
    fabric.posts.clear()
    return connection, opened[0]


GOOD = f"/workspaces/{DEV_ID}/items/{MODEL_ID}/getDefinition"


def test_a_definition_read_keeps_the_budget_reserve(
    fabric: FakeFabric, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The definition read is a read of a write (#228 on #80): it spends one
    call above the reserve, and at the reserve it is refused (`budget`)
    before any call. The budget never goes below its reserve. A revert of the
    reserve check in `read_definition` sends the second POST, or raises the
    budget error in place of the gate's refusal."""
    keep = budget_ledger.RESERVE
    # 2 calls above the reserve: the update spends one, the first read one.
    budget = fabric_client.RateBudget("defread", limit=keep + 2)
    connection, _ = landed_connection(fabric, monkeypatch, budget)
    assert connection.read(GOOD).status == 200
    assert budget.remaining() == keep
    with pytest.raises(gate.GateRefused) as refusal:
        connection.read(GOOD)
    assert refusal.value.reason == gate.REFUSED_BUDGET
    assert fabric.posts == [(f"POST {GOOD}", b"")]
    assert budget.remaining() == keep
    # The deploy verify lets the budget refusal through, so the gate ends
    # the verify (`BUDGET_SPENT`); any other refusal is an unmet line.
    write = deploy_write.Deploy.__new__(deploy_write.Deploy)
    for why, raised in [(gate.REFUSED_BUDGET, True), (cli_gate.REFUSED_READ, False)]:

        def refused(path: str, why: str = why) -> Any:
            raise gate.GateRefused(why, "no")

        if raised:
            with pytest.raises(gate.GateRefused):
                write._datasource("model Sales", MODEL_ID, DEV_ID, refused, None)
        else:
            unmet = write._datasource("model Sales", MODEL_ID, DEV_ID, refused, None)
            assert unmet == [
                f"model Sales has a static datasource (its definition could not "
                f"be read: {why})"
            ]


def test_a_definition_read_reads_the_profile_from_disk_again(
    fabric: FakeFabric, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The v0.7 audit, F2 on #80: the definition POST is refused when the
    profile on disk changed after the send (writes off, read-only, another
    stage or account), before any call. A revert of `recheck_profile` in
    `read_definition` sends the POST."""
    edits = [
        ({"writes": {"prod": PROD_ID}}, gate.REFUSED_SWITCH),
        ({"read_only": True}, gate.REFUSED_READ_ONLY),
        ({"stage": {DEV_ID: "test"}}, gate.REFUSED_DRIFT),
        ({"microsoft_account": OTHER_ACCOUNT}, gate.REFUSED_DRIFT),
    ]
    for edit, reason in edits:
        save(make_profile())
        connection, _ = landed_connection(fabric, monkeypatch)
        save(replace(make_profile(), **edit))
        with pytest.raises(gate.GateRefused) as refusal:
            connection.read(GOOD)
        assert refusal.value.reason == reason, edit
        assert fabric.posts == [], edit
    # The check runs after the budget call of the read, right before its
    # POST: an edit that lands in that call is seen too.
    save(make_profile())
    armed: list[bool] = []

    def edit_in_budget() -> None:
        if armed:
            save(replace(make_profile(), writes={}))

    connection, _ = landed_connection(fabric, monkeypatch, Hooked(edit_in_budget))
    armed.append(True)
    with pytest.raises(gate.GateRefused) as refusal:
        connection.read(GOOD)
    assert refusal.value.reason == gate.REFUSED_SWITCH
    assert fabric.posts == []


#: A tenant that is not the profile's.
OTHER_TENANT = "aaaaaaaa-aaaa-aaaa-aaaa-00000000000b"

#: A token swapped after the send landed: (its tenant, its user, the reason).
SWAPPED_TOKENS = [
    (gate.PLACEHOLDER_TENANT, OTHER_ACCOUNT, gate.REFUSED_ACCOUNT),
    (gate.PLACEHOLDER_TENANT, None, gate.REFUSED_ACCOUNT),
    (OTHER_TENANT, ACCOUNT, gate.REFUSED_SESSION),
]


@pytest.mark.parametrize(
    ("tid", "upn", "reason"), SWAPPED_TOKENS, ids=["other user", "no user", "tenant"]
)
def test_a_definition_read_refuses_a_token_of_another_user_or_tenant(
    fabric: FakeFabric,
    monkeypatch: pytest.MonkeyPatch,
    tid: str,
    upn: str | None,
    reason: str,
) -> None:
    """The definition POST checks the token as a send does (#155 on #80):
    its user must be the profile's account and its `tid` the profile's
    tenant, else it is refused before the call. A revert of the user check
    in `read_definition` sends the POST with the other user's token."""
    connection, session = landed_connection(fabric, monkeypatch)
    session.http.headers["Authorization"] = f"Bearer {token_for(tid, upn)}"
    with pytest.raises(gate.GateRefused) as refusal:
        connection.read(GOOD)
    assert refusal.value.reason == reason
    assert fabric.posts == []


# -- the send ---------------------------------------------------------------


def test_confirm_sends_the_plan_verifies_and_journals_it(
    repo: Path, fabric: FakeFabric
) -> None:
    """The hash `--plan` printed runs once: the plan again, the sends in
    deploy order (notebook, pipeline, model, report), the verify, `done`.
    The journal keeps the commit. One `fs` activity row per item: `fs logs`
    shows it, with the commit, the env, the verify and the actor. The hash
    is used up."""
    plan_hash = planned(repo)
    result = confirm(repo, plan_hash)
    assert result.exit_code == 0, result.output + result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "done" and len(body["journal_ids"]) == 4
    base = f"POST /workspaces/{DEV_ID}/items"
    assert sent(fabric) == [
        f"{base}/{NOTEBOOK_ID}/updateDefinition", base,
        f"{base}/{MODEL_ID}/updateDefinition", base,
    ]  # fmt: skip
    assert f"{base}/{MODEL_ID}/getDefinition" in [p for p, _ in fabric.posts]
    rows = journal()
    assert {row["status"] for row in rows} == {"done"}
    assert json.loads(rows[0]["new_value"])["commit"] == HEAD
    assert json.loads(rows[0]["old_value"])["commit"] == "none"
    logs = json.loads(runner.invoke(app, ["--json", "logs", "acme"]).stdout)
    events = sorted(logs["events"], key=lambda e: e["model"])
    assert [(e["model"], e["source"], e["inferred"], e["action"]) for e in events] == [
        ("Load Orders", "fs", False, "publish"), ("Nightly", "fs", False, "publish"),
        ("Sales", "fs", False, "publish"), ("Sales Overview", "fs", False, "publish"),
    ]  # fmt: skip
    model = events[2]
    assert model["item_id"] == MODEL_ID and model["who"] == "operator@example.invalid"
    assert {k: model["detail"][k] for k in ("commit", "env", "verify")} == {
        "commit": HEAD[:12], "env": "dev", "verify": "ok"
    }  # fmt: skip
    assert {e["item_id"] for e in events} >= {NEW_IDS[0], NEW_IDS[1]}
    again = confirm(repo, plan_hash)
    assert again.exit_code == 2
    assert json.loads(again.stdout)["unanswered"] == ["plan-hash"]
    assert len(activity.query(profile="acme")) == 4 and len(journal()) == 4


#: Each way `--confirm` refuses before a send: (the arguments after the
#: scope, with `HASH` for the hash `--plan` printed, `unanswered`, words).
REFUSED_CONFIRMS = [
    (["--confirm", "--plan-hash", "HASH"], "plan-hash", "the plan changed"),
    (["--confirm", "--plan-hash", "0" * 16], "plan-hash", "no plan has this hash"),
    (["--confirm"], "confirm", "no terminal"),
    (["--plan-hash", "HASH"], "command", "--confirm"),
    (["--plan", "--confirm"], "usage", "not both"),
]


@pytest.mark.parametrize(
    ("args", "reason", "words"), REFUSED_CONFIRMS, ids=[r[2] for r in REFUSED_CONFIRMS]
)
def test_a_stale_plan_or_hash_sends_nothing(
    repo: Path, fabric: FakeFabric, args: list[str], reason: str, words: str
) -> None:
    """A file changed after `--plan` is another digest: the hash is refused
    and nothing is sent. So is an unknown hash, `--confirm` with no terminal
    and no hash (it prints a new hash, exit 2), a hash with no `--confirm`,
    and `--plan` with `--confirm`."""
    plan_hash = planned(repo)
    content = repo / "Nightly.DataPipeline" / "pipeline-content.json"
    content.write_text('{"properties": {"activities": []}}')
    filled = [plan_hash if arg == "HASH" else arg for arg in args]
    result = deploy(SCOPE, *filled, "--path", str(repo))
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["unanswered"] == [reason]
    assert words in body["error"]
    assert fabric.posts == [] and journal() == []


def test_a_202_is_waited_on_and_a_create_takes_its_id_from_the_result(
    repo: Path, fabric: FakeFabric
) -> None:
    """Each send answers `202`: the operation is read until it ends, a
    create reads its result (the new item and its id), and the definition
    read waits the same way. An operation that does not succeed is unmet."""
    fabric.lro = True
    result = confirm(repo, planned(repo))
    assert result.exit_code == 0, result.output + result.stderr
    ops = [path for path in fabric.reads if "/operations/" in path]
    assert f"/operations/{OP.format(n=1)}/result" in ops
    events = activity.query(profile="acme")
    assert {e.model: e.item_id for e in events}["Nightly"] == NEW_IDS[0]
    fabric.ends = "Failed"
    repo2 = materialize(repo.parent / "again")
    failed = confirm(repo2, planned(repo2))
    assert failed.exit_code == 2
    assert "the operation ended Failed, Boom" in failed.stderr


def test_a_202_waits_its_retry_after_then_backs_off(
    repo: Path, fabric: FakeFabric, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live, v1.0: a deploy read each operation at once, then every 10 s,
    and two deploys spent much of the hourly budget. The first status read
    now waits the `Retry-After` of the `202`, and each wait after it is at
    least that long and doubles, up to 60 s."""
    slept: list[float] = []

    def tick(seconds: float) -> None:
        slept.append(seconds)
        fabric.clock += seconds

    monkeypatch.setattr(deploy_write, "real_sleep", tick)
    fabric.lro = True
    first = f"/operations/{OP.format(n=0)}"
    rows = [
        # (Retry-After, seconds an operation runs, status reads of the first
        #  operation, its waits). The sends go out one after another before
        #  the verify, so the operations after the first one ended by then.
        ("20", 15.0, 1, [20.0]),
        ("20", 45.0, 3, [20.0, 20.0, 40.0]),
        ("0", 12.0, 3, [10.0, 20.0]),
    ]
    for retry_after, seconds, reads, waits in rows:
        fabric.retry_after, fabric.op_seconds = retry_after, seconds
        fabric.reads.clear()
        fabric.results.clear()
        slept.clear()
        result = confirm(repo, planned(repo))
        assert result.exit_code == 0, result.output + result.stderr
        assert fabric.reads.count(first) == reads, (retry_after, seconds)
        assert slept[: len(waits)] == waits, (retry_after, seconds)
        repo = materialize(repo.parent / f"again-{retry_after}-{int(seconds)}")


def part(path: str, payload: str) -> dict[str, str]:
    return {"path": path, "payload": payload, "payloadType": "InlineBase64"}


#: An item id the tenant may claim for a create, not the one it lists.
LIED_ID = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000ff"
STATIC_TABLE = part("definition/tables/Orders.tmdl", b64("table Orders\n"))

#: Each postcondition of #113 decision 4 that the tenant can fail:
#: (id, the fake's settings, the words of the failure, publish rows written).
UNMET = [
    ("duplicate", {"copies": 2},
     "one pipeline named Nightly (the workspace holds 2)", 4),
    ("dynamic datasource", {"read_back": DYNAMIC},
     "model Sales has a static datasource (definition/tables/Orders.tmdl: "
     "partition Orders/Orders calls Sql.Database with a dynamic server", 4),
    ("no model part", {"read_back": [part("definition.pbism", b64("{}"))]},
     "model Sales has a static datasource (its definition held no model parts)",
     4),
    ("bad base64", {"read_back": [part("model.bim", "not base64!")]},
     "(its definition held no model parts)", 4),
    ("bad utf-8", {"read_back": [part("model.bim", "//79")]},
     "(its definition held no model parts)", 4),
    ("one part unread", {"read_back": [STATIC_TABLE, part("x.tmdl", "//79")]},
     "(its definition held a model part that is not base64 UTF-8 text)", 4),
    ("created id lied (201)", {"lie": LIED_ID},
     f"pipeline Nightly was created with the id the tenant gave ({LIED_ID})", 4),
    ("created id lied (202)", {"lie": LIED_ID, "lro": True},
     f"pipeline Nightly was created with the id the tenant gave ({LIED_ID})", 4),
    ("operation never ends", {"lro": True, "ends": "Running"},
     "notebook Load Orders was sent (still running after 10 minutes)", 4),
    ("202 with no operation", {"lro": True, "no_operation": True},
     "notebook Load Orders was sent (the tenant named no operation to wait on)",
     4),
    # A step the tenant refused published nothing: no `publish` row.
    ("send refused", {"status": 409}, "the tenant answered status 409", 0),
]  # fmt: skip


@pytest.mark.parametrize(
    ("settings", "words", "published"),
    [row[1:] for row in UNMET],
    ids=[row[0] for row in UNMET],
)
def test_each_unmet_postcondition_exits_2_with_rollback_guidance(
    repo: Path,
    fabric: FakeFabric,
    settings: dict[str, Any],
    words: str,
    published: int,
) -> None:
    """Each exits 2, keeps the rows of the steps the tenant took `sent`
    (never `done`), names what was not seen, and gives the rollback line on
    stderr and as `rollback` in the `--json` object. The activity rows of
    the items the tenant took say `verify failed`; a refused step has none."""
    for name, value in settings.items():
        setattr(fabric, name, value)
    result = confirm(repo, planned(repo))
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["unanswered"] == ["write"]
    assert words in body["error"]
    rollback = "rollback: no earlier fs deploy of this workspace"
    assert body["rollback"].startswith(rollback)
    assert rollback in result.stderr
    assert "done" not in {row["status"] for row in journal()}
    events = activity.query(profile="acme")
    assert len(events) == published
    assert all(e.detail["verify"] == "failed" for e in events)


@pytest.mark.parametrize(
    ("deploy_map", "env"),
    [({"qa": DEV_ID}, "qa"), ({}, "dev"), ({"qa": PROD_ID}, "dev")],
    ids=["deploy env", "no deploy env: the stage", "an env of another workspace"],
)
def test_the_env_is_the_deploy_env_of_the_workspace_else_its_stage(
    deploy_map: dict[str, str], env: str
) -> None:
    profile = make_profile(deploy=deploy_map)
    assert deploy_cmd.env_of(gate.Target(profile, "dev")) == env


#: Ids a tenant may hand back that are no UUID: (id, the value).
NOT_IDS = [
    ("secret", "apiKey=tenant-secret"),
    ("url", "https://evil.invalid/x?code=1"),
    ("email", "someone@example.invalid"),
    ("control", "id\x1b[31mred\x07"),
    ("long", "x" * 5000),
]


def leaked(value: str, result: Any) -> list[str]:
    """Where `value` shows: the output, the write journal, the activity."""
    places = {
        "output": result.stdout + result.stderr,
        "journal": json.dumps(journal()),
        "activity": json.dumps([e.to_dict() for e in activity.query()]),
    }
    return [name for name, text in places.items() if value in text]


@pytest.mark.parametrize(
    "value", [v for _, v in NOT_IDS], ids=[name for name, _ in NOT_IDS]
)
def test_a_created_id_that_is_no_uuid_is_never_echoed(
    repo: Path, fabric: FakeFabric, value: str
) -> None:
    """A create that answers with an id that is no UUID is unmet, and the
    line says `not a valid id`: the value is in no output, no journal row and
    no activity row."""
    fabric.lie = value
    result = confirm(repo, planned(repo))
    assert result.exit_code == 2
    assert deploy_write.CREATED_ID.format(
        label="pipeline Nightly", item_id=deploy_write.NOT_AN_ID
    ) in json.loads(result.stdout)["error"]
    assert leaked(value, result) == []


@pytest.mark.parametrize(
    "value", [v for _, v in NOT_IDS], ids=[name for name, _ in NOT_IDS]
)
def test_an_item_list_id_that_is_no_uuid_stops_the_plan(
    repo: Path, fabric: FakeFabric, value: str
) -> None:
    """A list id goes into a request path, the plan, the journal and the
    activity log: one that is no UUID stops the plan (exit 2, `read`), nothing
    is sent, no hash is issued, and the value is never echoed."""
    fabric.rows[1]["id"] = value
    for args in (["--plan"], ["--confirm"]):
        result = deploy(SCOPE, *args, "--path", str(repo))
        assert result.exit_code == 2, args
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["read"], args
        assert "holds an id that is not a UUID" in body["error"]
        assert "plan_hash" not in body
        assert leaked(value, result) == [], args
    assert fabric.posts == []


def test_the_rollback_names_the_last_deployed_commit(
    repo: Path, fabric: FakeFabric, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a deploy of commit A, a deploy of commit B that fails its
    verify points back at A."""
    assert confirm(repo, planned(repo)).exit_code == 0
    later = "b" * 40
    monkeypatch.setattr(
        deploy_write, "read_git_state", lambda root: replace(clean(root), head=later)
    )
    (repo / "Nightly.DataPipeline" / "pipeline-content.json").write_text("{}")
    fabric.read_back = DYNAMIC
    result = confirm(repo, planned(repo), json_mode=False)
    assert result.exit_code == 2
    assert f"rollback: check out commit {HEAD[:12]}" in result.stderr
    assert f"fs deploy {SCOPE} --plan" in result.stderr


def test_a_logical_id_is_swapped_or_the_item_waits_for_the_next_plan(
    repo: Path, fabric: FakeFabric
) -> None:
    """The pipeline names the notebook by its logicalId: sent with the
    notebook's id. When this deploy creates the notebook, the pipeline is
    not sent: a `⚠` row, and the done line names the second plan. The same
    for a report whose model is new: models land first, reports next time."""
    plan_hash = planned(repo)
    assert confirm(repo, plan_hash).exit_code == 0
    pipeline = next(c for p, c in fabric.posts if p.endswith("/items")
                    and b"DataPipeline" in c)  # fmt: skip
    parts = json.loads(pipeline)["definition"]["parts"]
    content = next(p for p in parts if p["path"] == "pipeline-content.json")
    text = base64.b64decode(content["payload"]).decode()
    assert NOTEBOOK_ID in text and "0000000000c3" not in text
    # `.platform` is never swapped.
    platform = next(p for p in parts if p["path"] == ".platform")
    on_disk = (repo / "Nightly.DataPipeline" / ".platform").read_bytes()
    assert base64.b64decode(platform["payload"]) == on_disk
    assert LOGICAL_SWAP.format(
        label="pipeline Nightly", other="notebook Load Orders", item_id=NOTEBOOK_ID
    ) in json.loads(deploy(SCOPE, "--plan", "--path", str(repo)).stdout)["warnings"]
    # A new workspace: the notebook and the model are created now.
    fresh = FakeFabric(rows=[r for r in cloud_rows() if r["type"] == "Lakehouse"])
    fabric.__dict__.update(fresh.__dict__)
    other = materialize(repo.parent / "fresh")
    body = json.loads(deploy(SCOPE, "--plan", "--path", str(other)).stdout)
    assert [i["name"] for i in body["items"]] == ["Load Orders", "Sales"]
    assert WAITS_FOR.format(
        label="pipeline Nightly", other="notebook Load Orders"
    ) in body["warnings"]
    assert WAITS.format(name="Sales Overview", model="Sales") in body["warnings"]
    done = confirm(other, body["plan_hash"], json_mode=False)
    assert done.exit_code == 0, done.output + done.stderr
    assert f"next: `fs deploy {SCOPE} --plan`" in done.stdout
    assert [p.split("/")[-1] for p in sent(fabric)] == ["items", "items"]
