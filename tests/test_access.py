"""`fs access <client>/<workspace>` (#156): who can reach a workspace.

A fake tenant answers "List Workspace Role Assignments" and the three changes
("Add", "Update" and "Delete Workspace Role Assignment") behind the real send
step, reached through the session factory of `cli/gate.py`. The read of
`fs access` and the principal lookup of `--set` / `--remove` go through the
recorded transport of `conftest.estate_client`. The bodies follow the
documented shapes on learn.microsoft.com. Every name, address and id here is
fictional. Nothing here sends a request.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import activity, gate
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.writes import access
from fabricsensei.fabric import send as send_step
from test_gate import journal, token_for

runner = CliRunner()

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
OTHER_ID = "00000000-0000-0000-0000-0000000000b0"
ANA = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a001"  # Admin, user
TEAM = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a002"  # Member, group
LOADER = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a003"  # Contributor, service principal
BEN = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a004"  # Viewer, user
NEW = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a005"  # no role yet
LIST = f"/workspaces/{DEV_ID}/roleAssignments"


def fixture_rows() -> list[dict[str, Any]]:
    return copy.deepcopy(load_rest_fixture("role_assignments")["value"])


def user(principal_id: str, name: str, upn: str, role: str) -> dict[str, Any]:
    """One documented `WorkspaceRoleAssignment` of a user."""
    return {
        "id": principal_id,
        "principal": {"id": principal_id, "displayName": name, "type": "User",
                      "userDetails": {"userPrincipalName": upn}},
        "role": role,
    }  # fmt: skip


@dataclass
class FakeAccess:
    """The role assignments of `dev`. A change applies to the list unless the
    tenant is `deaf`. With `page`, the list comes in pages of that size."""

    rows: list[dict[str, Any]] = field(default_factory=fixture_rows)
    deaf: bool = False
    page: int = 0
    #: The transport fails before any answer.
    explode: bool = False
    #: The status every change gets instead, with nothing applied.
    answer: int = 0
    #: Applied after the first read: a change by someone else.
    meddle: Any = None
    reads: list[str] = field(default_factory=list)
    sent: list[tuple[str, str, Any]] = field(default_factory=list)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if self.meddle is not None and len(self.reads) == 2:
            self.meddle(self.rows)
        parts = urlsplit(path)
        assert parts.path == LIST, path
        start = int(parse_qs(parts.query).get("continuationToken", ["0"])[0])
        size = self.page or len(self.rows) or 1
        body: dict[str, Any] = {"value": copy.deepcopy(self.rows[start:start + size])}
        if start + size < len(self.rows):
            body["continuationToken"] = str(start + size)
        return body

    def apply(self, method: str, path: str, body: Any) -> None:
        if method == "POST":
            principal = body["principal"]
            self.rows.append({"id": principal["id"], "principal": {
                **principal, "displayName": "New Person"}, "role": body["role"]})
            return
        wanted = path.rsplit("/", 1)[1]
        for row in list(self.rows):
            if row["id"] == wanted:
                if method == "PATCH":
                    row["role"] = body["role"]
                else:
                    self.rows.remove(row)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.explode:
            raise httpx.ConnectError("the fake tenant is down")
        if self.answer:
            return httpx.Response(self.answer)
        body = json.loads(request.content) if request.content else None
        self.sent.append((request.method, request.url.path, body))
        if not self.deaf:
            self.apply(request.method, request.url.path, body)
        return httpx.Response(201 if request.method == "POST" else 200)

    def session(self, profile: Profile) -> cli_gate.Session:
        http = httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid",
            # Signed in as the profile's account: the gate's user check (#155).
            headers={
                "Authorization": "Bearer "
                + token_for(gate.PLACEHOLDER_TENANT, profile.microsoft_account)
            },
        )
        return cli_gate.Session(http=http, read=self.read)


def make_profile(**overrides: Any) -> Profile:
    fields: dict[str, Any] = {
        "name": "acme",
        "tenant_id": gate.PLACEHOLDER_TENANT,
        "writes_allowed_tenant": gate.PLACEHOLDER_TENANT,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": "operator@example.invalid",
        "workspace_map": {"dev": DEV_ID, "prod": PROD_ID},
        "writes": {"dev": DEV_ID, "prod": PROD_ID},
        "stage": {DEV_ID: "dev"},
        "read_only": False,
    }
    return Profile(**{**fields, **overrides})


def save(**overrides: Any) -> Profile:
    store = ProfileStore()
    store.profiles["acme"] = make_profile(**overrides)
    store.save()
    return store.profiles["acme"]


@dataclass
class Bench:
    tenant: FakeAccess
    rest: Any

    def fs(self, *args: str, lead: tuple[str, ...] = ("--json",)):
        """One run. A `--set` or a `--remove` finds its principal in the
        list the fake tenant holds now."""
        if "--set" in args or "--remove" in args:
            self.rest.queue(200, body=self.tenant.read(LIST))
            self.tenant.reads.pop()
        return runner.invoke(app, [*lead, "access", *args], env={"COLUMNS": "200"})

    def planned(self, *args: str) -> dict[str, Any]:
        result = self.fs(*args)
        assert result.exit_code == 2, result.output
        plan = json.loads(result.stdout)
        assert plan["status"] == "planned", plan
        assert self.tenant.sent == []
        # `--plan` (#87): the same plan, exit 0, and nothing sent.
        only = self.fs(*args, "--plan")
        assert only.exit_code == 0, only.output
        assert json.loads(only.stdout)["changes"] == plan["changes"]
        assert self.tenant.sent == []
        return plan


@pytest.fixture
def bench(
    config_home: Any, estate_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Bench:
    config_home.mkdir(parents=True, exist_ok=True)
    save()
    made = Bench(FakeAccess(), estate_client)
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


def label(principal_id: str, name: str, kind: str = "user") -> str:
    """The plan row and the journal key: name, type and id (#156 fix 5)."""
    return f"role of {name} ({kind} {principal_id})"


# -- the read -----------------------------------------------------------------


def test_the_list_reads_every_page_and_shows_an_email_to_a_person_only(
    bench: Bench,
) -> None:
    """Every page, sorted by role. The printed list shows a user's principal
    name; `--json` names a principal by name and id, never by an email. A
    list longer than 20 pages is not read: exit 2, `read`."""
    printed = bench.fs("acme/dev", lead=())
    assert printed.exit_code == 0, printed.output
    assert printed.stdout == (
        "access · acme/dev · 4 role assignment(s) · 1 admin(s)\n"
        "  Admin       Ana Admin · user · ana@acme.example\n"
        "  Member      Data Team · group\n"
        "  Contributor Nightly Loader · service principal\n"
        "  Viewer      Ben Viewer · user · ben@acme.example\n"
    )
    # Two pages: the second one by its continuation token.
    page_one = {"value": fixture_rows()[:2], "continuationToken": "a b/c"}
    bench.rest.queue(200, body=page_one)
    bench.rest.queue(200, body={"value": fixture_rows()[2:]})
    before = len(bench.rest.requests)
    result = bench.fs("acme/dev")
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert (body["count"], body["admins"]) == (4, 1)
    assert body["assignments"][0] == {
        "id": ANA, "principal_id": ANA, "name": "Ana Admin", "type": "User",
        "role": "Admin",
    }  # fmt: skip
    assert "@" not in result.stdout
    urls = [str(r.url) for r in bench.rest.requests[before:]]
    assert urls[1].endswith(f"{LIST}?continuationToken=a%20b%2Fc"), urls
    # 21 pages: not read.
    for _ in range(access.MAX_PAGES):
        bench.rest.queue(200, body=page_one)
    cut = bench.fs("acme/dev")
    assert cut.exit_code == 2
    assert json.loads(cut.stdout)["unanswered"] == ["read"]


# -- the flags ----------------------------------------------------------------


def test_the_flags_name_one_change_or_exit_2_before_any_read(bench: Bench) -> None:
    """One change per plan. Each bad set of flags exits 2 with `flags`, and
    the tenant is not read."""
    rows = [
        (("--add", NEW, "--set", BEN, "--role", "viewer"), "one change per plan"),
        (("--set", BEN), "need --role"),
        (("--set", BEN, "--role", "owner"), "--role takes admin"),
        (("--remove", BEN, "--role", "viewer"), "does not go with --remove"),
        (("--role", "viewer"), "need --add or --set"),
        (("--plan",), "--plan needs --add, --set or --remove"),
        (("--set", BEN, "--role", "viewer", "--principal-type", "user"),
         "goes with --add only"),
        (("--add", NEW, "--role", "viewer"), "--add needs --principal-type"),
        (("--add", NEW, "--role", "viewer", "--principal-type", "everyone"),
         "--add needs --principal-type"),
        (("--add", "ana@acme.example", "--role", "viewer", "--principal-type",
          "user"), "no Graph call"),
    ]  # fmt: skip
    for flags, words in rows:
        before = len(bench.rest.requests)
        result = runner.invoke(app, ["--json", "access", "acme/dev", *flags])
        assert result.exit_code == 2, flags
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["flags"], flags
        assert words in body["error"], (flags, body["error"])
        assert len(bench.rest.requests) == before, flags
    assert bench.tenant.reads == bench.tenant.sent == []


# -- the changes --------------------------------------------------------------


def test_each_change_sends_one_request_of_its_bound_shape(bench: Bench) -> None:
    """An add, a role change and a removal: the plan, then the hash, then
    one request, the read back, a journal row that keeps the old role, and a
    `permission` row of the activity log. A principal is found by its id,
    its user principal name or its display name."""
    rows = [
        # (flags, operation, method, path, body, what, before, after, reaches)
        (("--add", NEW.upper(), "--principal-type", "user", "--role", "viewer"),
         "workspace.access-add", "POST", LIST,
         {"principal": {"id": NEW, "type": "User"}, "role": "Viewer"},
         f"role of user {NEW}", "none", "Viewer",
         f"{NEW} (user) — fs reads no name before the add"),
        (("--set", "BEN@acme.example", "--role", "member"),
         "workspace.access-set", "PATCH", f"{LIST}/{BEN}", {"role": "Member"},
         label(BEN, "Ben Viewer"), "Viewer", "Member", "Ben Viewer (user)"),
        (("--remove", "data team"), "workspace.access-remove", "DELETE",
         f"{LIST}/{TEAM}", None, label(TEAM, "Data Team", "group"), "Member",
         "none", "every member of Data Team (group)"),
        (("--set", LOADER, "--role", "viewer"), "workspace.access-set", "PATCH",
         f"{LIST}/{LOADER}", {"role": "Viewer"},
         label(LOADER, "Nightly Loader", "service principal"),
         "Contributor", "Viewer", "Nightly Loader (service principal)"),
    ]  # fmt: skip
    #: The type the activity row keeps, by the principal it names.
    types = {NEW: "User", BEN: "User", TEAM: "Group", LOADER: "ServicePrincipal"}
    for flags, operation, method, path, body, what, before, after, reaches in rows:
        bench.tenant = FakeAccess()
        plan = bench.planned("acme/dev", *flags)
        assert plan["operation"] == operation
        assert plan["changes"] == [{"what": what, "before": before, "after": after}]
        assert plan["reaches"] == reaches
        assert plan["warnings"] == []
        assert "@" not in json.dumps(plan)
        done = bench.fs("acme/dev", *flags, "--plan-hash", plan["plan_hash"])
        assert done.exit_code == 0, (flags, done.output)
        assert bench.tenant.sent == [(method, path, body)], flags
        row = journal()[-1]
        assert (row["method"], row["path"], row["status"]) == (method, path, "done")
        assert json.loads(row["old_value"]) == {what: before}
        assert json.loads(row["new_value"]) == {what: after}
        assert "@" not in json.dumps(row)
        # `fs logs` shows it as `permission`, with the old and the new role.
        (event,) = activity.query(action=activity.ACTION_PERMISSION, limit=1)
        assert event.source == activity.SOURCE_FS
        assert (event.detail["before"], event.detail["after"]) == (before, after)
        assert event.detail["result"] == "done"
        principal = NEW if method == "POST" else path.rsplit("/", 1)[1]
        assert event.item_id == principal
        assert event.detail["principal_type"] == types[principal]
    logs = runner.invoke(app, ["--json", "logs", "acme", "--action", "permission"])
    assert logs.exit_code == 0, logs.output
    assert json.loads(logs.stdout)["count"] == len(rows)


def test_a_change_to_the_role_a_principal_has_sends_nothing(bench: Bench) -> None:
    """Already in the planned state: exit 0, nothing sent, no journal row,
    no activity row. An add of a principal with another role is refused:
    use `--set`."""
    for flags in (
        ("--set", BEN, "--role", "viewer"),
        ("--add", BEN, "--principal-type", "user", "--role", "viewer"),
    ):
        result = bench.fs("acme/dev", *flags)
        assert result.exit_code == 0, (flags, result.output)
        assert json.loads(result.stdout)["status"] == "noop"
    other = bench.fs("acme/dev", "--add", BEN, "--principal-type", "user",
                     "--role", "admin")  # fmt: skip
    assert other.exit_code == 2
    body = json.loads(other.stdout)
    assert body["unanswered"] == ["principal"]
    assert "already has the role Viewer" in body["error"]
    assert "--set" in body["error"]
    assert bench.tenant.sent == journal() == []
    assert activity.query(action=activity.ACTION_PERMISSION) == []


def test_a_principal_is_one_assignment_of_the_list(bench: Bench) -> None:
    """The object id, the user principal name and the display name are
    matched together. No match exits 2 with `principal`. More than one
    principal across them exits 2 with `ambiguous`, and names each by display
    name, type and the last 4 of its id. A guest's principal name (`#EXT#`)
    matches. Nothing is sent."""
    guest = "aaaaaaaa-aaaa-aaaa-aaaa-00000000a006"
    bench.tenant.rows += [
        user(NEW, "Ben Viewer", "ben2@acme.example", "Member"),
        # A group whose display name is Ben's object id.
        {"id": guest, "role": "Viewer",
         "principal": {"id": guest, "displayName": BEN, "type": "Group"}},
    ]  # fmt: skip
    rows = [
        (("--remove", "nobody@acme.example"), "principal", "has no role assignment"),
        (("--set", "ben viewer", "--role", "admin"), "ambiguous",
         "Ben Viewer (user, …a005), Ben Viewer (user, …a004)"),
        (("--remove", BEN), "ambiguous",
         f"{BEN} (group, …a006), Ben Viewer (user, …a004)"),
    ]  # fmt: skip
    for flags, reason, words in rows:
        result = bench.fs("acme/dev", *flags)
        assert result.exit_code == 2, flags
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], flags
        assert words in body["error"], body["error"]
        assert "@" not in body["error"]
    # By the user principal name, the same name is one principal.
    plan = bench.planned("acme/dev", "--set", "ben2@acme.example", "--role", "viewer")
    assert plan["changes"][0]["what"] == label(NEW, "Ben Viewer")
    # A guest's principal name is kept, and found.
    bench.tenant.rows[-1] = user(
        guest, "Gus Guest", "gus_partner.example#EXT#@acme.example", "Viewer"
    )
    plan = bench.planned(
        "acme/dev", "--set", "GUS_partner.example#EXT#@acme.example", "--role", "member"
    )
    assert plan["changes"][0]["what"] == label(guest, "Gus Guest")
    assert bench.tenant.sent == []


def test_the_last_admin_is_refused_at_the_plan(bench: Bench) -> None:
    """The removal or a lower role of the only Admin: exit 2, `last-admin`,
    the locked line, nothing sent. With a second Admin it plans, and a change
    of the signed-in account's own Admin role warns."""
    for flags in (("--remove", ANA), ("--set", ANA, "--role", "member")):
        result = bench.fs("acme/dev", *flags)
        assert result.exit_code == 2, flags
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["last-admin"]
        assert body["error"] == "refused last admin · add one first"
    printed = bench.fs("acme/dev", "--remove", ANA, lead=())
    assert "✗ refused last admin · add one first" in printed.stderr
    assert bench.tenant.sent == []
    # A second Admin: the plan goes, with the `⚠` rows.
    bench.tenant.rows.append(user(NEW, "Second Admin", "sam@acme.example", "Admin"))
    save(microsoft_account="ANA@acme.example")
    plan = bench.planned("acme/dev", "--set", ANA, "--role", "member")
    assert plan["warnings"] == ["you lose admin on this workspace"]
    other = bench.planned("acme/dev", "--remove", NEW)
    assert other["warnings"] == []
    raise_up = bench.planned("acme/dev", "--set", BEN, "--role", "admin")
    assert raise_up["warnings"] == ["an Admin can change who reaches this workspace"]
    # Admin through groups only: two group Admins, and the account is no
    # direct Admin. Removing either may take the account's own Admin role.
    groups = [
        {"id": gid, "role": "Admin",
         "principal": {"id": gid, "displayName": f"Admins {n}", "type": "Group"}}
        for n, gid in ((1, TEAM), (2, LOADER))
    ]  # fmt: skip
    bench.tenant = FakeAccess(rows=groups)
    save()
    lost = bench.planned("acme/dev", "--remove", TEAM)
    assert lost["warnings"] == [
        "you may lose admin through a group — fs reads no group members"
    ]
    assert lost["reaches"] == "every member of Admins 1 (group)"


def test_the_plan_prints_who_it_reaches_and_prod_asks_for_prod(bench: Bench) -> None:
    """The `reaches` line is pinned under the `does` line. A `prod` workspace
    asks for the word `prod`; a `dev` one asks for the workspace name only."""
    target = gate.Target(make_profile(), "dev")
    plan = gate.make_plan(
        access.AccessChange("remove", TEAM, assignment_id=TEAM),
        target,
        bench.tenant.read,
    )
    assert cli_gate.plan_lines(plan) == [
        "plan · workspace.access-remove · acme/dev · stage dev",
        "  remove Data Team from acme/dev",
        "  reaches every member of Data Team (group)",
        f"  {label(TEAM, 'Data Team', 'group')}: Member → none",
    ]
    assert gate.confirm_words(plan) == ("dev",)
    # The fake's workspace, linked as an unmarked `prod`.
    linked = {"dev": OTHER_ID, "prod": DEV_ID}
    prod = gate.Target(
        make_profile(workspace_map=linked, writes={"prod": DEV_ID}, stage={}), "prod"
    )
    write = access.AccessChange("remove", TEAM, assignment_id=TEAM)
    assert gate.confirm_words(gate.make_plan(write, prod, bench.tenant.read)) == (
        "prod", "prod"
    )  # fmt: skip
    # The reaches line is in the digest: two plans that reach two others differ.
    one = gate.make_plan(write, target, bench.tenant.read)
    other = gate.make_plan(
        access.AccessChange("remove", BEN, assignment_id=BEN), target,
        bench.tenant.read,
    )  # fmt: skip
    assert one.digest == plan.digest != other.digest


def test_an_access_change_after_the_plan_sends_nothing(bench: Bench) -> None:
    """The digest binds every assignment of the workspace: a change by
    someone else between the plan and the send is drift, and a principal
    whose assignment went away is `principal`. A deaf tenant fails the
    verify and the journal keeps the old role."""
    plan = bench.planned("acme/dev", "--set", BEN, "--role", "member")

    def promote(rows: list[dict[str, Any]]) -> None:
        rows[2]["role"] = "Admin"

    bench.tenant = FakeAccess(meddle=promote)
    drift = bench.fs("acme/dev", "--set", BEN, "--role", "member",
                     "--plan-hash", plan["plan_hash"])  # fmt: skip
    assert drift.exit_code == 2
    assert json.loads(drift.stdout)["unanswered"] == ["drift"]
    # The assignment is gone at the plan.
    bench.tenant = FakeAccess()
    gone = gate.Target(save(), "dev")
    write = access.AccessChange("set", BEN, role="Member", assignment_id=BEN)
    bench.tenant.rows.pop()
    with pytest.raises(gate.GateRefused) as refused:
        gate.make_plan(write, gone, bench.tenant.read)
    assert refused.value.reason == "principal"
    # A deaf tenant.
    bench.tenant = FakeAccess(deaf=True)
    plan = bench.planned("acme/dev", "--remove", BEN)
    failed = bench.fs("acme/dev", "--remove", BEN, "--plan-hash", plan["plan_hash"])
    assert failed.exit_code == 2
    row = journal()[-1]
    assert row["status"] == "sent"
    assert row["detail"] == (
        f"the verify did not see: Ben Viewer (user {BEN}) has the role none "
        "(it has Viewer)"
    )
    assert json.loads(row["old_value"]) == {label(BEN, "Ben Viewer"): "Viewer"}
    (event,) = activity.query(action=activity.ACTION_PERMISSION)
    assert event.detail["result"] == "failed"


def test_an_activity_row_is_only_for_a_request_the_tenant_answered(
    bench: Bench,
) -> None:
    """A step that failed before the tenant answered (here the transport)
    writes no `permission` row: nothing reached the tenant. A step the
    tenant answered with an error writes one, `failed`."""
    rows = [
        # (fake tenant, journal detail, activity rows)
        (FakeAccess(explode=True), "the send of step 1 failed (ConnectError)", 0),
        (FakeAccess(answer=500), "the tenant answered status 500 to step 1", 1),
    ]
    for tenant, detail, count in rows:
        bench.tenant = FakeAccess()
        plan = bench.planned("acme/dev", "--remove", BEN)
        bench.tenant = tenant
        result = bench.fs("acme/dev", "--remove", BEN, "--plan-hash", plan["plan_hash"])
        assert result.exit_code == 2, result.output
        row = journal()[-1]
        assert (row["status"], row["detail"]) == ("failed", detail)
        events = activity.query(action=activity.ACTION_PERMISSION)
        assert len(events) == count, detail
    assert events[0].detail["result"] == "failed"


# -- the gate change ----------------------------------------------------------


def test_the_send_step_takes_only_the_bound_access_change() -> None:
    """GATE CHANGE (#156). A PATCH and a DELETE on
    `/workspaces/<ws>/roleAssignments/<id>`, and a POST on the list: each
    only as the one change the access write type binds (its verb, its
    principal, its role, its assignment id), in the checked workspace. Any
    other request on a role assignment path, any other PATCH and the Power
    BI user list of a workspace are refused."""
    tenant = FakeAccess()
    bound = {"workspace_id": DEV_ID, "tenant_id": gate.PLACEHOLDER_TENANT}
    add = gate.AccessBinding("POST", NEW, "User", "Viewer", "")
    change = gate.AccessBinding("PATCH", BEN, "", "Member", BEN)
    remove = gate.AccessBinding("DELETE", BEN, "", "", BEN)
    adds = {"principal": {"id": NEW, "type": "User"}, "role": "Viewer"}
    one = f"{LIST}/{BEN}"
    rows = [
        # (method, path, body, binding, sent?)
        ("POST", LIST, adds, add, True),
        ("PATCH", one, {"role": "Member"}, change, True),
        ("DELETE", one, None, remove, True),
        # No binding, or the binding of another change.
        ("POST", LIST, adds, None, False),
        ("PATCH", one, {"role": "Member"}, None, False),
        ("DELETE", one, None, None, False),
        ("PATCH", one, {"role": "Member"}, remove, False),
        ("DELETE", one, None, change, False),
        ("POST", LIST, adds, change, False),
        # Another assignment, another role, another body, another place.
        ("PATCH", f"{LIST}/{ANA}", {"role": "Member"}, change, False),
        ("DELETE", f"{LIST}/{ANA}", None, remove, False),
        ("PATCH", one, {"role": "Admin"}, change, False),
        ("PATCH", one, {"role": "Member", "x": 1}, change, False),
        ("DELETE", one, {"role": "Member"}, remove, False),
        ("POST", LIST, {**adds, "role": "Admin"}, add, False),
        ("POST", LIST, {"principal": {"id": ANA, "type": "User"}, "role": "Viewer"},
         add, False),
        ("POST", f"{LIST}/{NEW}", adds, add, False),
        ("PATCH", f"{one}?x=1", {"role": "Member"}, change, False),
        ("PATCH", f"{one}/more", {"role": "Member"}, change, False),
        ("PATCH", one.replace(DEV_ID, OTHER_ID), {"role": "Member"}, change, False),
        ("PATCH", one.replace("roleAssignments", "RoleAssignments"),
         {"role": "Member"}, change, False),
        ("POST", f"/workspaces/{DEV_ID}/RoleAssignments", adds, add, False),
        # A PATCH anywhere else, and the Power BI user list.
        ("PATCH", f"/workspaces/{DEV_ID}/items/Sales", {"role": "Member"}, change,
         False),
        ("POST", f"/v1.0/myorg/groups/{DEV_ID}/users", {"x": 1}, None, False),
        ("DELETE", f"/v1.0/myorg/groups/{DEV_ID}/Users/ana", None, remove, False),
    ]  # fmt: skip
    # The `users` and the `permissions` of a model, a report, a dataflow and
    # an item, under both APIs, in any letter case: no write may reach one,
    # with no binding or with the binding of an add.
    group = f"/v1.0/myorg/groups/{DEV_ID}"
    space = f"/workspaces/{DEV_ID}"
    for leaf in ("datasets/ds/users", "reports/rp/users", "dataflows/df/users",
                 "items/it/permissions", "datasets/ds/Users", "items/it/PERMISSIONS",
                 "items/it/permissions/p1"):  # fmt: skip
        for root in (group, space):
            for binding in (None, add):
                rows.append(("POST", f"{root}/{leaf}", adds, binding, False))
        rows.append(("DELETE", f"{space}/{leaf}", None, remove, False))
    sent = []
    for method, path, body, binding, ok in rows:
        request = gate.WriteRequest(method, path, body)
        http = tenant.session(make_profile()).http
        if not ok:
            with pytest.raises(ValueError):
                send_step.send_write(http, request, access=binding, **bound)
            continue
        assert send_step.send_write(http, request, access=binding, **bound).status in (
            200, 201
        )  # fmt: skip
        sent.append((method, path))
    assert [(m, p) for m, p, _ in tenant.sent] == sent


class LookAlike(access.AccessChange):
    """An access change by another class: it gets no binding."""


def test_only_the_access_write_type_gets_the_access_binding() -> None:
    write = access.AccessChange("set", BEN, role="Member", assignment_id=BEN)
    assert gate.access_of(write) == gate.AccessBinding("PATCH", BEN, "", "Member", BEN)
    look_alike = LookAlike("set", BEN, role="Member", assignment_id=BEN)
    assert gate.access_of(look_alike) is None
    assert gate.access_of(access.AccessChange("grant", BEN)) is None
    # A write type that only declares a role assignment request is refused at
    # the send step: no binding reaches it.
    from test_gate import LabelWrite

    assert gate.access_of(LabelWrite("x")) is None


def test_an_access_change_plans_exactly_one_request(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft of the access write type with two requests is refused at the
    plan (`requests`): the one bound change is one request."""
    real = access.AccessChange.plan

    def twice(self: access.AccessChange, target: Any, read: Any) -> gate.Draft:
        draft = real(self, target, read)
        return gate.Draft(
            does=draft.does, changes=draft.changes,
            requests=draft.requests * 2, revision=draft.revision,
        )  # fmt: skip

    write = access.AccessChange("remove", BEN, assignment_id=BEN)
    target = gate.Target(make_profile(), "dev")
    assert gate.make_plan(write, target, bench.tenant.read).draft.requests
    monkeypatch.setattr(access.AccessChange, "plan", twice)
    with pytest.raises(gate.GateRefused) as refused:
        gate.make_plan(write, target, bench.tenant.read)
    assert refused.value.reason == "requests"
    result = bench.fs("acme/dev", "--remove", BEN)
    assert result.exit_code == 2
    assert json.loads(result.stdout)["unanswered"] == ["requests"]
    assert bench.tenant.sent == []
