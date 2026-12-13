"""`fs git status|commit|update` (#152): a workspace and its Git branch.

A fake tenant answers "Git - Get Connection", "Git - Get Status", the
operation reads, and the two POSTs ("Git - Commit To Git", "Git - Update From
Git"), behind the real send step, reached through the session factory of
`cli/gate.py`. `fs git status` reads through the recorded transport of
`conftest.estate_client`. The bodies follow the documented shapes on
learn.microsoft.com. Every name, id and hash here is fictional. Nothing here
sends a request, and no wait sleeps: `time.sleep` is replaced.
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

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate
from fabricsensei.core.contract import SCHEMA_VERSION
from fabricsensei.core.profiles import Profile, ProfileStore
from fabricsensei.core.writes import git
from fabricsensei.fabric.client import RestError
from test_gate import REAL_LOOKING, journal, token_for

runner = CliRunner()

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000a0"
OPERATION_ID = "aaaaaaaa-aaaa-aaaa-aaaa-00000000ee01"
HEAD = "a" * 39 + "1"
REMOTE = "a" * 39 + "2"
NEW = "a" * 39 + "3"
SALES = "aaaaaaaa-aaaa-aaaa-aaaa-000000000301"
ORDERS = "aaaaaaaa-aaaa-aaaa-aaaa-000000000302"
REPORT = "aaaaaaaa-aaaa-aaaa-aaaa-000000000402"
TWIN_A = "aaaaaaaa-aaaa-aaaa-aaaa-000000000501"
TWIN_B = "aaaaaaaa-aaaa-aaaa-aaaa-000000000502"
GIT = f"/workspaces/{DEV_ID}/git"
COMMIT_PATH = f"{GIT}/commitToGit"
UPDATE_PATH = f"{GIT}/updateFromGit"


def connection(state: str = "ConnectedAndInitialized") -> dict[str, Any]:
    """The answer of "Git - Get Connection" (GitHub, with a custom domain)."""
    if state == "NotConnected":
        return {"gitProviderDetails": None, "gitSyncDetails": None,
                "gitConnectionState": state}  # fmt: skip
    return {
        "gitProviderDetails": {
            "gitProviderType": "GitHub", "ownerName": "acme-data",
            "repositoryName": "fabric-estate", "branchName": "main",
            "directoryName": "/workspace", "customDomainName": "git.acme.example",
        },
        "gitSyncDetails": {"head": HEAD, "lastSyncTime": "2026-10-01T09:26:43"},
        "gitConnectionState": state,
        "gitConnectionType": "Full",
    }  # fmt: skip


def change(
    name: str, kind: str, ids: dict[str, str], *, local: str = "", remote: str = "",
    conflict: str = "None",
) -> dict[str, Any]:
    """One `ItemChange` of "Git - Get Status"."""
    row: dict[str, Any] = {
        "itemMetadata": {"itemIdentifier": ids, "itemType": kind, "displayName": name},
        "conflictType": conflict,
    }
    if local:
        row["workspaceChange"] = local
    if remote:
        row["remoteChange"] = remote
    return row


SALES_LOCAL = change("Sales", "SemanticModel", {"objectId": SALES}, local="Modified")
ORDERS_LOCAL = change(
    "Orders", "SemanticModel", {"objectId": ORDERS, "logicalId": TWIN_A},
    local="Added",
)  # fmt: skip
REPORT_REMOTE = change("Sales Report", "Report", {"logicalId": REPORT}, remote="Added")
CLASH = change(
    "Sales Report", "Report", {"objectId": REPORT}, local="Modified",
    remote="Modified", conflict="Conflict",
)  # fmt: skip


def status(*changes: dict[str, Any], head: str = HEAD, remote: str = REMOTE) -> dict:
    return {"workspaceHead": head, "remoteCommitHash": remote,
            "changes": copy.deepcopy(list(changes))}  # fmt: skip


def ready(*more: dict[str, Any]) -> dict:
    """A workspace at the head of its branch, with two workspace changes: a
    commit can go."""
    return status(SALES_LOCAL, ORDERS_LOCAL, *more, remote=HEAD)


@dataclass
class FakeGit:
    """One workspace `dev` connected to Git. A commit or an update applies
    to the status, unless the tenant is `deaf`. `busy` status reads answer
    `202` first. The POST answers `answer`, with an operation that walks
    `states` (the last one repeats)."""

    link: dict[str, Any] = field(default_factory=connection)
    state: dict[str, Any] = field(
        default_factory=lambda: status(SALES_LOCAL, ORDERS_LOCAL, REPORT_REMOTE)
    )
    answer: int = 202
    headers: dict[str, str] = field(
        default_factory=lambda: {
            "Location": f"https://tenant.invalid/v1/operations/{OPERATION_ID}",
            "x-ms-operation-id": OPERATION_ID,
            "Retry-After": "30",
        }
    )
    states: list[dict[str, Any]] = field(
        default_factory=lambda: [{"status": "Running"}, {"status": "Succeeded"}]
    )
    deaf: bool = False
    busy: int = 0
    reads: list[str] = field(default_factory=list)
    sent: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if path == f"{GIT}/connection":
            return copy.deepcopy(self.link)
        if path == f"{GIT}/status":
            if self.busy:
                self.busy -= 1
                raise RestError("GET git/status: not JSON", status_code=202)
            return copy.deepcopy(self.state)
        if path == f"/operations/{OPERATION_ID}":
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        raise AssertionError(f"an unplanned read: {path}")

    def apply(self, path: str, body: dict[str, Any]) -> None:
        rows = self.state["changes"]
        if path == COMMIT_PATH:
            ids = {value for item in body["items"] for value in item.values()}
            self.state["changes"] = [
                row for row in rows
                if not ("workspaceChange" in row
                        and set(row["itemMetadata"]["itemIdentifier"].values()) & ids)
            ]  # fmt: skip
            self.state["workspaceHead"] = self.state["remoteCommitHash"] = NEW
        else:
            self.state["changes"] = [row for row in rows if "remoteChange" not in row]
            self.state["workspaceHead"] = body["remoteCommitHash"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.sent.append((request.method, request.url.path, body))
        if not self.deaf:
            self.apply(request.url.path, body)
        return httpx.Response(self.answer, headers=self.headers)

    def session(self, profile: Profile) -> cli_gate.Session:
        self.opened.append(profile.name)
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
    store.save()
    return store.profiles["acme"]


@dataclass
class Bench:
    tenant: FakeGit
    rest: Any
    slept: list[float]

    def fs(self, *args: str, lead: tuple[str, ...] = ("--json",)):
        return runner.invoke(app, [*lead, *args], env={"COLUMNS": "200"})

    def planned(self, *args: str) -> dict[str, Any]:
        """The plan of a write, with no terminal: exit 2 and a hash."""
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
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    made = Bench(FakeGit(), estate_client, slept)
    monkeypatch.setattr(cli_gate, "open_session", lambda p: made.tenant.session(p))
    return made


# -- the read -----------------------------------------------------------------


def test_status_reads_the_connection_and_each_changed_item(bench: Bench) -> None:
    """Two reads: the connection, then the status. The repo and the branch
    are shown, a host never (no custom domain, no URL in a name). Exit 0 in
    sync, 1 when an item or a head differs, and 1 when there is no Git to
    compare (#87: a finding, not a read that failed). 2 when the status is
    not ready or a read failed."""
    leaky = change("Sales https://leak.example.invalid", "Report",
                   {"objectId": REPORT}, remote="Deleted")  # fmt: skip
    same = change("Twin", "Notebook", {"objectId": TWIN_B}, local="Modified",
                  remote="Modified", conflict="SameChanges")  # fmt: skip
    rows = [
        # (connection, status (or a status code), exit, states, unanswered
        #  or the `connection` word)
        (connection(), status(head=HEAD, remote=HEAD), 0, []),
        (connection(), status(head=HEAD, remote=REMOTE), 1, []),
        (connection(), status(SALES_LOCAL, REPORT_REMOTE, CLASH, same), 1,
         ["workspace change", "remote change", "conflict", "same change"]),
        (connection(), status(leaky), 1, ["remote change"]),
        (connection("NotConnected"), None, 1, "not connected"),
        (connection("Connected"), None, 1, "not initialized"),
        (connection(), 202, 2, "busy"),
        (connection(), 404, 2, "read"),
        (connection(), status(head=""), 1, "connected"),
    ]  # fmt: skip
    for link, answer, code, want in rows:
        bench.rest.queue(200, body=link)
        if isinstance(answer, int):
            # The documented `202` has no body: the queue would give one.
            bench.rest.scripted.append(httpx.Response(answer))
        elif answer is not None:
            bench.rest.queue(200, body=answer)
        before = len(bench.rest.requests)
        result = bench.fs("git", "status", "acme/dev")
        assert result.exit_code == code, (want, result.output)
        body = json.loads(result.stdout)
        paths = [r.url.path for r in bench.rest.requests[before:]]
        assert paths[0] == f"/v1/workspaces/{DEV_ID}/git/connection", want
        if code == 2:
            assert body["unanswered"] == [want], body
            assert len(paths) == (1 if answer is None else 2), want
            continue
        if isinstance(want, str):
            # No Git to compare: the keys of a status, no head, no change.
            assert "unanswered" not in body and body["connection"] == want, body
            assert (body["workspace_head"], body["remote_commit"]) == (None, None)
            assert (body["in_sync"], body["count"], body["changes"]) == (
                False, 0, []
            )
            assert "Fabric portal" in body["note"] or "no commit" in body["note"]
            assert len(paths) == (1 if answer is None else 2), want
            continue
        assert (body["connection"], body["note"]) == ("connected", None)
        assert (body["repository"], body["branch"], body["provider"]) == (
            "acme-data/fabric-estate", "main", "GitHub"
        )
        assert [row["state"] for row in body["changes"]] == want
        assert "example" not in result.stdout, "a host is cut"
        assert body["in_sync"] is (code == 0)
    # The words of the note: the portal path, no URL, no id.
    refusals = [("NotConnected", "is not connected to Git"),
                ("Connected", "is connected to Git but not initialized")]  # fmt: skip
    for state, words in refusals:
        bench.rest.queue(200, body=connection(state))
        body = json.loads(bench.fs("git", "status", "acme/dev").stdout)
        assert body["note"] == (
            f"acme/dev {words}. fs does not "
            + ("connect a workspace: connect" if state == "NotConnected"
               else "initialize a connection: finish")
            + " it in the Fabric portal: Workspace settings, then Git integration."
        ), state  # fmt: skip
    bench.rest.queue(200, body=connection("NotConnected"))
    printed = bench.fs("git", "status", "acme/dev", lead=())
    assert printed.exit_code == 1
    assert printed.stdout.startswith(
        "git · acme/dev · not connected\n⚠ acme/dev is not connected to Git."
    ), printed.stdout
    # The printed status.
    bench.rest.queue(200, body=connection())
    bench.rest.queue(200, body=status(SALES_LOCAL, CLASH))
    printed = bench.fs("git", "status", "acme/dev", lead=())
    assert printed.exit_code == 1
    assert printed.stdout == (
        "git · acme/dev · GitHub · acme-data/fabric-estate · branch main\n"
        "  folder: /workspace\n"
        "  workspace head aaaaaaa · remote head aaaaaaa\n"
        "⚠ workspace change · Sales (SemanticModel) · Modified in the workspace\n"
        "✗ conflict · Sales Report (Report) · Modified in the workspace, "
        "Modified in Git\n"
    )


# -- the writes ---------------------------------------------------------------


def test_a_commit_sends_one_selective_post_of_the_planned_items(bench: Bench) -> None:
    """Every item with a workspace change, or the named ones. The body names
    the items by id and the workspace head; the verify waits on the
    operation, then reads the status back: the remote head moved and no
    committed item has a workspace change left."""
    sales = {"objectId": SALES}
    orders = {"objectId": ORDERS, "logicalId": TWIN_A}
    typed = "fix for ops@example.invalid"
    rows = [
        # (flags, items in the body, rows, deaf, exit, journal detail)
        ((), [orders, sales], ["Orders (SemanticModel)", "Sales (SemanticModel)"],
         False, 0, ""),
        (("--item", "sales", "--message", typed), [sales],
         ["Sales (SemanticModel)"], False, 0, ""),
        ((), [orders, sales], ["Orders (SemanticModel)", "Sales (SemanticModel)"],
         True, 2, "the verify did not see: the remote head moved (it is still "
         "aaaaaaa), Orders (SemanticModel) has no workspace change left (it still "
         "has one), Sales (SemanticModel) has no workspace change left (it still "
         "has one)"),
    ]  # fmt: skip
    for flags, items, labels, deaf, code, detail in rows:
        bench.tenant = FakeGit(state=ready(), deaf=deaf)
        line = ("git", "commit", "acme/dev", *flags)
        plan = bench.planned(*line)
        assert plan["operation"] == "workspace.git-commit"
        assert plan["does"].startswith(
            f"commit the current content of {len(items)} item(s) of acme/dev to "
            "acme-data/fabric-estate, branch main, folder /workspace"
        ), flags
        assert [row["what"] for row in plan["changes"]] == [*labels, "remote head"]
        assert plan["changes"][-1] == {
            "what": "remote head", "before": "aaaaaaa", "after": "a new commit"
        }
        done = bench.fs(*line, "--plan-hash", plan["plan_hash"])
        assert done.exit_code == code, (flags, done.output)
        want = {"mode": "Selective", "workspaceHead": HEAD, "items": items}
        if "--message" in flags:
            # Git gets the text as typed; the plan and `--json` show it cut.
            want["comment"] = typed
            assert plan["does"].endswith(": 'fix for [email]'")
            assert "example" not in done.stdout + json.dumps(journal())
        assert bench.tenant.sent == [("POST", COMMIT_PATH, want)], flags
        assert journal()[-1]["detail"] == detail, flags
    # The Retry-After first, then one read every 10 s.
    assert bench.slept[:2] == [30.0, 10.0]
    # Nothing to commit: already in the planned state, nothing sent.
    bench.tenant = FakeGit(state=status(head=HEAD, remote=HEAD))
    nothing = bench.fs("git", "commit", "acme/dev")
    assert nothing.exit_code == 0, nothing.output
    assert json.loads(nothing.stdout)["status"] == "noop"
    assert bench.tenant.sent == []


def test_an_update_sends_both_heads_and_reads_the_new_head_back(bench: Bench) -> None:
    """The plan lists each item that changed in Git and the head move. The
    body carries `remoteCommitHash`, `workspaceHead` and the consent to
    override incoming items; an item with only a workspace change is a `⚠`
    row. The verify reads the workspace head back."""
    bench.tenant = FakeGit()
    line = ("git", "update", "acme/dev")
    plan = bench.planned(*line)
    assert plan["operation"] == "workspace.git-update"
    assert plan["does"] == (
        "update acme/dev from acme-data/fabric-estate, branch main, folder "
        "/workspace, to commit aaaaaaa"
    )
    assert plan["changes"] == [
        {"what": "Sales Report (Report)", "before": "Added in Git",
         "after": "added to the workspace"},
        {"what": "workspace head", "before": "aaaaaaa", "after": "aaaaaaa"},
    ]  # fmt: skip
    assert plan["warnings"] == [
        "2 item(s) have workspace changes that are not in Git: Orders "
        "(SemanticModel), Sales (SemanticModel) — the update does not commit them"
    ]
    done = bench.fs(*line, "--plan-hash", plan["plan_hash"])
    assert done.exit_code == 0, done.output
    assert bench.tenant.sent == [("POST", UPDATE_PATH, {
        "remoteCommitHash": REMOTE, "workspaceHead": HEAD,
        "options": {"allowOverrideItems": True},
    })]  # fmt: skip
    # A deaf tenant: the head did not move.
    bench.tenant = FakeGit(deaf=True)
    plan = bench.planned(*line)
    assert bench.fs(*line, "--plan-hash", plan["plan_hash"]).exit_code == 2
    assert journal()[-1]["detail"] == (
        "the verify did not see: the workspace head is aaaaaaa (it is aaaaaaa), "
        "Sales Report (Report) has no remote change left (it still has one)"
    )
    # In sync: nothing to send.
    bench.tenant = FakeGit(state=status(head=HEAD, remote=HEAD))
    assert json.loads(bench.fs(*line).stdout)["status"] == "noop"
    assert bench.tenant.sent == []


def test_a_conflict_refuses_an_update_unless_one_policy_is_named(
    bench: Bench,
) -> None:
    """Without a policy, a conflict refuses an update: exit 2, `conflict`,
    the portal path in words, no URL and no id. `--allow-override` sends
    `PreferRemote`, `--keep-workspace` sends `PreferWorkspace`: each a `⚠`
    row and a digest of its own. Both together refuse (`flags`)."""
    bench.tenant = FakeGit(state=status(SALES_LOCAL, CLASH))
    result = bench.fs("git", "update", "acme/dev")
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["unanswered"] == ["conflict"]
    assert body["error"] == (
        "1 item(s) of acme/dev conflict with Git: Sales Report (Report) — "
        "nothing was sent. Resolve them in the Fabric portal: open the "
        "workspace, then Source control. Or run `fs git update acme/dev "
        "--allow-override` (the Git side overwrites the workspace side) or "
        "`--keep-workspace` (the workspace side stays)."
    )
    assert bench.tenant.sent == [] and journal() == []
    rows = [
        # (flag, policy sent, ⚠ row, the conflict row's after)
        ("--allow-override", "PreferRemote",
         "--allow-override: Git overwrites the workspace side of 1 item(s) in "
         "conflict: Sales Report (Report)", "taken from Git"),
        ("--keep-workspace", "PreferWorkspace",
         "--keep-workspace: the workspace side of 1 item(s) in conflict stays, "
         "and Git's change to each is not taken: Sales Report (Report)",
         "the workspace side stays"),
    ]  # fmt: skip
    for flag, policy, warning, after in rows:
        bench.tenant = FakeGit(state=status(SALES_LOCAL, CLASH))
        line = ("git", "update", "acme/dev", flag)
        plan = bench.planned(*line)
        assert plan["warnings"][0] == warning, flag
        assert plan["changes"][0] == {
            "what": "Sales Report (Report)",
            "before": "Modified in Git, Modified in the workspace",
            "after": after,
        }, flag
        assert bench.fs(*line, "--plan-hash", plan["plan_hash"]).exit_code == 0
        assert bench.tenant.sent[0][2]["conflictResolution"] == {
            "conflictResolutionType": "Workspace",
            "conflictResolutionPolicy": policy,
        }, flag
    # Both: refused before any read.
    bench.tenant = FakeGit(state=status(SALES_LOCAL, CLASH))
    both = bench.fs("git", "update", "acme/dev", "--allow-override", "--keep-workspace")
    assert both.exit_code == 2
    assert json.loads(both.stdout)["unanswered"] == ["flags"]
    assert bench.tenant.reads == [] and bench.tenant.sent == []
    # Each flag is bound: the same tenant, three digests.
    target = gate.Target(save(), "dev")
    bench.tenant = FakeGit()
    reader = cli_gate.connect(target).read
    digests = {
        gate.make_plan(git.GitUpdate(**flags), target, reader).digest
        for flags in ({}, {"allow_override": True}, {"keep_workspace": True})
    }
    assert len(digests) == 3


def test_a_commit_to_a_workspace_behind_its_branch_is_refused(bench: Bench) -> None:
    """A workspace head that is not the remote head refuses a commit with
    `behind`, a conflict in it or not: a conflict needs a remote change."""
    for state in (status(SALES_LOCAL), status(SALES_LOCAL, CLASH),
                  status(head=HEAD, remote=REMOTE)):  # fmt: skip
        bench.tenant = FakeGit(state=state)
        result = bench.fs("git", "commit", "acme/dev")
        assert result.exit_code == 2
        body = json.loads(result.stdout)
        assert body == {
            "error": "acme/dev is behind its branch — run fs git update acme/dev "
            "first. Nothing was sent.",
            "unanswered": ["behind"],
            "schema_version": SCHEMA_VERSION,
        }
        assert bench.tenant.sent == []


def move_heads(fake: FakeGit, *keys: str) -> None:
    for key in keys:
        fake.state[key] = NEW


def reconnect(fake: FakeGit, key: str, value: str) -> None:
    fake.link["gitProviderDetails"][key] = value


def restate(fake: FakeGit, name: str, **sides: str) -> None:
    (row,) = [r for r in fake.state["changes"]
              if r["itemMetadata"]["displayName"] == name]  # fmt: skip
    row.update(sides)


def test_the_plan_hash_binds_the_heads_the_connection_and_each_item(
    bench: Bench,
) -> None:
    """The digest holds both heads, the identity of the Git connection and
    the state of every changed item, conflicts included: a change to any of
    them between the plan and the hash run makes the hash stale
    (`plan-hash`), and nothing is sent. The provider, the heads (their
    first 7 digits stay the same) and the items outside the plan rows
    change nothing the plan shows: only the revision sees them."""
    rows = [
        # (command, flags, what changes after the plan)
        ("commit", (), lambda f: move_heads(f, "workspaceHead", "remoteCommitHash")),
        ("update", (), lambda f: move_heads(f, "workspaceHead")),
        ("update", (), lambda f: move_heads(f, "remoteCommitHash")),
        ("commit", (), lambda f: reconnect(f, "gitProviderType", "AzureDevOps")),
        ("update", (), lambda f: reconnect(f, "ownerName", "acme-other")),
        ("commit", (), lambda f: reconnect(f, "branchName", "release")),
        ("update", (), lambda f: reconnect(f, "directoryName", "/other")),
        # An item outside the commit, and a local-only item of an update.
        ("commit", ("--item", "Sales"),
         lambda f: restate(f, "Orders", workspaceChange="Deleted")),
        ("update", (), lambda f: restate(f, "Sales", workspaceChange="Deleted")),
        # A new conflict under --allow-override, on an item already listed.
        ("update", ("--allow-override",),
         lambda f: restate(f, "Sales Report", conflictType="SameChanges")),
        ("update", ("--allow-override",),
         lambda f: restate(f, "Sales Report", workspaceChange="Modified",
                           conflictType="Conflict")),
    ]  # fmt: skip
    for command, flags, change_it in rows:
        bench.tenant = FakeGit(state=ready() if command == "commit" else status(
            SALES_LOCAL, ORDERS_LOCAL, REPORT_REMOTE))  # fmt: skip
        line = ("git", command, "acme/dev", *flags)
        plan = bench.planned(*line)
        change_it(bench.tenant)
        result = bench.fs(*line, "--plan-hash", plan["plan_hash"])
        key = (command, flags)
        assert result.exit_code == 2, (key, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["plan-hash"], (key, body)
        assert "the plan changed since this hash was printed" in body["error"]
        assert bench.tenant.sent == [], key
    # The control: nothing changed, the same hash runs.
    bench.tenant = FakeGit(state=ready())
    plan = bench.planned("git", "commit", "acme/dev")
    done = bench.fs("git", "commit", "acme/dev", "--plan-hash", plan["plan_hash"])
    assert done.exit_code == 0, done.output


def test_a_git_write_refuses_at_plan_time_and_sends_nothing(bench: Bench) -> None:
    """No Git connection, a status not ready, no hash, an item fs cannot
    commit, a long message: exit 2 before any hash. A refused tenant and a
    read-only client read nothing at all."""
    no_ids = change("Bare", "Report", {}, local="Modified")
    twins = [
        change("Twin", "Report", {"objectId": TWIN_A}, local="Modified"),
        change("Twin", "Notebook", {"objectId": TWIN_B}, local="Modified"),
    ]
    rows = [
        # (fake, profile overrides, command flags, unanswered, words)
        (FakeGit(link=connection("NotConnected")), {}, ("commit",), "git",
         "acme/dev is not connected to Git — nothing was sent."),
        (FakeGit(link=connection("Connected")), {}, ("update",), "git",
         "but not initialized — nothing was sent."),
        (FakeGit(busy=1), {}, ("commit",), "busy",
         "Fabric is still working out the Git status of acme/dev — nothing was sent."),
        (FakeGit(state=status(SALES_LOCAL, head="")), {}, ("commit",), "git",
         "names no commit hash"),
        (FakeGit(state=ready()), {}, ("commit", "--item", "Nope"), "item",
         "acme/dev has no changed item named 'Nope'"),
        (FakeGit(state=ready(REPORT_REMOTE)), {}, ("commit", "--item", "sales report"),
         "item", "Sales Report (Report) has no workspace change to commit (it has "
         "a remote change)"),
        (FakeGit(state=status(*twins, remote=HEAD)), {}, ("commit", "--item", "Twin"),
         "ambiguous", "'Twin' names more than one changed item: Twin (Notebook), "
         "Twin (Report)"),
        (FakeGit(state=status(no_ids, remote=HEAD)), {}, ("commit",), "item",
         "Bare (Report) has no item id fs can send"),
        (FakeGit(), {}, ("commit", "--message", "x" * 301), "message",
         "--message holds 301 characters, and Git takes 300 at most"),
        (FakeGit(), {"tenant_id": REAL_LOOKING}, ("update",), "tenant",
         "writes are not allowed"),
        (FakeGit(), {"read_only": True}, ("commit",), "read-only", "read-only"),
        (FakeGit(), {"writes": {"prod": PROD_ID}}, ("commit",), "writes-off",
         "writes are off for acme/dev"),
        (FakeGit(), {}, ("status",), "scope", "invalid scope"),
    ]  # fmt: skip
    for fake, overrides, flags, reason, words in rows:
        save(**overrides)
        bench.tenant = fake
        scope = "acme" if reason == "scope" else "acme/dev"
        result = bench.fs("git", flags[0], scope, *flags[1:])
        assert result.exit_code == 2, (flags, result.output)
        body = json.loads(result.stdout)
        assert body["unanswered"] == [reason], (flags, body)
        assert words in body["error"], (flags, body["error"])
        assert "plan_hash" not in body and fake.sent == [], flags
        if reason in {"tenant", "read-only", "message", "scope"}:
            assert fake.reads == [], (flags, fake.reads)
        if reason == "git":
            assert f"{GIT}/status" not in fake.reads[:1], flags
    assert journal() == []


def test_the_wait_follows_the_operation_of_the_send(bench: Bench) -> None:
    """A `200` ends in the call. A `202` waits its `Retry-After`, then reads
    the operation every 10 s, 15 minutes at most; an operation that did not
    succeed is unmet with its error code. A status read back that answers
    `202` reads again."""
    target = gate.Target(save(), "dev")
    write_ok = {"status": "Succeeded"}
    rows = [
        # (answer, states, busy reads after, unmet, waits)
        (200, [write_ok], 0, [], []),
        (202, [{"status": "Running"}, write_ok], 0, [], [30.0, 10.0]),
        (202, [{"status": "Failed", "error": {"errorCode": "WorkspaceHeadMismatch"}}],
         0, ["operation Succeeded (it ended Failed, WorkspaceHeadMismatch)"], [30.0]),
        (202, [{"status": "Running"}], 0,
         ["the end of the operation (still running after 15 minutes)"],
         [30.0, *[10.0] * 89]),
        (202, [write_ok], 2, [], [30.0, 10.0, 10.0]),
        (202, [write_ok], 6,
         ["the Git status after the send (Fabric was still working it out)"],
         [30.0, *[10.0] * 5]),
        (204, [write_ok], 0, ["an answer of 200 or 202 (it was 204)"], []),
    ]  # fmt: skip
    for answer, states, busy, unmet, waits in rows:
        bench.tenant = FakeGit(answer=answer, states=states)
        slept: list[float] = []
        write = git.GitUpdate(sleep=slept.append)
        connection_ = cli_gate.connect(target)
        plan = gate.make_plan(write, target, connection_.read)
        sent = connection_.transmit(plan.draft.requests[0], lambda: None)
        bench.tenant.busy = busy
        got = list(write.verify(plan, connection_.read, (sent,)))
        assert got == unmet, (answer, states, busy)
        assert slept == waits, (answer, states, busy)
    # The operation is read only by the id the send got back.
    reads = [p for p in bench.tenant.reads if p.startswith("/operations/")]
    assert set(reads) <= {f"/operations/{OPERATION_ID}"}
