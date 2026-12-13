"""The write gate (#145, ADR 0001 §7, ADR 0004 §5).

One `test` write type, `LabelWrite`, runs the whole gate on a fake tenant: an
`httpx.MockTransport` behind the real send step, reached through the session
factory of `cli/gate.py`. Nothing here sends a request.
"""

from __future__ import annotations

import base64
import inspect
import json
import re
import shutil
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from conftest import (
    LIVE_PROFILE_ENV,
    LIVE_TENANT_ENV,
    check_live_owner_tenant,
    require_own_tenant_profile,
)
from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import gate, state
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.fabric import client as fabric_client_mod
from fabricsensei.fabric import send as send_step
from fabricsensei.fabric.client import FabricClient, RestError, budget_for

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_CONFIG = ROOT / "tests" / "fixtures" / "config" / "profiles.yml"
DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
OTHER_ID = "00000000-0000-0000-0000-0000000000b0"
#: A tenant id in the shape of a real one. No test profile opts in for it.
REAL_LOOKING = "11111111-2222-3333-4444-555555555555"
#: A fictional owner tenant, for the tests of the live gate: the real one is
#: in a private file and never in a test.
FICTIONAL_OWNER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

runner = CliRunner()


# -- the fake tenant and the test write type ------------------------------


@dataclass
class FakeTenant:
    """One item with a label. A POST under its path sets the label."""

    label: str = "old"
    etag: int = 1
    status: int = 200
    #: Answer 200 and change nothing: a write the verify must catch.
    deaf: bool = False
    #: The transport fails: a send that raises.
    explode: bool = False
    #: The POST, counted from 1, that answers 500.
    fail_post: int = 0
    posts: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    #: The bodies the tenant got, as bytes.
    bodies: list[bytes] = field(default_factory=list)
    #: The journal status of the newest row at the moment a request arrived.
    journal_at_send: list[str] = field(default_factory=list)
    #: The `x-ms-operation-id` the tenant answers with.
    op: str = "op-1"

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.explode:
            raise httpx.ConnectError("the fake tenant is down")
        self.posts.append(f"{request.method} {request.url.path}")
        self.bodies.append(request.content)
        rows = journal()
        self.journal_at_send.append(rows[-1]["status"] if rows else "")
        status = 500 if len(self.posts) == self.fail_post else self.status
        if status == 200 and not self.deaf:
            self.label = json.loads(request.content)["label"]
            self.etag += 1
        headers = {"Location": "/operations/op-1", "x-ms-operation-id": self.op}
        return httpx.Response(status, headers=headers)

    def read(self, path: str) -> dict[str, Any]:
        self.reads.append(path)
        return {"label": self.label, "etag": self.etag}

    def http(
        self,
        tid: str | None = gate.PLACEHOLDER_TENANT,
        upn: str | None = None,
        **options: Any,
    ) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            headers={"Authorization": f"Bearer {token_for(tid, upn or ACCOUNT)}"},
            **options,
        )


#: The account of the test profiles, and the user of `token_for` (#155).
ACCOUNT = "operator@example.invalid"
#: Another user of the same tenant.
OTHER_ACCOUNT = "other@example.invalid"


def token_for(tid: str | None, upn: str | None = ACCOUNT) -> str:
    """A fake bearer token built here: a header, claims and no signature. It
    holds no secret; the gate only reads its `tid` and `upn` claims."""

    def part(value: dict[str, Any]) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(value).encode())
        return raw.rstrip(b"=").decode()

    claims: dict[str, Any] = {} if tid is None else {"tid": tid}
    if upn is not None:
        claims["upn"] = upn
    return f"{part({'alg': 'none'})}.{part(claims)}.unsigned"


@dataclass
class LabelWrite:
    """The `test` write type: set the label of one item. A real write type
    (#76, #147, #148) is this size. The fields after `label` play attacks
    and failures; none of them is a parameter."""

    label: str
    steps: int = 1
    into: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    raw_body: bytes | None = None
    verify_raises: bool = False
    operation: str = "test.label"
    seen: list[tuple[gate.Sent, ...]] = field(default_factory=list)

    @property
    def params(self) -> dict[str, Any]:
        return {"item": "Sales", "label": self.label}

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        path = f"/workspaces/{target.workspace_id}/items/Sales"
        now = read(path)
        into = f"/workspaces/{self.into or target.workspace_id}/items/Sales"
        body: Any = self.raw_body or {"label": self.label, **self.extra}
        return gate.Draft(
            does="set the label of Sales",
            changes=(gate.Change("label", now["label"], self.label),),
            requests=tuple(
                gate.WriteRequest("POST", f"{into}/label", body)
                for _ in range(self.steps)
            ),
            postconditions={"label": self.label},
            revision=str(now["etag"]),
        )

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> list[str]:
        self.seen.append(sent)
        if self.verify_raises:
            raise RuntimeError("the read back failed")
        now = read(f"/workspaces/{plan.target.workspace_id}/items/Sales")
        return [] if now["label"] == plan.draft.postconditions["label"] else ["label"]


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


def save(profile: Profile) -> Profile:
    """The gate reads the profile again before the send: it must be stored."""
    store = ProfileStore()
    store.profiles[profile.name] = profile
    store.save()
    return profile


def journal() -> list[dict[str, Any]]:
    with state.state() as db:
        rows = db.execute("SELECT * FROM write_journal ORDER BY id").fetchall()
    return [dict(row) for row in rows]


@dataclass
class Wire:
    """The session factory of `cli/gate.py`, on a fake tenant."""

    tenant: FakeTenant = field(default_factory=FakeTenant)
    #: The `tid` claim of the token the client sends. `None`: no claim.
    tid: str | None = gate.PLACEHOLDER_TENANT
    #: More options of the client: `auth`, `follow_redirects`.
    options: dict[str, Any] = field(default_factory=dict)
    opened: list[str] = field(default_factory=list)
    #: The call budget of the session. `None`: a fake tenant with no budget.
    budget: Any = None
    sessions: list[cli_gate.Session] = field(default_factory=list)
    #: The user the token of the next session is for.
    upn: str = ACCOUNT
    #: Whether a workspace is "My workspace". `None`: no such check.
    personal: Any = None

    def open(self, profile: Profile) -> cli_gate.Session:
        self.opened.append(profile.name)
        session = cli_gate.Session(
            http=self.tenant.http(self.tid, self.upn, **self.options),
            read=self.tenant.read,
            budget=self.budget,
            personal=self.personal,
        )
        self.sessions.append(session)
        return session


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    wired = Wire()
    monkeypatch.setattr(cli_gate, "open_session", wired.open)
    return wired


def run(
    write: LabelWrite | None = None,
    *,
    workspace: str = "dev",
    profile: Profile | None = None,
    **options: Any,
) -> int:
    target = gate.Target(save(profile or make_profile()), workspace)
    options.setdefault("json_mode", False)
    options.setdefault("interactive", False)
    return cli_gate.run_write(write or LabelWrite("new"), target, **options)


def plan_of(
    tenant: FakeTenant, write: LabelWrite | None = None, **kw: Any
) -> gate.Plan:
    target = gate.Target(save(make_profile(**kw)), "dev")
    return gate.make_plan(write or LabelWrite("new"), target, tenant.read)


def connect_to(tenant: FakeTenant):
    """`gate.execute`'s `connect`, on a fake tenant, through the real send
    step."""

    def connect(target: gate.Target) -> gate.Connection:
        def send(request: gate.WriteRequest, ready: Any) -> gate.Sent:
            ready()  # the gate's last checks, as `cli/gate.py` runs them
            return send_step.send_write(
                tenant.http(),
                request,
                workspace_id=target.workspace_id,
                tenant_id=target.profile.tenant_id,
            )

        return gate.Connection(read=tenant.read, transmit=send)

    return connect


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What the person types, in order. A callable is run while the prompt
    waits, and its answer is typed. An unexpected question fails."""
    queue: list[Any] = []

    def fake_ask(text: str, **_: Any) -> str:
        assert queue, f"the gate asked {text!r}, and no answer was planned"
        answer = queue.pop(0)
        return answer() if callable(answer) else answer

    monkeypatch.setattr(cli_gate, "ask", fake_ask)
    return queue


# -- the checks before the plan --------------------------------------------


def test_the_checks_run_before_any_read_opt_in_first(wire: Wire) -> None:
    """The write opt-in is checked before the flag and the switch. A refusal
    opens no session, reads and sends nothing. The session is built from the
    profile, for its tenant and no other."""
    ok = {"tid": gate.PLACEHOLDER_TENANT}
    rows = [
        # (profile overrides, workspace, the client, the refusal)
        # No opt-in, an opt-in for another tenant, and a profile moved to
        # another tenant after its opt-in.
        ({"writes_allowed_tenant": ""}, "dev", ok, gate.REFUSED_TENANT),
        ({"writes_allowed_tenant": REAL_LOOKING}, "dev", ok, gate.REFUSED_TENANT),
        ({"tenant_id": REAL_LOOKING}, "dev", ok, gate.REFUSED_TENANT),
        ({"tenant_id": REAL_LOOKING, "read_only": True, "writes": {}}, "dev",
         ok, gate.REFUSED_TENANT),
        ({"writes_allowed_tenant": "", "read_only": True, "writes": {}}, "dev",
         ok, gate.REFUSED_TENANT),
        ({"read_only": True}, "dev", ok, gate.REFUSED_READ_ONLY),
        ({"read_only": True, "writes": {}}, "dev", ok, gate.REFUSED_READ_ONLY),
        ({}, "nope", ok, gate.REFUSED_WORKSPACE),
        ({"writes": {}}, "dev", ok, gate.REFUSED_SWITCH),
        # A relink to another workspace turns the switch off.
        ({"writes": {"dev": OTHER_ID}}, "dev", ok, gate.REFUSED_SWITCH),
        # A client that opted in, and a token for another tenant, a token
        # with no `tid`, or a client with an auth flow of its own.
        ({}, "dev", {"tid": REAL_LOOKING}, gate.REFUSED_SESSION),
        ({}, "dev", {"tid": None}, gate.REFUSED_SESSION),
        ({}, "dev", {**ok, "options": {"auth": lambda r: r}}, gate.REFUSED_SESSION),
        # "My workspace": refused before the plan, in plain words, with no
        # read and no send (a narrowing of #243; `/myorg/` is no send path).
        ({}, "dev", {**ok, "personal": lambda ws: ws == DEV_ID},
         cli_gate.REFUSED_PERSONAL),
    ]  # fmt: skip
    after_session = {gate.REFUSED_SESSION, cli_gate.REFUSED_PERSONAL}
    for overrides, workspace, client, reason in rows:
        wire.tenant, wire.opened = FakeTenant(), []
        wire.tid, wire.options = client["tid"], client.get("options", {})
        wire.personal = client.get("personal")
        profile = make_profile(**overrides)
        if reason not in after_session:
            with pytest.raises(gate.GateRefused) as refused:
                gate.check(gate.Target(profile, workspace))
            assert refused.value.reason == reason, overrides
        assert run(workspace=workspace, profile=profile, json_mode=True) == 2
        assert wire.opened == ([] if reason not in after_session else ["acme"])
        assert (wire.tenant.reads, wire.tenant.posts) == ([], []), overrides
    wire.personal = lambda ws: True
    with pytest.raises(gate.GateRefused) as refused:
        cli_gate.connect(gate.Target(save(make_profile()), "dev"))
    assert refused.value.reason == cli_gate.REFUSED_PERSONAL
    assert refused.value.message == (
        "fs does not write to My workspace — nothing was sent."
    )
    wire.personal = None
    assert journal() == []
    # The send step checks the token again, before each request.
    request = gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/items/Sales/label")
    for tid in (REAL_LOOKING, None):
        with pytest.raises(ValueError, match="not for the target tenant"):
            send_step.send_write(
                FakeTenant().http(tid), request, workspace_id=DEV_ID,
                tenant_id=gate.PLACEHOLDER_TENANT,
            )  # fmt: skip


def test_my_workspace_is_refused_closed_before_any_read_or_send(wire: Wire) -> None:
    """Only a trusted list read now that names the target with a shared type
    lets a write go on (Codex round 2 of #243). A list that fails, a list
    without the target, and a target a cached list calls shared while the
    tenant says `Personal` each refuse before the plan: no read, no send."""
    from fabricsensei.fabric.client import FabricClient

    unknown = "fs could not tell whether this is My workspace — nothing was sent."
    mine = "fs does not write to My workspace — nothing was sent."
    shared = [{"id": DEV_ID, "type": "Workspace"}]
    rows = [
        # (cached list or None, list status, the list now, the refusal or "")
        (None, 500, shared, unknown),
        (None, 200, [{"id": OTHER_ID, "type": "Workspace"}], unknown),
        (shared, 200, [{"id": DEV_ID, "type": "Personal"}], mine),
        (None, 200, [{"id": DEV_ID, "type": ["Workspace"]}], unknown),
        (None, 200, shared, ""),
    ]  # fmt: skip
    profile = save(make_profile())

    def reader(status: int, listed: list[dict[str, Any]]) -> FabricClient:
        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"value": listed})

        return FabricClient(
            profile,
            fresh=True,
            transport=httpx.MockTransport(handle),
            token_provider=lambda: "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL",
            sleep=lambda seconds: None,
        )

    for cached, status, listed, refusal in rows:
        if cached is not None:
            with reader(200, cached) as primer:
                assert primer.personal_workspace(DEV_ID) is False
        wire.tenant = FakeTenant()
        with reader(status, listed) as client:
            wire.personal = client.personal_workspace
            if refusal:
                with pytest.raises(gate.GateRefused) as refused:
                    cli_gate.connect(gate.Target(profile, "dev"))
                assert refused.value.reason == cli_gate.REFUSED_PERSONAL
                assert refused.value.message == refusal, listed
            else:
                cli_gate.connect(gate.Target(profile, "dev"))
        assert (wire.tenant.reads, wire.tenant.posts) == ([], []), listed
    wire.personal = None


def test_the_my_workspace_check_runs_after_the_token_user_and_before_the_plan(
    wire: Wire,
) -> None:
    """The order in `connect`: the token user check (#223) refuses first, and
    the My workspace check is not asked. With the right user, the My
    workspace check refuses before any plan read. Moving the check above the
    user check, or below the plan, fails this test."""
    asked: list[str] = []

    def personal(workspace_id: str) -> bool:
        asked.append(workspace_id)
        return True

    profile = save(make_profile())
    rows = [
        # (the user of the token, the refusal, the My workspace check asked)
        (OTHER_ACCOUNT, cli_gate.REFUSED_ACCOUNT, []),
        (ACCOUNT, cli_gate.REFUSED_PERSONAL, [DEV_ID]),
    ]  # fmt: skip
    for upn, reason, seen in rows:
        wire.tenant, wire.upn, wire.personal = FakeTenant(), upn, personal
        asked.clear()
        with pytest.raises(gate.GateRefused) as refused:
            cli_gate.connect(gate.Target(profile, "dev"))
        assert refused.value.reason == reason, upn
        assert asked == seen, upn
        assert (wire.tenant.reads, wire.tenant.posts) == ([], []), upn
    wire.upn, wire.personal = ACCOUNT, None


def test_the_gate_holds_no_tenant_list() -> None:
    """The code holds no list of tenants (#145): a write is allowed by the
    client's own opt-in, so the gate has no allow-list and no owner id."""
    for name in ("ALLOWED_TENANTS", "OWNER_TENANT"):
        assert not hasattr(gate, name), name
    assert set(gate.PLACEHOLDER_TENANT.replace("-", "")) == {"a"}


def test_writes_are_allowed_only_by_the_opt_in_for_the_tenant_the_client_is_on(
) -> None:
    """Step 1 reads the profile's opt-in: no opt-in, an opt-in for another
    tenant, a part of the id, or a tenant id changed after the opt-in are
    refused with the reason `tenant`, and a message that names the fix. The
    same id in any case or padding is allowed. No list in the code decides."""
    rows = [
        # (the profile's tenant id, its opt-in, refused)
        (gate.PLACEHOLDER_TENANT, gate.PLACEHOLDER_TENANT, False),
        (gate.PLACEHOLDER_TENANT, f" {gate.PLACEHOLDER_TENANT.upper()} ", False),
        (REAL_LOOKING, REAL_LOOKING, False),
        (gate.PLACEHOLDER_TENANT, "", True),
        (gate.PLACEHOLDER_TENANT, REAL_LOOKING, True),
        (gate.PLACEHOLDER_TENANT, gate.PLACEHOLDER_TENANT[:-1], True),
        # The tenant id changed after the opt-in: off, with no other path.
        (REAL_LOOKING, gate.PLACEHOLDER_TENANT, True),
    ]
    for index, (tid, opted, refused) in enumerate(rows):
        profile = make_profile(tenant_id=tid, writes_allowed_tenant=opted)
        try:
            gate.check(gate.Target(profile, "dev"))
            reason = None
        except gate.GateRefused as error:
            reason = error.reason
            assert error.message == (
                "acme: writes are not allowed for this client — a person "
                "allows them with `fs clients edit acme --allow-writes "
                "<tenant-id>`."
            ), f"row {index}"
        assert reason == (gate.REFUSED_TENANT if refused else None), f"row {index}"
    # A profile with no opt-in at all is refused: the default is off.
    bare = Profile(
        name="acme",
        tenant_id=gate.PLACEHOLDER_TENANT,
        client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        microsoft_account=ACCOUNT,
        workspace_map={"dev": DEV_ID},
        writes={"dev": DEV_ID},
        read_only=False,
    )
    with pytest.raises(gate.GateRefused) as refused:
        gate.check(gate.Target(bare, "dev"))
    assert refused.value.reason == gate.REFUSED_TENANT


@pytest.fixture
def fictional_owner(monkeypatch: pytest.MonkeyPatch) -> str:
    """The owner tenant of the live gate, made fictional for a test: the real
    one is in a private file that `conftest.owner_tenant` reads."""
    module = sys.modules[check_live_owner_tenant.__module__]
    monkeypatch.setattr(module, "owner_tenant", lambda: FICTIONAL_OWNER)
    return FICTIONAL_OWNER


def test_the_owner_tenant_of_the_live_gate_comes_from_the_private_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`conftest.owner_tenant` reads the one line of the private file. A
    build without that file (the public one) knows no owner, so no live test
    runs there: the env names a tenant, and the gate still refuses."""
    module = sys.modules[check_live_owner_tenant.__module__]
    private = tmp_path / "leakwords.py"
    monkeypatch.setattr(module, "OWNER_TENANT_FILE", private)
    assert module.owner_tenant() == ""
    live = SimpleNamespace(
        node=SimpleNamespace(get_closest_marker=lambda _: pytest.mark.live.mark)
    )
    monkeypatch.setenv(LIVE_TENANT_ENV, FICTIONAL_OWNER)
    with pytest.raises(pytest.fail.Exception):
        check_live_owner_tenant(live)
    private.write_text(
        f'TERMS = ()\nOWNER_TENANT = "{FICTIONAL_OWNER.upper()}"\n', encoding="utf-8"
    )
    assert module.owner_tenant() == FICTIONAL_OWNER
    check_live_owner_tenant(live)


def test_a_live_test_runs_on_the_owner_tenant_only(
    monkeypatch: pytest.MonkeyPatch, fictional_owner: str
) -> None:
    """The live gate (`conftest.require_own_tenant_profile`) takes the
    owner's tenant and no other: `FS_LIVE_TENANT` and the profile's tenant
    must both be the owner's, or the live test fails. The fictional owner and
    profile store stand in for the real ones; nothing here is live."""
    owner = fictional_owner
    rows = [
        # (FS_LIVE_TENANT, the profile's tenant, runs)
        (gate.PLACEHOLDER_TENANT, gate.PLACEHOLDER_TENANT, False),
        (REAL_LOOKING, REAL_LOOKING, False),
        (owner, gate.PLACEHOLDER_TENANT, False),
        (gate.PLACEHOLDER_TENANT, owner, False),
        (owner, owner, True),
        (owner.upper(), owner, True),
    ]
    monkeypatch.setenv(LIVE_PROFILE_ENV, "acme")
    for index, (env_tenant, profile_tenant, runs) in enumerate(rows):
        save(make_profile(tenant_id=profile_tenant))
        monkeypatch.setenv(LIVE_TENANT_ENV, env_tenant)
        try:
            ran = require_own_tenant_profile().name == "acme"
        except pytest.fail.Exception:
            ran = False
        assert ran == runs, f"row {index}"


def test_every_live_test_checks_the_owner_tenant_first(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    fictional_owner: str,
) -> None:
    """The autouse `live_owner_tenant` runs `check_live_owner_tenant` for
    every test. A live-marked test that asks for no other fixture is refused
    unless `FS_LIVE_TENANT` is the owner's, and the profile it names is bound
    there. An offline test passes. The fictional owner and store stand in
    for the real ones; nothing here is live."""
    live = pytest.mark.live.mark
    owner = fictional_owner

    def fake(marked: bool) -> Any:
        found = live if marked else None
        return SimpleNamespace(node=SimpleNamespace(get_closest_marker=lambda _: found))

    store = ProfileStore()
    for name, tid in (("acme", gate.PLACEHOLDER_TENANT), ("own", owner)):
        store.profiles[name] = make_profile(name=name, tenant_id=tid)
    store.save()
    rows = [
        # (live marker, FS_LIVE_TENANT, FS_LIVE_PROFILE, runs)
        (True, None, None, False),
        (True, "", None, False),
        (True, gate.PLACEHOLDER_TENANT, None, False),
        (True, REAL_LOOKING, "acme", False),
        (True, owner, "acme", False),
        (True, owner, None, True),
        (True, owner.upper(), "own", True),
        (True, owner, "nobody", True),
        (False, None, None, True),
    ]
    for index, (marked, tenant, name, runs) in enumerate(rows):
        for env, value in ((LIVE_TENANT_ENV, tenant), (LIVE_PROFILE_ENV, name)):
            if value is None:
                monkeypatch.delenv(env, raising=False)
            else:
                monkeypatch.setenv(env, value)
        try:
            check_live_owner_tenant(fake(marked))
            ran = True
        except pytest.fail.Exception:
            ran = False
        assert ran == runs, f"row {index}"
    # The fixture is autouse: every test, this one included, runs the check.
    assert "live_owner_tenant" in request.fixturenames


def test_the_real_session_renews_its_token_and_checks_its_tenant_on_each_use(
    auth_provider: Any,
    estate_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#76 wires the real session: the profile's sign-in, renewed on each use
    as the reads renew theirs, so a `--wait` of an hour outlives one token.
    Each renewed token goes into both send clients and the reader, and its
    `tid` is checked. No request reaches a tenant: the reads are recorded,
    and no send is made (`no_socket`)."""
    assert cli_gate.open_session is cli_gate._open_session
    # Signed out, then a token that names no tenant: refused, nothing read.
    assert run() == 2
    err = capsys.readouterr().err
    assert "fs auth login acme" in err and "— nothing was sent." in err
    assert runner.invoke(app, ["auth", "login", "acme"]).exit_code == 0
    assert run() == 2
    assert cli_gate.WRONG_TENANT in capsys.readouterr().err
    # One token for each use. A fake token: claims and no signature.
    issued = [token_for(gate.PLACEHOLDER_TENANT)]
    monkeypatch.setattr(fabric_client_mod, "bearer_token", lambda p: issued[-1])
    session = cli_gate.open_session(save(make_profile()))
    assert str(session.http.base_url) == "https://api.fabric.microsoft.com/v1/"
    assert session.powerbi is not None
    assert str(session.powerbi.base_url) == "https://api.powerbi.com"
    for http in (session.http, session.powerbi):
        assert http.headers["authorization"] == f"Bearer {issued[-1]}"
        assert not http.event_hooks["request"] and http.auth is None
    assert session.read.__self__._token_provider is session.renew
    # Every read of the real reader holds the reserve, its first call too.
    assert session.read.__self__.hold_first is True
    renewed = token_for(gate.PLACEHOLDER_TENANT).replace(".unsigned", ".renewed")
    issued.append(renewed)
    session.read(f"/workspaces/{DEV_ID}/items")
    assert estate_client.requests[-1].headers["authorization"] == f"Bearer {renewed}"
    for http in (session.http, session.powerbi):
        assert http.headers["authorization"] == f"Bearer {renewed}"
    # The real session asks the read client whether the target is "My
    # workspace". The recorded list does not name the target: refused, closed.
    assert session.personal is not None
    assert session.personal.__self__ is session.read.__self__
    with pytest.raises(gate.GateRefused) as refused:
        cli_gate.connect(gate.Target(save(make_profile()), "dev"))
    assert refused.value.message == cli_gate.PERSONAL_UNKNOWN
    # A list that names the target as shared: the write goes on.
    monkeypatch.setattr(
        fabric_client_mod.FabricClient, "personal_workspace", lambda self, ws: False
    )
    # A renewed token for another tenant: the read and the send stop there.
    connection = cli_gate.connect(gate.Target(save(make_profile()), "dev"))
    issued.append(token_for(REAL_LOOKING))
    with pytest.raises(fabric_client_mod.AuthRequiredError):
        session.read(f"/workspaces/{DEV_ID}/items")
    request = gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/x", {"label": "a"})
    with pytest.raises(fabric_client_mod.AuthRequiredError):
        connection.transmit(request, lambda: None)
    session.close()
    assert session.http.is_closed and session.powerbi.is_closed
    assert journal() == []


def test_unmarked_is_prod_and_prod_asks_for_prod_too() -> None:
    """The stage is bound to the workspace id: a relink drops it."""
    rows = [
        # (stage map, workspace map of dev, the words to type)
        ({DEV_ID: "dev"}, DEV_ID, ("dev",)),
        ({DEV_ID: "test"}, DEV_ID, ("dev",)),
        ({DEV_ID: "prod"}, DEV_ID, ("dev", "prod")),
        ({}, DEV_ID, ("dev", "prod")),
        ({DEV_ID: "dev"}, OTHER_ID, ("dev", "prod")),
    ]
    for stages, dev_id, words in rows:
        profile = make_profile(
            stage=stages,
            workspace_map={"dev": dev_id, "prod": PROD_ID},
            writes={"dev": dev_id},
        )
        plan = gate.make_plan(
            LabelWrite("new"), gate.Target(profile, "dev"), FakeTenant().read
        )
        assert gate.confirm_words(plan) == words, (stages, dev_id)
        assert gate.confirm_typed(plan, list(words)).digest == plan.digest
        for wrong in ([words[0]] * (len(words) - 1), [w.upper() for w in words]):
            with pytest.raises(gate.GateRefused, match="did not match"):
                gate.confirm_typed(plan, wrong)


# -- the whole gate ---------------------------------------------------------


def test_a_terminal_write_plans_confirms_sends_verifies_and_journals(
    wire: Wire, answers: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole gate on a terminal, one journal row per request. A wrong
    word sends nothing."""
    rows = [
        # (workspace, steps, typed, exit, posts)
        ("dev", 1, ["dev"], 0, 1),
        ("prod", 2, ["prod", "prod"], 0, 2),
        ("dev", 1, ["Dev"], 2, 0),
        ("prod", 1, ["prod", "yes"], 2, 0),
    ]
    for workspace, steps, typed, code, posts in rows:
        wire.tenant = FakeTenant()
        write = LabelWrite("new", steps=steps)
        answers[:] = typed
        before = len(journal())
        assert run(write, workspace=workspace, interactive=True) == code, typed
        assert answers == [], typed
        assert len(wire.tenant.posts) == posts, typed
        assert len(journal()) == before + posts, typed
        assert all(s.http.is_closed for s in wire.sessions), "every session closed"
        if posts:
            assert write.seen == [(gate.Sent(200, "/operations/op-1", "op-1"),) * posts]
    out = capsys.readouterr()
    assert (
        "plan · test.label · acme/dev · stage dev\n"
        "  set the label of Sales\n"
        "  label: old → new\n"
    ) in out.out
    assert "plan · test.label · acme/prod · stage prod\n" in out.out
    assert "✓ done and verified · journal row 1\n" in out.out
    assert "✓ done and verified · journal row 2, 3\n" in out.out
    assert "✗ the confirm did not match — nothing was sent." in out.err
    first, second, third = journal()
    assert (first["status"], first["old_value"], first["new_value"]) == (
        "done", '{"label": "old"}', '{"label": "new"}'
    )
    assert first["finished_utc"] and first["plan_hash"] is None
    assert [(r["step"], r["steps"], r["status"]) for r in (second, third)] == [
        (1, 2, "done"), (2, 2, "done")
    ]
    assert first["path"] == f"/workspaces/{DEV_ID}/items/Sales/label"


def test_a_value_of_more_than_one_line_prints_as_a_block() -> None:
    plan = gate.make_plan(
        LabelWrite("a\nb"), gate.Target(make_profile(), "dev"), FakeTenant().read
    )
    assert cli_gate.plan_lines(plan)[2:] == [
        "  label:", "    before:", "      old", "    after:", "      a", "      b",
    ]  # fmt: skip


def test_no_terminal_and_no_hash_exits_2_with_the_hash_and_never_asks(
    wire: Wire, answers: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """The hash printed is the one an agent runs with: once."""
    for json_mode in (False, True):
        assert run(json_mode=json_mode) == 2
        assert wire.tenant.posts == [] and journal() == []
        out = capsys.readouterr()
        if json_mode:
            body = json.loads(out.out)
            plan_hash = body["plan_hash"]
            assert (body["status"], body["does"]) == (
                "planned", "set the label of Sales"
            )
            assert body["changes"] == [
                {"what": "label", "before": "old", "after": "new"}
            ]
        else:
            (plan_hash,) = re.findall(
                r"^plan hash: (\w+) \(one run, 10 minutes\)$", out.out, re.MULTILINE
            )
        assert f"run the same command again with --plan-hash {plan_hash}" in out.err
    assert run(plan_hash=plan_hash) == 0
    assert wire.tenant.posts == [f"POST /workspaces/{DEV_ID}/items/Sales/label"]
    assert journal()[-1]["plan_hash"] == plan_hash
    assert run(LabelWrite("old"), plan_hash=plan_hash) == 2
    assert "this plan hash was used — plan again." in capsys.readouterr().err
    assert len(wire.tenant.posts) == 1


def test_a_plan_hash_is_bound_to_the_whole_plan_once_for_ten_minutes() -> None:
    tenant = FakeTenant()
    issued_at = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    rows = [
        # (the plan the hash is redeemed with, minutes after the issue, refusal)
        ({}, 9.9, ""),
        ({}, 10.1, "expired after 10 minutes"),
        ({}, -1, "expired after 10 minutes"),
        ({"etag": 2}, 5, "the plan changed"),
        ({"write": LabelWrite("newer")}, 5, "the plan changed"),
        # Plan B: same operation and parameters, another body or workspace.
        ({"write": LabelWrite("new", extra={"x": 1})}, 5, "the plan changed"),
        ({"write": LabelWrite("new", into=OTHER_ID)}, 5, "the plan changed"),
        ({"write": LabelWrite("new", steps=2)}, 5, "the plan changed"),
        ({"profile": {"name": "beta"}}, 5, "the plan changed"),
        # The same profile, edited to another user: Alice's hash never
        # sends as Bob. The case of the account is no change.
        ({"profile": {"microsoft_account": OTHER_ACCOUNT}}, 5, "the plan changed"),
        ({"profile": {"microsoft_account": ACCOUNT.upper()}}, 5, ""),
        ({"workspace": "prod"}, 5, "the plan changed"),
        ({"twice": True}, 5, "was used"),
        ({"hash": "0" * 16}, 5, "no plan has this hash"),
    ]
    for case, minutes, refusal in rows:
        tenant.etag = 1
        plan_a = gate.make_plan(
            LabelWrite("new"), gate.Target(make_profile(), "dev"), tenant.read
        )
        plan_hash = case.get("hash") or gate.issue_hash(plan_a, now=issued_at)
        tenant.etag = case.get("etag", 1)
        target = gate.Target(
            make_profile(**case.get("profile", {})), case.get("workspace", "dev")
        )
        write = case.get("write", LabelWrite("new"))
        plan_b = gate.make_plan(write, target, tenant.read)
        at = issued_at + timedelta(minutes=minutes)
        if case.get("twice"):
            gate.redeem_hash(plan_b, plan_hash, now=at)
        if not refusal:
            confirmation = gate.redeem_hash(plan_b, plan_hash, now=at)
            assert confirmation == gate.Confirmation(plan_a.digest, plan_hash), case
            continue
        with pytest.raises(gate.GateRefused, match=refusal) as refused:
            gate.redeem_hash(plan_b, plan_hash, now=at)
        assert refused.value.reason == gate.REFUSED_HASH, case
    assert tenant.posts == []
    # A new hash drops the ones past their ten minutes.
    gate.issue_hash(plan_a, now=issued_at + timedelta(hours=1))
    with state.state() as db:
        assert db.execute("SELECT count(*) FROM plan_hashes").fetchone()[0] == 1


def test_a_profile_edited_while_the_request_is_built_sends_nothing(
    wire: Wire,
    answers: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The last check runs on the built request, right before `http.send`
    (Codex round 1, C2): an opt-in taken away while the send step builds
    the request sends nothing, and the step's journal row is `failed`."""
    real = httpx.Client.build_request
    edited: list[str] = []

    def build(self: httpx.Client, method: str, url: Any, **options: Any) -> Any:
        if method != "GET" and not edited:
            edited.append(method)
            save(replace(make_profile(), writes_allowed_tenant=""))
        return real(self, method, url, **options)

    monkeypatch.setattr(httpx.Client, "build_request", build)
    answers[:] = ["dev"]
    assert run(interactive=True) == 2
    assert edited == ["POST"], "the edit landed during the build"
    assert wire.tenant.posts == []
    assert "writes are not allowed for this client" in capsys.readouterr().err
    assert [row["status"] for row in journal()] == ["failed"]


def test_the_gate_reads_the_profile_and_plans_again_before_the_send(
    wire: Wire, answers: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """While the prompt waits, another process or the tenant changes. The
    profile is read again, the checks run again, the plan runs again: a
    change sends nothing, after a typed confirm or a hash."""

    def edit(**overrides: Any):
        return lambda: (save(replace(make_profile(), **overrides)), "dev")[1]

    def drift() -> str:
        wire.tenant.etag += 1
        return "dev"

    def new_session_for_another_tenant() -> str:
        wire.tid = REAL_LOOKING
        return "dev"

    def another_account() -> str:
        """The profile edited to another user, and that user's token: the
        token check passes, the account check of the gate does not."""
        wire.upn = OTHER_ACCOUNT
        return edit(microsoft_account=OTHER_ACCOUNT)()

    rows = [
        # (what happens while the prompt waits, the refusal)
        (edit(writes={}), "writes are off"),
        (edit(writes_allowed_tenant=""), "writes are not allowed for this client"),
        (edit(read_only=True), "is read-only"),
        (edit(workspace_map={"dev": OTHER_ID}, writes={"dev": OTHER_ID}),
         "the target changed"),
        (edit(stage={DEV_ID: "test"}), "the target changed"),
        (drift, "the target changed"),
        # The session is opened again from the profile read again.
        (new_session_for_another_tenant, cli_gate.WRONG_TENANT),
        (another_account, gate.ACCOUNT_CHANGED),
    ]  # fmt: skip
    for during, refusal in rows:
        wire.tenant, wire.tid = FakeTenant(), gate.PLACEHOLDER_TENANT
        wire.upn = ACCOUNT
        answers[:] = [during]
        assert run(interactive=True) == 2, refusal
        assert refusal in capsys.readouterr().err
        assert wire.tenant.posts == [] and journal() == [], refusal
    # After a hash: the target drifts between the redeem and the send.
    tenant = FakeTenant()
    plan = plan_of(tenant)
    confirmation = gate.redeem_hash(plan, gate.issue_hash(plan))
    tenant.etag = 7
    with pytest.raises(gate.GateRefused) as refused:
        gate.execute(
            plan, confirmation, write=LabelWrite("new"), connect=connect_to(tenant)
        )
    assert refused.value.reason == gate.REFUSED_DRIFT
    # A confirm for another plan runs nothing.
    other = plan_of(tenant, LabelWrite("other"))
    with pytest.raises(gate.GateRefused, match="another plan"):
        gate.execute(
            other, confirmation, write=LabelWrite("other"), connect=connect_to(tenant)
        )
    assert tenant.posts == [] and journal() == []


#: A safety field of the profile edited on disk: (the edit, the refusal).
PROFILE_EDITS = [
    ({"tenant_id": REAL_LOOKING}, gate.REFUSED_TENANT),
    # The write opt-in taken away (`--no-allow-writes`) between the plan and
    # the send: refused at step 1.
    ({"writes_allowed_tenant": ""}, gate.REFUSED_TENANT),
    ({"read_only": True}, gate.REFUSED_READ_ONLY),
    ({"writes": {"prod": PROD_ID}}, gate.REFUSED_SWITCH),
    ({"stage": {DEV_ID: "test"}}, gate.REFUSED_DRIFT),
    ({"workspace_map": {"dev": OTHER_ID, "prod": PROD_ID}, "writes": {"dev": OTHER_ID}},
     gate.REFUSED_DRIFT),
    ({"microsoft_account": OTHER_ACCOUNT}, gate.REFUSED_DRIFT),
]  # fmt: skip


def test_the_last_check_compares_the_write_opt_in_too() -> None:
    """`recheck_profile` compares the safety fields of the profile read again
    with the plan's: the write opt-in is one of them (#145), in any case and
    padding. Defence in depth: step 1, which `recheck_profile` runs first,
    refuses every opt-in change that matters today, so this comparison is a
    backstop should step 1 ever change."""
    base = gate.Target(make_profile(), "dev")
    rows = [
        # (the opt-in on disk, the same safety fields)
        (gate.PLACEHOLDER_TENANT, True),
        (f" {gate.PLACEHOLDER_TENANT.upper()} ", True),
        ("", False),
        (REAL_LOOKING, False),
    ]
    for opted, same in rows:
        now = gate.Target(make_profile(writes_allowed_tenant=opted), "dev")
        assert (gate._safety(now) == gate._safety(base)) is same, opted


def test_a_profile_edited_during_the_second_plan_sends_nothing() -> None:
    """The v0.7 audit, F2: `execute` reads the profile, then the second plan
    reads the tenant. A profile edited on disk during those reads is read
    again right before each send: any safety field changed sends nothing.
    After a step reached the tenant, the next step is `failed` and the rest
    `unsent`. A revert of `recheck_profile` in `execute` sends the POST."""
    for edit, reason in PROFILE_EDITS:
        tenant = FakeTenant()
        plan = plan_of(tenant)
        edits = [edit]

        def read(path: str, tenant=tenant, edits=edits) -> dict[str, Any]:
            # The second plan's read: the profile changes under it.
            if edits:
                save(replace(make_profile(), **edits.pop()))
            return tenant.read(path)

        def connect(target: gate.Target, tenant=tenant, read=read) -> gate.Connection:
            send = connect_to(tenant)(target).transmit
            return gate.Connection(read=read, transmit=send)

        with pytest.raises(gate.GateRefused) as refused:
            gate.execute(
                plan, gate.Confirmation(plan.digest), write=LabelWrite("new"),
                connect=connect,
            )  # fmt: skip
        assert refused.value.reason == reason, edit
        assert tenant.posts == [], edit
        row = journal()[-1]
        assert (row["status"], row["detail"]) == (
            gate.FAILED, gate.REFUSED_LAST.format(step=1, reason=reason)
        ), edit
        assert not gate.reached_tenant(row["status"], row["detail"])
    # Two steps: the profile is edited after step 1 reached the tenant.
    tenant = FakeTenant()
    write = LabelWrite("new", steps=2)
    plan = plan_of(tenant, write)
    before = len(journal())

    def connect_two(target: gate.Target) -> gate.Connection:
        send = connect_to(tenant)(target).transmit

        def transmit(request: gate.WriteRequest, ready: Any) -> gate.Sent:
            answer = send(request, ready)
            save(replace(make_profile(), read_only=True))
            return answer

        return gate.Connection(read=tenant.read, transmit=transmit)

    outcome = gate.execute(
        plan, gate.Confirmation(plan.digest), write=write, connect=connect_two
    )
    assert outcome.status == gate.FAILED
    assert len(tenant.posts) == 1
    assert outcome.detail == gate.STOPPED.format(step=2, reason=gate.REFUSED_READ_ONLY)
    assert [(r["step"], r["status"]) for r in journal()[before:]] == [
        (1, "sent"), (2, "failed")
    ]


class Hooked:
    """A call budget with room, whose `take` runs a hook first: the send
    step's own steps, where a profile edit or a stage move can land."""

    def __init__(self, hook: Any) -> None:
        self.hook = hook

    def remaining(self) -> int:
        return 10_000

    def take(self, keep: int = 0) -> None:
        self.hook()


def send_step_hooks(
    monkeypatch: pytest.MonkeyPatch, wire_open: Any, at: str, hook: Any
) -> Any:
    """`open_session` with `hook` run once at one step before the request
    leaves: the journal row (`journal`), the budget call (`budget`), or the
    token renewal (`renew`). Returns the session factory."""
    once = [hook]

    def fire() -> None:
        if once:
            once.pop()()

    if at == "journal":
        start = gate._journal_start

        def journal_start(*args: Any, **kwargs: Any) -> int:
            fire()
            return start(*args, **kwargs)

        monkeypatch.setattr(gate, "_journal_start", journal_start)

    def open_session(profile: Profile) -> cli_gate.Session:
        session = wire_open(profile)
        if at == "budget":
            session = replace(session, budget=Hooked(fire))
        if at == "renew":
            session = replace(session, renew=lambda: (fire(), "token")[1])
        return session

    return open_session


def test_ready_is_a_required_argument_of_the_send_step(wire: Wire) -> None:
    """#249: the send step of `connect` takes `ready` with no default, and
    calls it before the request leaves. A default for `ready` fails here:
    a call site could leave the last checks out."""
    connection = cli_gate.connect(gate.Target(save(make_profile()), "dev"))
    ready = inspect.signature(connection.transmit).parameters["ready"]
    assert ready.default is inspect.Parameter.empty
    assert ready.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    request = gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/items/Sales/label",
                                {"label": "new"})  # fmt: skip
    with pytest.raises(TypeError):
        connection.transmit(request)  # type: ignore[call-arg]
    assert wire.tenant.posts == []
    seen: list[str] = []
    connection.transmit(request, lambda: seen.append(f"{len(wire.tenant.posts)}"))
    assert seen == ["0"] and len(wire.tenant.posts) == 1


SEND_STEPS = ["journal", "budget", "renew"]


@pytest.mark.parametrize("at", SEND_STEPS)
def test_the_last_profile_check_runs_inside_the_send_step(
    wire: Wire, monkeypatch: pytest.MonkeyPatch, at: str,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """Codex round 1 on #249: the profile is read from disk after the
    journal row, the budget call and the token renewal, right before the
    request leaves. An edit at any of them sends nothing (exit 2, the row
    `failed`). A check before those steps lets the POST out."""
    edit = lambda: save(replace(make_profile(), writes={}))  # noqa: E731
    monkeypatch.setattr(
        cli_gate, "open_session", send_step_hooks(monkeypatch, wire.open, at, edit)
    )
    plan = plan_of(wire.tenant)
    assert run(plan_hash=gate.issue_hash(plan)) == 2
    assert "writes are off" in capsys.readouterr().err
    assert wire.tenant.posts == []
    assert journal()[-1]["status"] == gate.FAILED


def test_the_send_is_the_checked_plan_frozen_at_plan_time() -> None:
    """A plan object with forged requests and the right digest sends the
    requests of the plan made again, not its own. A body is canonical JSON
    bytes from plan time: a later change to the mapping changes nothing."""
    body = {"label": "new", "b": 1}
    request = gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/items/Sales/label", body)
    body["label"] = "changed after the plan"
    assert request.body == b'{"b":1,"label":"new"}'
    # Bytes are canonical too, and bytes that are not JSON are refused.
    raw = gate.WriteRequest("POST", "/x", b'{"label": "new",  "b": 1}')
    assert raw.body == b'{"b":1,"label":"new"}'
    with pytest.raises(gate.BadBody):
        gate.WriteRequest("POST", "/x", b"label=new")
    bad = LabelWrite("new", raw_body=b"label=new")
    with pytest.raises(gate.GateRefused) as refused:
        gate.make_plan(bad, gate.Target(make_profile(), "dev"), FakeTenant().read)
    assert refused.value.reason == gate.REFUSED_BODY
    tenant = FakeTenant()
    plan = plan_of(tenant)
    forged = replace(
        plan,
        draft=replace(
            plan.draft,
            requests=(
                gate.WriteRequest(
                    "POST", f"/workspaces/{DEV_ID}/items/Sales/label", {"label": "x"}
                ),
            ),
        ),
    )
    confirmation = gate.redeem_hash(plan, gate.issue_hash(plan))
    outcome = gate.execute(
        forged, confirmation, write=LabelWrite("new"), connect=connect_to(tenant)
    )
    assert outcome.status == gate.DONE
    assert tenant.bodies == [b'{"label":"new"}'] and tenant.label == "new"
    with pytest.raises(ValueError, match="not frozen"):
        unfrozen = gate.WriteRequest("POST", f"/workspaces/{DEV_ID}/items/S")
        object.__setattr__(unfrozen, "body", {"label": "x"})
        send_step.send_write(
            tenant.http(), unfrozen, workspace_id=DEV_ID,
            tenant_id=gate.PLACEHOLDER_TENANT,
        )  # fmt: skip


def test_a_failed_write_is_journalled_failed_with_the_old_value(
    wire: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """The intent row is there before the send. Exit 2 names the row. A
    request that reached the tenant stays `sent` when the verify fails. A
    redirect is not followed: it is a failure, also for a client that
    follows redirects."""
    follows = {"follow_redirects": True}
    rows = [
        # (tenant, write, client options, the detail, the row's status, posts)
        (FakeTenant(status=500), LabelWrite("new"), {},
         "the tenant answered status 500 to step 1", "failed", 1),
        (FakeTenant(status=302), LabelWrite("new"), follows,
         "the tenant answered status 302 to step 1", "failed", 1),
        (FakeTenant(deaf=True), LabelWrite("new"), {},
         "the verify did not see: label", "sent", 1),
        (FakeTenant(explode=True), LabelWrite("new"), {},
         "the send of step 1 failed (ConnectError)", "failed", 0),
        (FakeTenant(), LabelWrite("new", verify_raises=True), {},
         "the verify could not read the tenant (RuntimeError)", "sent", 1),
        # A request outside the target workspace: the send step refuses it.
        (FakeTenant(), LabelWrite("new", into=OTHER_ID), {},
         "the send of step 1 failed (ValueError)", "failed", 0),
    ]  # fmt: skip
    for tenant, write, options, detail, status, posts in rows:
        wire.tenant, wire.options = tenant, options
        plan = plan_of(tenant, write)
        assert run(write, plan_hash=gate.issue_hash(plan)) == 2, detail
        assert tenant.journal_at_send == ["intent"] * posts, detail
        assert len(tenant.posts) == posts, detail
        row = journal()[-1]
        assert (row["status"], row["detail"]) == (status, detail)
        assert row["old_value"] == '{"label": "old"}'
        err = capsys.readouterr().err
        assert f"✗ {detail} — journal row {row['id']} keeps the old value." in err
    assert not any(OTHER_ID in post for post in wire.tenant.posts)


def test_each_step_keeps_its_own_journal_state(wire: Wire) -> None:
    """Three requests, and step 2 fails: step 1 reached the tenant and stays
    `sent`, step 2 is `failed`, step 3 is `unsent`."""
    wire.tenant = FakeTenant(fail_post=2)
    write = LabelWrite("new", steps=3)
    plan = plan_of(wire.tenant, write)
    assert run(write, plan_hash=gate.issue_hash(plan)) == 2
    assert len(wire.tenant.posts) == 2
    assert [(r["step"], r["steps"], r["status"]) for r in journal()] == [
        (1, 3, "sent"), (2, 3, "failed"), (3, 3, "unsent")
    ]


def test_a_target_already_in_the_planned_state_sends_nothing(
    wire: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wire.tenant = FakeTenant(label="new")
    assert run() == 0
    with state.state() as db:
        hashes = db.execute("SELECT * FROM plan_hashes").fetchall()
    assert (wire.tenant.posts, journal(), hashes) == ([], [], [])
    assert capsys.readouterr().out == (
        "✓ already in the planned state — nothing was sent.\n"
    )


def test_the_send_step_sends_only_listed_verbs_into_the_target_workspace() -> None:
    """Two prefixes, each bound to the checked workspace id: the Fabric API
    and the Power BI API of a model (#76). A DELETE is the cancel of one
    model refresh in that workspace, and nothing else (#147)."""
    tenant = FakeTenant()
    base = f"/workspaces/{DEV_ID}"
    group = f"/v1.0/myorg/groups/{DEV_ID}/datasets/ds"
    cancel = f"{group}/refreshes/aaaa0001-0000-0000-0000-000000000000"
    rows = [
        # (method, path, the refusal or "" for a send)
        ("GET", f"{base}/items/Sales/label", "not a write verb"),
        ("DELETE", f"{base}/items/Sales", "only the cancel of one model refresh"),
        ("DELETE", f"{group}/refreshes", "only the cancel of one model refresh"),
        ("DELETE", f"{cancel}?x=1", "a query or a fragment"),
        ("DELETE", f"{cancel}/more", "only the cancel of one model refresh"),
        ("DELETE", f"{base}/items/Sales/refreshes/r1",
         "only the cancel of one model refresh"),
        ("DELETE", cancel.replace(DEV_ID, OTHER_ID), "not inside"),
        ("delete", cancel, "not a write verb"),
        ("POST", f"{group}/refreshes".replace(DEV_ID, OTHER_ID), "not inside"),
        ("POST", f"/v1.0/myorg/groups/{DEV_ID}", "not inside"),
        ("POST", f"/groups/{DEV_ID}/datasets/ds/refreshes", "not inside"),
        # The read path of a personal workspace (`/myorg/` with no group) is
        # never a write path: a write on "My workspace" stays refused.
        ("POST", "/v1.0/myorg/datasets/ds/refreshes", "not inside"),
        ("DELETE", cancel.replace(f"/groups/{DEV_ID}", ""), "not inside"),
        ("POST", "/v1.0/myorg/groups/me/datasets/ds/refreshes", "not inside"),
        ("POST", f"/v1.0/myorg/groups/../groups/{DEV_ID}/x", "not inside"),
        # A PATCH is only the bound access change (#156), none is bound here,
        # or the change of one schedule (#78), which this is not.
        ("PATCH", f"{base}/items/Sales", "only the bound access change"),
        ("PATCH", f"{base}/items/Sales", "or the change of one schedule"),
        ("post", f"{base}/items/Sales/label", "not a write verb"),
        ("POST", f"/workspaces/{OTHER_ID}/items/Sales/label", "not inside"),
        ("POST", f"{base}/../{OTHER_ID}/items", "not inside"),
        ("POST", f"{base}/%2e%2e/{OTHER_ID}", "not inside"),
        ("POST", f"https://other.invalid{base}/items", "not inside"),
        ("POST", f"//other.invalid{base}/items", "not inside"),
        ("POST", f"/workspaces/{DEV_ID}", "not inside"),
        # A query or a fragment the plan did not name is refused.
        ("POST", f"{base}/items/Sales/label?run=1", "a query or a fragment"),
        ("POST", f"{base}/items/Sales/label#x", "a query or a fragment"),
        ("POST", f"{base}/items/Sales/updateDefinition?updateMetadata=True", ""),
        ("POST", f"{group}/refreshes", ""),
        ("DELETE", cancel, ""),
    ]  # fmt: skip
    bound = {"workspace_id": DEV_ID, "tenant_id": gate.PLACEHOLDER_TENANT}
    for method, path, refusal in rows:
        request = gate.WriteRequest(method, path, {"label": "new"})
        if refusal:
            with pytest.raises(ValueError, match=refusal):
                send_step.send_write(tenant.http(), request, **bound)
            continue
        sent = send_step.send_write(tenant.http(), request, **bound)
        assert sent == gate.Sent(200, "/operations/op-1", "op-1")
    sent_ok = [f"POST {base}/items/Sales/updateDefinition", f"POST {group}/refreshes"]
    assert tenant.posts == [*sent_ok, f"DELETE {cancel}"]

    # A request hook runs after the checks: it could move the request to
    # another workspace and another tenant. A client with one is refused.
    def move(outgoing: httpx.Request) -> None:
        outgoing.url = outgoing.url.copy_with(path=f"/workspaces/{OTHER_ID}/x")
        outgoing.headers["Authorization"] = f"Bearer {token_for(REAL_LOOKING)}"

    hooked = tenant.http(event_hooks={"request": [move]})
    request = gate.WriteRequest("POST", f"{base}/items/Sales/label", {"label": "x"})
    with pytest.raises(ValueError, match="request hook"):
        send_step.send_write(hooked, request, **bound)
    assert not send_step.tenant_matches(hooked, gate.PLACEHOLDER_TENANT)
    assert tenant.posts == [*sent_ok, f"DELETE {cancel}"]


def test_each_write_goes_to_the_host_of_its_api_and_both_clients_are_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clients: the Fabric one sends `/workspaces/...` from its base, the
    Power BI one sends `/v1.0/myorg/groups/...` from the root of its host.
    The token of each must be for the target tenant. `Retry-After` is kept
    as whole seconds, capped at the longest wait of `poll`."""
    run_id = "aaaa0001-0000-0000-0000-000000000000"
    hosts: list[tuple[str, str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        hosts.append((request.url.host, request.method, request.url.path))
        return httpx.Response(202, headers={"Retry-After": "600"})

    def client(base: str, tid: str | None) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(answer), base_url=base,
            headers={"Authorization": f"Bearer {token_for(tid)}"},
        )  # fmt: skip

    def wire(fabric_tid: str | None, powerbi_tid: str | None) -> None:
        session = cli_gate.Session(
            http=client("https://fabric.invalid/v1", fabric_tid),
            powerbi=client("https://powerbi.invalid", powerbi_tid),
            read=FakeTenant().read,
        )
        monkeypatch.setattr(cli_gate, "open_session", lambda profile: session)

    target = gate.Target(save(make_profile()), "dev")
    wire(gate.PLACEHOLDER_TENANT, gate.PLACEHOLDER_TENANT)
    connection = cli_gate.connect(target)
    group = f"/v1.0/myorg/groups/{DEV_ID}/datasets/ds/refreshes"
    item = f"/workspaces/{DEV_ID}/items/it/jobs"
    rows = [
        # (method, path, the host it goes to, the path the host gets)
        ("POST", group, "powerbi.invalid", group),
        ("POST", f"{item}/RunNotebook/instances", "fabric.invalid",
         f"/v1{item}/RunNotebook/instances"),
        ("POST", f"{item}/instances/{run_id}/cancel", "fabric.invalid",
         f"/v1{item}/instances/{run_id}/cancel"),
        ("DELETE", f"{group}/{run_id}", "powerbi.invalid", f"{group}/{run_id}"),
    ]  # fmt: skip
    for method, path, host, sent_path in rows:
        hosts.clear()
        sent = connection.transmit(gate.WriteRequest(method, path), lambda: None)
        assert hosts == [(host, method, sent_path)], path
        assert sent.retry_after == int(gate.POLL_MAX_INTERVAL)
    for tids in ((REAL_LOOKING, gate.PLACEHOLDER_TENANT),
                 (gate.PLACEHOLDER_TENANT, REAL_LOOKING),
                 (gate.PLACEHOLDER_TENANT, None)):  # fmt: skip
        wire(*tids)
        with pytest.raises(gate.GateRefused, match="not for the client's tenant"):
            cli_gate.connect(target)
    for header, seconds in (("60", 60), ("5", 5), ("6000", 60), ("abc", None),
                            ("-1", None), (None, None)):  # fmt: skip
        assert send_step.retry_after(header) == seconds, header


def test_a_write_reads_only_its_workspace_and_the_operations_its_send_got_back(
    wire: Wire,
) -> None:
    """The reader of a write is bound as its send is: the target workspace,
    by the Fabric or the Power BI path, and `/v1/operations/<uuid>` only for
    an id the send step got back in this run. Any other path is refused
    before a call. The read client takes the three shapes and no other."""
    op = "0123abcd-0000-4000-8000-00000000abcd"
    other_op = "0123abcd-0000-4000-8000-00000000ffff"
    rows = [
        # (path, read before the send, read after it)
        (f"/workspaces/{DEV_ID}", True, True),
        (f"/workspaces/{DEV_ID}/items/Sales", True, True),
        (f"/v1.0/myorg/groups/{DEV_ID}/datasets/ds/refreshes?$top=1", True, True),
        (f"/workspaces/{OTHER_ID}/items", False, False),
        (f"/workspaces/{DEV_ID}x/items", False, False),
        (f"/v1.0/myorg/groups/{OTHER_ID}/datasets", False, False),
        (f"/workspaces/{DEV_ID}/../{OTHER_ID}", False, False),
        (f"https://other.invalid/workspaces/{DEV_ID}", False, False),
        ("/workspaces", False, False),
        ("/admin/workspaces", False, False),
        ("/v1.0/myorg/admin/groups", False, False),
        (f"/v1/operations/{op}", False, True),
        (f"/v1/operations/{op}/result", False, True),
        (f"/v1/operations/{op.upper()}", False, True),
        (f"/operations/{op}/result", False, True),
        (f"/x/operations/{op}", False, False),
        (f"/v1/operations/{op}/x", False, False),
        (f"/v1/operations/{op}?x=1", False, False),
        (f"/v1/operations/{other_op}", False, False),
        ("/v1/operations/op-1", False, False),
    ]  # fmt: skip
    wire.tenant = FakeTenant(op=op)
    connection = cli_gate.connect(gate.Target(save(make_profile()), "dev"))
    for sent in (False, True):
        if sent:
            path = f"/workspaces/{DEV_ID}/x"
            request = gate.WriteRequest("POST", path, {"label": "a"})
            assert connection.transmit(request, lambda: None).operation_id == op
        for path, before, after in rows:
            wire.tenant.reads.clear()
            if before if not sent else after:
                connection.read(path)
                assert wire.tenant.reads == [path], (path, sent)
                continue
            with pytest.raises(gate.GateRefused) as refused:
                connection.read(path)
            assert refused.value.message == cli_gate.READ_OUTSIDE, (path, sent)
            assert wire.tenant.reads == [], (path, sent)
    # The read client: the Fabric base, the Power BI base, the operation from
    # the root of the Fabric host, and nothing else.
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    client = FabricClient(
        make_profile(), token_provider=lambda: "x",
        transport=httpx.MockTransport(answer),
    )  # fmt: skip
    for path in (f"/workspaces/{DEV_ID}", f"/v1.0/myorg/groups/{DEV_ID}/datasets",
                 f"/v1/operations/{op}/result", f"/operations/{op}"):  # fmt: skip
        client.read_path(path)
    assert seen == [
        f"https://api.fabric.microsoft.com/v1/workspaces/{DEV_ID}",
        f"https://api.powerbi.com/v1.0/myorg/groups/{DEV_ID}/datasets",
        f"https://api.fabric.microsoft.com/v1/operations/{op}/result",
        f"https://api.fabric.microsoft.com/v1/operations/{op}",
    ]
    for path in ("/admin/x", f"/v1/operations/{op}/x", "//other.invalid/x", "x"):
        with pytest.raises(RestError):
            client.read_path(path)
    assert len(seen) == 4


def test_a_write_spends_the_call_budget_and_stops_at_its_reserve(
    wire: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """ADR 0004 §6: the reads of a write spend the budget as every read does
    (they go through the read client), the send spends one call, and a
    budget at its reserve stops the write before its plan."""
    wire.budget = budget_for("acme")
    plan = plan_of(wire.tenant)
    assert run(plan_hash=gate.issue_hash(plan)) == 0
    assert wire.budget.spent() == 1
    assert len(wire.tenant.posts) == 1
    # Down to the reserve: no read, no send, no hash.
    for _ in range(wire.budget.limit - budget_ledger.RESERVE - 1):
        budget_ledger.record("acme", datetime.now(UTC))
    wire.tenant = FakeTenant()
    capsys.readouterr()
    assert run() == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "✗ acme: the call budget is down to its reserve of 10 calls" in out.err
    assert (wire.tenant.reads, wire.tenant.posts) == ([], [])


@dataclass
class PollingWrite(LabelWrite):
    """A label write that reads `plan_reads` times to plan, and whose verify
    polls until the label shows: a deaf tenant keeps it reading."""

    plan_reads: int = 1

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        for _ in range(self.plan_reads - 1):
            read(f"/workspaces/{target.workspace_id}/items/Sales")
        return super().plan(target, read)

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> list[str]:
        path = f"/workspaces/{plan.target.workspace_id}/items/Sales"

        def probe() -> bool | None:
            return True if read(path)["label"] == self.label else None

        seen = gate.poll(probe, attempts=120, interval=0, sleep=lambda _: None)
        return [] if seen else ["label"]


def test_every_read_of_a_write_keeps_the_budget_reserve(
    monkeypatch: pytest.MonkeyPatch,
    answers: list[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The reserve is not checked once: each plan read, the second plan and
    each verify poll stop at it. A plan read refuses (`budget`, nothing
    sent); a verify poll ends with an unmet `budget spent` line, sends
    nothing more, and the budget never goes below its reserve. The session
    here charges the budget on each read, as the real reader does."""
    keep = budget_ledger.RESERVE
    rows = [
        # (calls above the reserve, plan reads, posts, the line in stderr)
        # 2 plans of 1 read and 1 send leave 1 call: one verify poll.
        (4, 1, 1, gate.BUDGET_SPENT),
        # The third read of the first plan stops at the reserve.
        (2, 3, 0, "the call budget is down to its reserve of 10 calls"),
    ]
    for room, plan_reads, posts, line in rows:
        tenant = FakeTenant(deaf=True)
        budget = fabric_client_mod.RateBudget(f"row{room}", limit=keep + room)

        def open_charging(
            profile: Profile, tenant: FakeTenant = tenant, budget: Any = budget
        ) -> cli_gate.Session:
            def read(path: str) -> dict[str, Any]:
                budget.take()  # no reserve held here: the gate must hold it
                return tenant.read(path)

            return cli_gate.Session(http=tenant.http(), read=read, budget=budget)

        monkeypatch.setattr(cli_gate, "open_session", open_charging)
        answers[:] = ["dev"]
        write = PollingWrite("new", plan_reads=plan_reads)
        assert run(write, interactive=True) == 2, room
        assert line in capsys.readouterr().err, room
        assert len(tenant.posts) == posts, room
        assert budget.remaining() == keep, room
    assert [row["status"] for row in journal()] == [gate.SENT]
    assert gate.BUDGET_SPENT in journal()[0]["detail"]


def test_a_relink_of_a_workspace_a_write_reads_in_is_drift() -> None:
    """The digest binds the ids `reads_in` resolves to, not the names: a
    name relinked to another workspace between the plan and the send is
    drift, and a name no longer linked is refused. Nothing is sent."""
    linked = {"dev": DEV_ID, "prod": PROD_ID}
    rows = [
        # (gold at the send, the refusal)
        (OTHER_ID, None),
        (PROD_ID, gate.REFUSED_DRIFT),
        (None, gate.REFUSED_WORKSPACE),
    ]
    for at_send, reason in rows:
        tenant = FakeTenant()
        write = ReadsGold("new")
        plan = plan_of(tenant, write, workspace_map={**linked, "gold": OTHER_ID})
        confirmation = gate.confirm_typed(plan, ["dev"])
        gold = {"gold": at_send} if at_send else {}
        relinked = make_profile(workspace_map={**linked, **gold})
        try:
            outcome = gate.execute(
                plan, confirmation, write=write, connect=connect_to(tenant),
                reload=lambda _, profile=relinked: profile,
            )  # fmt: skip
        except gate.GateRefused as exc:
            assert (exc.reason, tenant.posts) == (reason, []), at_send
        else:
            assert (reason, outcome.status) == (None, gate.DONE), at_send


@dataclass
class ReadsGold(LabelWrite):
    """A label write that reads in the linked workspace `gold` (#151)."""

    reads_in: tuple[str, ...] = ("gold",)


def test_poll_is_bounded_and_waits_on_the_clock_it_is_given() -> None:
    """At most 120 attempts and 60 s between two, whatever is asked."""
    never = [None] * 1000
    rows = [
        # (answers in order, attempts, interval, the result, the waits)
        ([None, None, "done"], 5, 2.0, "done", [2.0, 2.0]),
        ([None, None, None], 3, 2.0, None, [2.0, 2.0]),
        (["done"], 1, 2.0, "done", []),
        (never, 500, 2.0, None, [2.0] * 119),
        ([None, "done"], 5, 3600.0, "done", [60.0]),
        ([None, "done"], 5, -5.0, "done", [0.0]),
    ]
    for answers, attempts, interval, want, waits in rows:
        slept: list[float] = []
        got = gate.poll(
            iter(answers).__next__,
            attempts=attempts,
            interval=interval,
            sleep=slept.append,
        )
        assert (got, slept) == (want, waits), (attempts, interval)
    with pytest.raises(ValueError):
        gate.poll(lambda: None, attempts=0, interval=1.0, sleep=slept.append)


def test_poll_backs_off_to_its_cap_within_the_hard_bounds() -> None:
    """A poll may grow its wait: each wait is the one before times `backoff`,
    up to `max_interval`, and never past `POLL_MAX_INTERVAL`. With no
    backoff it waits as before. `attempts_within` is how many reads a wait
    of some seconds takes on that clock."""
    never = [None] * 1000
    rows = [
        # (attempts, interval, backoff, cap, the waits)
        (6, 5.0, 2.0, 30.0, [5.0, 10.0, 20.0, 30.0, 30.0]),
        (5, 5.0, 2.0, 500.0, [5.0, 10.0, 20.0, 40.0]),
        (7, 20.0, 2.0, 500.0, [20.0, 40.0, 60.0, 60.0, 60.0, 60.0]),
        (3, 5.0, 1.0, None, [5.0, 5.0]),
    ]
    for attempts, interval, backoff, cap, waits in rows:
        slept: list[float] = []
        got = gate.poll(
            iter(never).__next__,
            attempts=attempts,
            interval=interval,
            sleep=slept.append,
            backoff=backoff,
            max_interval=cap,
        )
        assert (got, slept) == (None, waits), (attempts, interval, backoff)
    # Ten minutes from 5 s, doubling to 60 s: 5+10+20+40, then 60 s nine
    # times, so 14 reads in all.
    assert gate.attempts_within(600, 5.0, backoff=2.0, max_interval=60.0) == 14
    assert gate.attempts_within(600, 10.0) == 61
    assert gate.attempts_within(0, 10.0) == 1


def test_a_state_reset_keeps_the_write_journal(wire: Wire) -> None:
    """The write journal is the only record to undo a write from."""
    plan = plan_of(wire.tenant)
    assert run(plan_hash=gate.issue_hash(plan)) == 0
    kept = journal()
    assert runner.invoke(app, ["reset", "--state", "--confirm", "reset"]).exit_code == 0
    assert journal() == kept and len(kept) == 1
    with state.state() as db:
        assert db.execute("SELECT count(*) FROM plan_hashes").fetchone()[0] == 0


def test_clients_edit_switches_writes_and_marks_a_stage(config_home: Path) -> None:
    """Linked workspaces only, and no tenant read: the fixture has no fake
    tenant, so a read would fail the test (`no_socket`)."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    prod = "00000000-0000-0000-0000-0000000000p0"
    rows = [
        # (flags, exit, writes after, stage after)
        (["--writes-on", "dev", "--stage", "dev=dev"], 0, {"dev": DEV_ID},
         {DEV_ID: "dev"}),
        (["--writes-on", prod], 0, {"dev": DEV_ID, "prod": prod}, {DEV_ID: "dev"}),
        (["--writes-off", "prod", "--stage", "prod=test"], 0, {"dev": DEV_ID},
         {DEV_ID: "dev", prod: "test"}),
        (["--writes-on", "nope"], 2, None, None),
        (["--stage", "dev=staging"], 2, None, None),
        (["--writes-on", "dev", "--writes-off", "dev"], 2, None, None),
    ]  # fmt: skip
    for flags, code, writes, stages in rows:
        result = runner.invoke(app, ["--json", "clients", "edit", "acme", *flags])
        assert result.exit_code == code, (flags, result.output)
        assert "could not be read" not in result.stderr, flags
        if code == 0:
            body = json.loads(result.stdout)
            assert (body["writes"], body["stage"]) == (writes, stages), flags
    bare = runner.invoke(app, ["--json", "clients", "edit", "acme"])
    assert "`--stage`, `--time-zone`, `--writable`" in json.loads(bare.stdout)[
        "error"
    ]
    saved = ProfileStore.load().get("acme")
    assert saved.writes_on("dev") and not saved.writes_on("prod")
    assert (saved.stage_of("dev"), saved.stage_of("prod")) == ("dev", "test")


def test_a_stop_at_the_send_is_kept_as_maybe_reached_and_named_next_time() -> None:
    """A Ctrl-C at a send: the row says the tenant may have taken it (taken
    as reached), each later step is `unsent`, the caller gets every row id,
    and the stop goes on. The next write to that workspace names it first."""
    tenant = FakeTenant()
    write = LabelWrite("new", steps=2)
    plan = plan_of(tenant, write)
    before = len(journal())

    def connect_stop(target: gate.Target) -> gate.Connection:
        def transmit(request: gate.WriteRequest, ready: Any) -> gate.Sent:
            raise KeyboardInterrupt

        return gate.Connection(read=tenant.read, transmit=transmit)

    ids: list[int] = []
    with pytest.raises(KeyboardInterrupt):
        gate.execute(
            plan, gate.Confirmation(plan.digest), write=write, connect=connect_stop,
            journal=ids,
        )  # fmt: skip
    rows = journal()[before:]
    assert [(r["step"], r["status"]) for r in rows] == [(1, "failed"), (2, "unsent")]
    assert ids == [r["id"] for r in rows]
    assert gate.reached_tenant(rows[0]["status"], rows[0]["detail"])
    assert gate.interrupted(rows[0]["status"], rows[0]["detail"])
    target = plan.target
    assert len(gate.interrupted_steps(target.profile.name, target.workspace_id)) == 1
    # The next write to that workspace says so before it plans.
    from fabricsensei.cli import gate as cli_gate

    said: list[str] = []
    for started in gate.interrupted_steps(target.profile.name, target.workspace_id):
        said.append(cli_gate.INTERRUPTED_BEFORE.format(glyph="!", started=started))
    assert said and "may have taken it" in said[0]


def test_a_caller_reads_its_own_rows_by_id_never_the_newest() -> None:
    """Two runs at once: the rows of one are never taken for the other's."""
    from fabricsensei.cli import deploy as cli_deploy

    tenant = FakeTenant()
    mine: list[int] = []
    plan = plan_of(tenant)
    gate.execute(
        plan, gate.Confirmation(plan.digest), write=LabelWrite("new"),
        connect=connect_to(tenant), journal=mine,
    )  # fmt: skip
    other = plan_of(tenant, LabelWrite("other"))
    gate.execute(
        other, gate.Confirmation(other.digest), write=LabelWrite("other"),
        connect=connect_to(tenant),
    )  # fmt: skip
    got = cli_deploy._journal_rows(mine)
    assert [row["id"] for row in got] == mine
    assert cli_deploy._journal_rows([]) == []
