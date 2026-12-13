"""`fs pipeline` (#153): list deployment pipelines, and deploy one stage
through the write gate.

This is a gate change: the deploy path is `/deploymentPipelines/<id>/deploy`,
not a workspace path. The gate's target is the TARGET STAGE's workspace; the
gate binds that stage to it at each plan (`gate.bind_pipeline`), and the send
step takes that one POST for the bound pipeline and stage only.

A fake tenant (`FakePipeline`) answers the reads and the one POST, behind the
real send step, reached through the session factory of `cli/gate.py` as in
`tests/test_gate.py`. Nothing here sends a request, and nothing sleeps.

The bodies follow the documented shapes on learn.microsoft.com ("Deployment
Pipelines - List Deployment Pipeline Stages", "List Deployment Pipeline Stage
Items", "Deploy Stage Content", "Long Running Operations - Get Operation
State"). Every name and id here is fictional.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate, writes
from fabricsensei.core.profiles import Profile
from fabricsensei.core.writes import stage_deploy
from fabricsensei.fabric import send as send_step
from test_gate import (
    DEV_ID,
    OTHER_ID,
    PROD_ID,
    journal,
    make_profile,
    save,
    send_step_hooks,
    token_for,
)

runner = CliRunner()

PIPELINE = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000b1"
OTHER_PIPELINE = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000b2"
DEV_STAGE = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000e0"
TEST_STAGE = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000e1"
PROD_STAGE = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000e2"
OPERATION = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000f0"
BEFORE = "2026-10-01T09:00:00Z"
AFTER = "2026-10-14T12:00:00Z"
#: A third linked workspace, `sandbox`, with writes off: a source is only read.
SANDBOX_ID = "00000000-0000-0000-0000-0000000000c0"


def profile_of(**changes: Any) -> Profile:
    """`acme` links sandbox, dev and prod. Writes on in dev and prod only."""
    base: dict[str, Any] = {
        "workspace_map": {"sandbox": SANDBOX_ID, "dev": DEV_ID, "prod": PROD_ID},
        "writes": {"dev": DEV_ID, "prod": PROD_ID},
    }
    return make_profile(**{**base, **changes})


def item_id(n: int) -> str:
    return f"aaaaaaaa-aaaa-aaaa-aaaa-0000000001{n:02d}"


# -- documented shapes, fictional values -----------------------------------


def stage(stage_id: str, order: int, name: str, workspace: str | None) -> dict:
    """One row of "List Deployment Pipeline Stages"."""
    row: dict[str, Any] = {
        "id": stage_id,
        "order": order,
        "displayName": name,
        "description": "A fictional stage.",
        "isPublic": False,
    }
    if workspace:
        row |= {"workspaceId": workspace, "workspaceName": f"{name} space"}
    return row


def stage_item(n: int, name: str, kind: str, **more: Any) -> dict:
    """One row of "List Deployment Pipeline Stage Items"."""
    return {"itemId": item_id(n), "itemDisplayName": name, "itemType": kind, **more}


def stages(dev: str | None = SANDBOX_ID, test: str = DEV_ID, prod: str = PROD_ID):
    """Development on `sandbox` (writes off), Test on `dev` (marked dev),
    Production on `prod` (no mark: prod)."""
    return [
        stage(DEV_STAGE, 0, "Development", dev),
        stage(TEST_STAGE, 1, "Test", test),
        stage(PROD_STAGE, 2, "Production", prod),
    ]


def dev_items() -> list[dict]:
    return [
        stage_item(1, "Sales", "SemanticModel", targetItemId=item_id(11)),
        stage_item(2, "Sales Overview", "Report"),
    ]


def target_items(deployed: bool = False) -> list[dict]:
    """The Test stage: the model, deployed before, and a report only there.
    After a deploy the model has a new time and the report from Development
    is there too."""
    rows = [
        stage_item(11, "Sales", "SemanticModel", sourceItemId=item_id(1),
                   lastDeploymentTime=AFTER if deployed else BEFORE),
        stage_item(13, "Old Report", "Report"),
    ]  # fmt: skip
    if deployed:
        rows.append(
            stage_item(12, "Sales Overview", "Report", sourceItemId=item_id(2),
                       lastDeploymentTime=AFTER)
        )  # fmt: skip
    return rows


def op_state(status: str, code: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"status": status, "percentComplete": 100}
    if code:
        body["error"] = {"errorCode": code, "message": "A fictional message."}
    return body


# -- the fake tenant --------------------------------------------------------


@dataclass
class FakePipeline:
    """The stage list, the items of each stage, the answer to the POST and
    the operation states in order (the last one repeats). A POST that
    reached the tenant deploys: the stages of `after` then read their new
    items, unless `deaf`."""

    stage_rows: list[dict] = field(default_factory=stages)
    items: dict[str, list[dict]] = field(
        default_factory=lambda: {
            DEV_STAGE: dev_items(),
            TEST_STAGE: target_items(),
            PROD_STAGE: [],
        }
    )
    answer: int = 202
    states: list[dict] = field(default_factory=lambda: [op_state("Succeeded")])
    deaf: bool = False
    #: The stage items after a deploy reached the tenant.
    after: dict[str, list[dict]] = field(
        default_factory=lambda: {TEST_STAGE: target_items(deployed=True)}
    )
    reads: list[str] = field(default_factory=list)
    posts: list[str] = field(default_factory=list)
    bodies: list[dict] = field(default_factory=list)
    #: The stage list answer once a POST reached the tenant: a list of rows
    #: (a stage reassigned while the deploy runs), a raw body, or an error
    #: the read raises. `None`: the stages stay.
    stage_answer_after: Any = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(f"{request.method} {request.url.path}")
        self.bodies.append(json.loads(request.content))
        if not self.deaf:
            self.items.update(self.after)
        headers = {
            "Location": f"https://tenant.invalid/v1/operations/{OPERATION}",
            "x-ms-operation-id": OPERATION,
        }
        return httpx.Response(self.answer, headers=headers)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        if path == f"/deploymentPipelines/{PIPELINE}/stages":
            answer = self.stage_answer_after
            if not self.posts or answer is None:
                return {"value": [dict(row) for row in self.stage_rows]}
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, list):
                return {"value": [dict(row) for row in answer]}
            return json.loads(json.dumps(answer))
        prefix = f"/deploymentPipelines/{PIPELINE}/stages/"
        if path.startswith(prefix) and path.endswith("/items"):
            stage_id = path.removeprefix(prefix).split("/")[0]
            return {"value": self.items.get(stage_id, dev_items())}
        if path == f"/operations/{OPERATION}":
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        raise AssertionError(f"an unplanned read: {path}")

    def http(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self.handle),
            base_url="https://tenant.invalid/v1",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )

    def open(self, profile: Profile) -> cli_gate.Session:
        return cli_gate.Session(http=self.http(), read=self.read)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakePipeline:
    tenant = FakePipeline()
    monkeypatch.setattr(cli_gate, "open_session", tenant.open)
    return tenant


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits of a verify, recorded: nothing sleeps."""
    seen: list[float] = []
    monkeypatch.setattr(writes, "real_sleep", seen.append)
    return seen


def deploy(
    to: str = TEST_STAGE, name: str = "Test", source: str = DEV_STAGE, **more: Any
):
    return stage_deploy.StageDeploy(
        pipeline_id=PIPELINE,
        pipeline="Release",
        source_stage_id=source,
        target_stage_id=to,
        target_stage=name,
        **more,
    )


def run(write: Any, workspace: str = "dev", **profile: Any) -> int:
    target = gate.Target(save(profile_of(**profile)), workspace)
    return cli_gate.run_write(write, target, json_mode=False, interactive=False)


def hashed(write: Any, workspace: str = "dev", **profile: Any) -> int:
    """Plan, take the hash it printed, run again with it."""
    target = gate.Target(save(profile_of(**profile)), workspace)
    connection = cli_gate.connect(target, pipeline=gate.pipeline_of(write))
    plan = gate.make_plan(write, target, connection.read)
    plan_hash = gate.issue_hash(plan)
    return cli_gate.run_write(write, target, json_mode=False, plan_hash=plan_hash)


# -- the gate change --------------------------------------------------------


def test_the_send_step_takes_one_pipeline_path_bound_to_pipeline_and_stage() -> None:
    """Exactly one extra shape: POST `/deploymentPipelines/<the bound id>/
    deploy`, whose body names the bound source and target stage. Every other
    pipeline path, pipeline, verb, body and an unbound send is refused before
    a send."""
    tenant = FakePipeline()
    path = f"/deploymentPipelines/{PIPELINE}/deploy"
    body = {"sourceStageId": DEV_STAGE, "targetStageId": TEST_STAGE}
    bound = gate.PipelineBinding(PIPELINE, DEV_STAGE, TEST_STAGE)
    refused = "only the deploy of the bound stage"
    rows = [
        # (method, path, body, binding, workspace id, the refusal or "")
        ("POST", path, body, bound, DEV_ID, ""),
        ("POST", path.replace("aaaaaaaa", "AAAAAAAA"), body, bound, DEV_ID, ""),
        ("POST", path, body, None, DEV_ID, refused),
        ("POST", path, body, bound, "", refused),
        ("POST", path.replace(PIPELINE, OTHER_PIPELINE), body, bound, DEV_ID, refused),
        ("POST", f"/deploymentPipelines/{PIPELINE}/stages", body, bound, DEV_ID,
         refused),
        ("POST", f"/deploymentPipelines/{PIPELINE}/unassignWorkspace", body, bound,
         DEV_ID, refused),
        ("POST", f"{path}/again", body, bound, DEV_ID, refused),
        ("POST", f"{path}?x=1", body, bound, DEV_ID, refused),
        ("POST", "/deploymentPipelines", body, bound, DEV_ID, "not inside"),
        ("POST", "/deploymentpipelines/" + path.split("/", 2)[2], body, bound, DEV_ID,
         "not inside"),
        ("DELETE", path, body, bound, DEV_ID, refused),
        ("POST", path, {**body, "targetStageId": PROD_STAGE}, bound, DEV_ID, refused),
        ("POST", path, {**body, "sourceStageId": TEST_STAGE}, bound, DEV_ID, refused),
        ("POST", path, {**body, "sourceStageId": PROD_STAGE}, bound, DEV_ID, refused),
        ("POST", path, body, gate.PipelineBinding(PIPELINE, PROD_STAGE, TEST_STAGE),
         DEV_ID, refused),
        ("POST", path, {"targetStageId": TEST_STAGE}, bound, DEV_ID, refused),
        ("POST", path, {**body, "createdWorkspaceDetails": {"name": "x"}}, bound,
         DEV_ID, refused),
        ("POST", path, {**body, "options": {"allowCrossRegionDeployment": True}},
         bound, DEV_ID, refused),
    ]  # fmt: skip
    for method, where, sent_body, binding, workspace, refusal in rows:
        request = gate.WriteRequest(method, where, sent_body)
        kwargs = {
            "workspace_id": workspace,
            "tenant_id": gate.PLACEHOLDER_TENANT,
            "pipeline": binding,
        }
        if refusal:
            with pytest.raises(ValueError, match=refusal):
                send_step.send_write(tenant.http(), request, **kwargs)
            continue
        assert send_step.send_write(tenant.http(), request, **kwargs).status == 202
    upper = path.replace("aaaaaaaa", "AAAAAAAA")
    assert tenant.posts == [f"POST /v1{path}", f"POST /v1{upper}"]


def test_the_read_fence_takes_the_bound_pipeline_paths_only() -> None:
    """GET the bound pipeline, its stage list and the items of one stage.
    No other pipeline, no list of every pipeline, nothing with no binding."""
    bound = gate.PipelineBinding(PIPELINE, DEV_STAGE, TEST_STAGE)
    base = f"/deploymentPipelines/{PIPELINE}"
    rows = [
        (base, bound, True),
        (f"{base}/stages", bound, True),
        (f"{base}/stages/{DEV_STAGE}/items", bound, True),
        (f"{base}/stages", None, False),
        (f"{base}/stages?continuationToken=a", bound, False),
        (f"{base}/stages/{DEV_STAGE}", bound, False),
        (f"{base}/stages/x/items", bound, False),
        (f"{base}/operations", bound, False),
        (f"{base}/deploy", bound, False),
        ("/deploymentPipelines", bound, False),
        (base.replace(PIPELINE, OTHER_PIPELINE) + "/stages", bound, False),
        (f"{base}/../{OTHER_PIPELINE}/stages", bound, False),
        (f"/workspaces/{DEV_ID}/items", bound, True),
    ]
    for path, binding, allowed in rows:
        assert cli_gate.read_is_bound(path, DEV_ID, set(), (), binding) is allowed, path


def test_a_target_stage_off_the_gate_refuses_before_any_send(
    fake: FakePipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    """The target stage's workspace must be the target, linked, writes on, of
    a client that allows writes. The source must be the stage just before it in
    this pipeline, on a workspace the client links. Each refusal sends
    nothing."""
    another = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000e9"  # a stage of no stage list
    rows = [
        # (write, target workspace, profile changes, the refusal)
        (deploy(), "prod", {}, "is not on acme/prod"),
        (deploy(PROD_STAGE, "Production"), "dev", {}, "is not on acme/dev"),
        (deploy(), "dev", {"writes": {"prod": PROD_ID}}, "writes are off"),
        (deploy(), "dev", {"tenant_id": "11111111-2222-3333-4444-555555555555"},
         "writes are not allowed for this client"),
        (deploy(), "dev", {"writes_allowed_tenant": ""},
         "writes are not allowed for this client"),
        (deploy(), "dev", {"read_only": True}, "read-only"),
        (deploy(OTHER_PIPELINE), "dev", {}, "has no stage"),
        (replace(deploy(), pipeline_id="not-a-uuid"), "dev", {}, "not a UUID"),
        # The source: from another pipeline, a later stage, the target itself.
        (deploy(source=another), "dev", {}, "not the stage just before"),
        (deploy(source=PROD_STAGE), "dev", {}, "not the stage just before"),
        (deploy(source=TEST_STAGE), "dev", {}, "not the stage just before"),
        (deploy(PROD_STAGE, "Production", source=DEV_STAGE), "prod", {},
         "not the stage just before"),
        # The source on a workspace the client does not link.
        (deploy(), "dev", {"workspace_map": {"dev": DEV_ID, "prod": PROD_ID}},
         "source stage is on a workspace acme does not link"),
    ]  # fmt: skip
    for write, workspace, changes, refusal in rows:
        assert run(write, workspace, **changes) == 2, refusal
        assert refusal in capsys.readouterr().err, refusal
    assert fake.posts == []
    assert journal() == []


@dataclass
class LookAlike(stage_deploy.StageDeploy):
    """A write type that plans the very same deploy POST, but is not the
    stage deploy class: it carries no pipeline authority."""


def test_only_the_stage_deploy_class_gets_the_pipeline_authority(
    fake: FakePipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    """`gate.pipeline_of` names the stage deploy class, not a shape. A look-
    alike gets no binding: the read fence refuses its pipeline reads, and the
    send step refuses its POST (the `None` binding row of the send test)."""
    look = LookAlike(
        pipeline_id=PIPELINE,
        pipeline="Release",
        source_stage_id=DEV_STAGE,
        target_stage_id=TEST_STAGE,
        target_stage="Test",
    )
    assert gate.pipeline_of(look) is None
    assert gate.pipeline_of(deploy()) == gate.PipelineBinding(
        PIPELINE, DEV_STAGE, TEST_STAGE
    )
    assert run(look) == 2
    assert cli_gate.READ_OUTSIDE in capsys.readouterr().err
    assert fake.posts == []


def test_a_stage_that_moved_between_plan_and_send_is_refused(
    fake: FakePipeline,
) -> None:
    """The second plan reads the stages again right before the send. A source
    stage swapped is no longer the stage before; a source on another linked
    workspace is drift (the digest binds its workspace); a target stage moved
    off the target workspace is refused. Nothing is sent."""
    another = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000e9"
    rows = [
        # (the change after the first plan, the refusal reason)
        (lambda t: t.stage_rows.__setitem__(
            0, stage(another, 0, "Development", SANDBOX_ID)), gate.REFUSED_STAGE),
        (lambda t: t.stage_rows.__setitem__(
            0, stage(DEV_STAGE, 0, "Development", PROD_ID)), gate.REFUSED_DRIFT),
        (lambda t: t.stage_rows.__setitem__(
            0, stage(DEV_STAGE, 0, "Development", OTHER_ID)), gate.REFUSED_WORKSPACE),
        (lambda t: t.stage_rows.__setitem__(1, stage(TEST_STAGE, 1, "Test", PROD_ID)),
         gate.REFUSED_WORKSPACE),
        (lambda t: t.items[TEST_STAGE].append(stage_item(14, "New", "Report")),
         gate.REFUSED_DRIFT),
    ]  # fmt: skip
    for change, reason in rows:
        tenant = FakePipeline()
        target = gate.Target(save(profile_of()), "dev")
        write = deploy()
        binding = gate.pipeline_of(write)
        plan = gate.make_plan(write, target, tenant.read)
        change(tenant)

        def connect(
            checked: gate.Target, tenant=tenant, binding=binding
        ) -> gate.Connection:
            return gate.Connection(
                read=tenant.read, transmit=bound_send(tenant, checked, binding)
            )

        with pytest.raises(gate.GateRefused) as refused:
            gate.execute(
                plan, gate.Confirmation(plan.digest), write=write, connect=connect
            )
        assert refused.value.reason == reason
        assert tenant.posts == []


def bound_send(
    tenant: FakePipeline, checked: gate.Target, binding: Any
) -> Any:
    """The send step of a fake connection: the gate's last checks
    (`ready`), as `cli/gate.py` runs them, then the real send step."""

    def send(request: gate.WriteRequest, ready: Any) -> gate.Sent:
        ready()
        return send_step.send_write(
            tenant.http(),
            request,
            workspace_id=checked.workspace_id,
            tenant_id=gate.PLACEHOLDER_TENANT,
            pipeline=binding,
        )

    return send


def test_a_stage_reassigned_after_the_second_plan_is_refused_before_the_post() -> (
    None
):
    """The v0.7 audit, F1 (a): the second plan read the stages, and then a
    stage is reassigned. The send step reads the stage list once more right
    before the POST: a target stage off the target, or a source stage on
    another workspace, sends nothing; the journal row ends `failed`. A
    revert of the read before the send sends the POST."""
    rows = [
        # (the stage list the read before the POST sees, the refusal reason)
        (stages(test=PROD_ID), gate.REFUSED_WORKSPACE),
        (stages(test=OTHER_ID), gate.REFUSED_WORKSPACE),
        (stages(dev=PROD_ID), gate.REFUSED_DRIFT),
        # The target stage listed twice, the conflicting row last or first,
        # and in another letter case: no row is the stage for sure.
        (stages() + [stage(TEST_STAGE, 1, "Test", PROD_ID)], gate.REFUSED_STAGE),
        ([stage(TEST_STAGE, 1, "Test", PROD_ID)] + stages(), gate.REFUSED_STAGE),
        (stages() + [stage(TEST_STAGE.upper(), 1, "Test", PROD_ID)],
         gate.REFUSED_STAGE),
    ]  # fmt: skip
    for moved, reason in rows:
        tenant = FakePipeline()
        target = gate.Target(save(profile_of()), "dev")
        write = deploy()
        binding = gate.pipeline_of(write)
        plan = gate.make_plan(write, target, tenant.read)
        stage_reads = [0]

        def read(path: str, tenant=tenant, moved=moved, seen=stage_reads) -> Any:
            # Execute reads the stage list twice in its second plan (the
            # gate's bind, then the write type's plan): the third read is
            # the one right before the POST.
            if path == gate.stages_path(PIPELINE):
                seen[0] += 1
                if seen[0] == 3:
                    tenant.stage_rows = moved
            return tenant.read(path)

        def connect(
            checked: gate.Target, tenant=tenant, binding=binding, read=read
        ) -> gate.Connection:
            return gate.Connection(
                read=read, transmit=bound_send(tenant, checked, binding)
            )

        with pytest.raises(gate.GateRefused) as refused:
            gate.execute(
                plan, gate.Confirmation(plan.digest), write=write, connect=connect
            )
        assert refused.value.reason == reason
        assert stage_reads == [3]
        assert tenant.posts == []
        assert journal()[-1]["status"] == gate.FAILED


@pytest.mark.parametrize("at", ["journal", "budget", "renew"])
def test_a_stage_moved_inside_the_send_step_sends_nothing(
    fake: FakePipeline, monkeypatch: pytest.MonkeyPatch, at: str,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """Codex round 1 on #249: the stages are read again after the journal
    row, the budget call and the token renewal, right before the POST. A
    target stage reassigned at any of them sends nothing (exit 2, the row
    `failed`). A read before those steps lets the POST out."""

    def move() -> None:
        fake.stage_rows = stages(test=PROD_ID)

    monkeypatch.setattr(
        cli_gate, "open_session", send_step_hooks(monkeypatch, fake.open, at, move)
    )
    assert hashed(deploy()) == 2
    assert "is not on acme/dev" in capsys.readouterr().err
    assert fake.posts == []
    assert journal()[-1]["status"] == gate.FAILED


#: The stage list after the deploy: (the answer, the line it gives).
LOUD = gate.STAGE_REASSIGNED.format(profile="acme", workspace="dev")
UNREAD = gate.STAGE_UNREAD.format(profile="acme", workspace="dev")
SPENT = gate.STAGE_BUDGET.format(profile="acme", workspace="dev")
STAGE_ANSWERS = [
    (stages(test=PROD_ID), LOUD),
    (stages(test=OTHER_ID), LOUD),
    ([row for row in stages() if row["id"] != TEST_STAGE], LOUD),  # deleted
    ({"value": 1}, UNREAD),
    ({"value": "stages"}, UNREAD),
    ({"value": [1, 2]}, UNREAD),
    ({"value": [{"order": 1, "workspaceId": DEV_ID}]}, UNREAD),  # no id
    ({"value": [{"id": 7, "workspaceId": DEV_ID}]}, UNREAD),  # not a text id
    ([], LOUD),
    ({"value": stages(), "continuationToken": "a"}, UNREAD),  # cut
    ({"value": [], "continuationUri": "/next"}, UNREAD),  # cut
    # The target stage listed twice, in both orders and in another case.
    (stages() + [stage(TEST_STAGE, 1, "Test", PROD_ID)], UNREAD),
    ([stage(TEST_STAGE, 1, "Test", PROD_ID)] + stages(), UNREAD),
    ([stage(TEST_STAGE.upper(), 1, "Test", PROD_ID)] + stages(), UNREAD),
    (gate.GateRefused(cli_gate.REFUSED_READ, "no"), UNREAD),
    (RuntimeError("the transport broke"), UNREAD),
    (TypeError("a bad body"), UNREAD),
    (gate.GateRefused(gate.REFUSED_BUDGET, "no"), SPENT),
]


def test_a_stage_reassigned_or_unread_after_the_deploy_exits_2_and_is_journalled(
    fake: FakePipeline, waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    """The v0.7 audit, F1 (b), and Codex round 1 on #249: the POST reached
    the tenant, then the stage list is read once more. A target stage on
    another workspace or deleted is the loud line. A read that fails, a cut
    list, or an answer of another shape is `could not be read back`; the
    reserve is `budget spent`. Each is exit 2 with the line in the journal
    row (`sent`), and no error leaves the gate. A revert of the read after
    the deploy ends in exit 0; a revert of the shape checks raises."""
    for answer, line in STAGE_ANSWERS:
        fresh = FakePipeline(stage_answer_after=answer)
        for name, value in vars(fresh).items():
            setattr(fake, name, value)
        assert hashed(deploy()) == 2, answer
        assert line in capsys.readouterr().err, answer
        assert fake.posts == [f"POST /v1/deploymentPipelines/{PIPELINE}/deploy"]
        row = journal()[-1]
        assert (row["status"], row["detail"]) == (gate.SENT, line), answer
    # A verify that failed too: both lines stay in the detail.
    fresh = FakePipeline(stage_answer_after=stages(test=PROD_ID), deaf=True)
    for name, value in vars(fresh).items():
        setattr(fake, name, value)
    assert hashed(deploy()) == 2
    detail = journal()[-1]["detail"]
    assert detail.startswith(f"{LOUD} · the verify did not see: ")
    assert "Sales Overview in Test (it is not there)" in detail
    # A 429 on the deploy POST is a failed step, never sent again: one
    # write attempt, the row `failed` with the tenant's answer.
    fresh = FakePipeline(answer=429)
    for name, value in vars(fresh).items():
        setattr(fake, name, value)
    assert hashed(deploy()) == 2
    assert fake.posts == [f"POST /v1/deploymentPipelines/{PIPELINE}/deploy"]
    row = journal()[-1]
    assert (row["status"], row["detail"]) == (
        gate.FAILED, gate.ANSWERED.format(status=429, step=1)
    )


def test_the_note_has_its_own_plan_row_cut_and_short(
    fake: FakePipeline, waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    """The v0.7 audit, F4: the body sends the note, so the plan shows it, in
    the print and in `--json`: one line, cut as tenant text is, at most
    `NOTE_SHOWN` characters. No note, no row."""
    target = gate.Target(save(profile_of()), "dev")
    long = "release 12 " + "x" * 200
    rows = [
        ("release 12", "release 12"),
        ("ping a@b.example\nnext line", "ping [email] next line"),
        (long, long[: stage_deploy.NOTE_SHOWN - 1] + "…"),
    ]
    for note, shown in rows:
        plan = gate.make_plan(deploy(note=note), target, fake.read)
        row = gate.Change(stage_deploy.WHAT_NOTE, stage_deploy.NO_NOTE, shown)
        assert plan.changes[-1] == row, note
        assert len(shown) <= stage_deploy.NOTE_SHOWN
    plan = gate.make_plan(deploy(), target, fake.read)
    assert all(c.what != stage_deploy.WHAT_NOTE for c in plan.changes)
    # The digest binds the note: another note is another plan.
    digests = {
        gate.make_plan(deploy(note=note), target, fake.read).digest
        for note in ("release 12", "release 13", "")
    }
    assert len(digests) == 3
    assert run(deploy(note="release 12")) == 2
    assert "  note: none → release 12" in capsys.readouterr().out
    # `--json`: the plan object holds the row, cut.
    note = "ping a@b.example"
    planned = cli_gate.run_write(
        deploy(note=note), target, json_mode=True, interactive=False
    )
    assert planned == 2
    body = json.loads(capsys.readouterr().out)
    row = {"what": "note", "before": "none", "after": "ping [email]"}
    assert body["changes"][-1] == row
    # The journal row keeps the cut note as the new value, never the email.
    assert hashed(deploy(note=note)) == 0
    new_value = json.loads(journal()[-1]["new_value"])
    assert new_value["note"] == "ping [email]"
    assert "a@b.example" not in json.dumps(journal()[-1])


def test_the_prod_word_is_the_workspace_mark_never_the_stage_name() -> None:
    """A stage named Production on a workspace marked dev asks no `prod`; a
    stage named Test on an unmarked workspace asks for `prod`."""
    rows = [
        ({"stage": {PROD_ID: "dev"}}, ("prod",)),
        ({"stage": {}}, ("prod", "prod")),
    ]
    for changes, words in rows:
        tenant = FakePipeline()
        target = gate.Target(profile_of(**changes), "prod")
        write = deploy(PROD_STAGE, "Production", source=TEST_STAGE)
        plan = gate.make_plan(write, target, tenant.read)
        assert gate.confirm_words(plan) == words
    tenant = FakePipeline(stage_rows=stages(test=PROD_ID, prod=DEV_ID))
    plan = gate.make_plan(
        deploy(), gate.Target(profile_of(stage={}), "prod"), tenant.read
    )
    assert plan.draft.does.endswith("from Development to Test")
    assert gate.confirm_words(plan) == ("prod", "prod")


# -- the write ---------------------------------------------------------------


def test_a_deploy_plans_the_items_sends_once_and_reads_the_target_back(
    fake: FakePipeline, waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    """The plan: the `does` line, one row per item that moves, the items only
    in the target as a `⚠` row. One POST with the source and the target
    stage, then a wait on the operation, then the target stage read back."""
    fake.states = [op_state("Running"), op_state("Succeeded")]
    assert hashed(deploy(note="release 12")) == 0
    out = capsys.readouterr().out
    for line in (
        "plan · pipeline.deploy · acme/dev · stage dev",
        "  deploy 2 item(s) of pipeline Release from Development to Test",
        "  ⚠ 1 item(s) only in Test are left as they are: Old Report",
        f"  Sales (SemanticModel): in Test, last deploy {BEFORE} → from Development"
        " (acme/sandbox, read)",
        "  Sales Overview (Report): not in Test → from Development (acme/sandbox,"
        " read)",
        "✓ done and verified",
    ):
        assert line in out, line
    assert fake.posts == [f"POST /v1/deploymentPipelines/{PIPELINE}/deploy"]
    # A whole stage sends the ids the plan showed: nothing added later rides.
    assert fake.bodies == [
        {
            "sourceStageId": DEV_STAGE,
            "targetStageId": TEST_STAGE,
            "items": [
                {"sourceItemId": item_id(1), "itemType": "SemanticModel"},
                {"sourceItemId": item_id(2), "itemType": "Report"},
            ],
            "note": "release 12",
        }
    ]
    assert waits == [stage_deploy.POLL_INTERVAL]
    # The target stage read back, then the stage list once more after the
    # deploy (the v0.7 audit, F1).
    assert fake.reads[-2:] == [
        stage_deploy.items_path(PIPELINE, TEST_STAGE),
        gate.stages_path(PIPELINE),
    ]
    assert [row["status"] for row in journal()] == [gate.DONE]


def test_the_verify_names_each_postcondition_it_did_not_see(
    fake: FakePipeline, waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        # (fake changes, the unmet line)
        ({"states": [op_state("Failed", "DeploymentFailed")]},
         "operation Succeeded (it ended Failed, DeploymentFailed)"),
        ({"deaf": True}, "Sales Overview in Test (it is not there)"),
        ({"answer": 200}, "operation Succeeded (it ended no state)"),
        ({"answer": 201}, "an answer of 200 or 202 (it was 201)"),
    ]  # fmt: skip
    for changes, unmet in rows:
        fresh = FakePipeline(**changes)
        for name, value in vars(fresh).items():
            setattr(fake, name, value)
        assert hashed(deploy()) == 2, unmet
        assert unmet in capsys.readouterr().err, unmet
    fresh = FakePipeline(deaf=True)
    fresh.items[DEV_STAGE] = dev_items()[:1]
    for name, value in vars(fresh).items():
        setattr(fake, name, value)
    assert hashed(deploy()) == 2
    assert "a new deploy of Sales in Test (its deploy time did not change)" in (
        capsys.readouterr().err
    )


def test_named_items_are_bound_in_the_body_and_an_unknown_name_is_refused(
    fake: FakePipeline,
) -> None:
    """`--item` deploys the named items only: the body names each one, so the
    digest binds them. A name the source stage does not hold sends nothing."""
    target = gate.Target(save(profile_of()), "dev")
    every = gate.make_plan(deploy(), target, fake.read)
    one = gate.make_plan(deploy(items=("sales overview",)), target, fake.read)
    assert one.digest != every.digest
    (request,) = one.draft.requests
    assert json.loads(request.body)["items"] == [
        {"sourceItemId": item_id(2), "itemType": "Report"}
    ]
    assert "1 other item(s) of Development do not move" in one.draft.warnings
    with pytest.raises(gate.GateRefused, match="has no item named 'Nope'") as refused:
        gate.make_plan(deploy(items=("Nope",)), target, fake.read)
    assert refused.value.reason == stage_deploy.REFUSED_ITEM
    with pytest.raises(gate.GateRefused, match="just before") as refused:
        gate.make_plan(deploy(DEV_STAGE, "Development"), target, FakePipeline(
            stage_rows=stages(dev=DEV_ID, test=OTHER_ID)).read)  # fmt: skip
    assert refused.value.reason == gate.REFUSED_STAGE
    assert fake.posts == []


# -- the command -------------------------------------------------------------


def listing(*pipelines: tuple[str, str]) -> dict:
    return {"value": [{"id": i, "displayName": n} for i, n in pipelines]}


def cli(*args: str):
    return runner.invoke(app, ["--json", *args], env={"COLUMNS": "200"})


def test_the_list_shows_pipelines_with_a_stage_on_a_linked_workspace(
    estate_client: Any,
) -> None:
    """One read for the list, one for each pipeline's stages. A pipeline with
    no stage on a linked workspace of the client is not shown."""
    save(profile_of())
    estate_client.queue(200, body=listing((PIPELINE, "Release"),
                                          (OTHER_PIPELINE, "Elsewhere")))
    estate_client.queue(200, body={"value": stages()})
    estate_client.queue(200, body={"value": stages(OTHER_ID, OTHER_ID, None)})
    result = cli("pipeline", "acme")
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert (body["profile"], body["count"]) == ("acme", 1)
    (shown,) = body["pipelines"]
    assert (shown["id"], shown["name"]) == (PIPELINE, "Release")
    assert [
        (s["order"], s["name"], s["workspace"], s["linked"], s["mark"], s["writes"])
        for s in shown["stages"]
    ] == [
        (0, "Development", "sandbox", True, "prod", False),
        (1, "Test", "dev", True, "dev", True),
        (2, "Production", "prod", True, "prod", True),
    ]


def test_the_command_stops_before_the_gate_with_one_reason(
    estate_client: Any, fake: FakePipeline
) -> None:
    target_off = stages(test=OTHER_ID)
    source_off = stages(dev=OTHER_ID)
    rows = [
        # (args, queued reads: 0, 1 or the stage rows, unanswered)
        (["pipeline", "acme", "--to", "Test"], 0, "scope"),
        (["pipeline", "acme", "--note", "x"], 0, "scope"),
        (["pipeline", "acme/Release", "--plan"], 0, "scope"),
        (["pipeline", "acme/Release", "--to", "Test", "--note", "x" * 1025], 0,
         "scope"),
        (["pipeline", "nobody/Release"], 0, "profile"),
        (["pipeline", "acme/Nope", "--to", "Test"], 1, "pipeline"),
        (["pipeline", "acme/Release", "--to", "Staging"], stages(), "stage"),
        (["pipeline", "acme/Release", "--to", "0"], stages(), "stage"),
        (["pipeline", "acme/Release", "--to", "Test"], target_off, "workspace"),
        (["pipeline", "acme/Release", "--to", "Test"], source_off, "workspace"),
        (["pipeline", "acme/Release", "--to", "1"], stages(), "confirm"),
    ]  # fmt: skip
    for args, reads, reason in rows:
        save(profile_of())
        if reads:
            estate_client.queue(200, body=listing((PIPELINE, "Release")))
        if isinstance(reads, list):
            estate_client.queue(200, body={"value": reads})
            fake.stage_rows = reads
        result = cli(*args)
        assert result.exit_code == 2, args
        assert json.loads(result.stdout)["unanswered"] == [reason], args
    assert fake.posts == []
    # `--plan` (#87): the plan of the last row, exit 0, and nothing sent.
    estate_client.queue(200, body=listing((PIPELINE, "Release")))
    estate_client.queue(200, body={"value": stages()})
    fake.stage_rows = stages()
    result = cli("pipeline", "acme/Release", "--to", "1", "--plan")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "planned"
    assert fake.posts == []


def test_a_stage_is_named_by_its_exact_name_first_then_without_case_or_order() -> None:
    """A stage whose name is exactly `--to` wins, digits included. Else a name
    without case and an order number must name one stage, or it is
    ambiguous."""
    from fabricsensei.cli import pipeline as pipeline_cmd

    def of(*names: str) -> pipeline_cmd.Pipeline:
        return pipeline_cmd.Pipeline(PIPELINE, "Release", tuple(
            pipeline_cmd.Stage(f"s{n}", n, name, "", "", "")
            for n, name in enumerate(names)
        ))  # fmt: skip

    rows = [
        # (stage names in order, --to, the stage order picked or the reason)
        (("Development", "Test", "Production"), "Test", 1),
        (("Development", "Test", "Production"), "test", 1),
        (("Development", "Test", "Production"), "2", 2),
        (("2", "Test", "Production"), "2", 0),
        (("Development", "Test", "1"), "1", 2),
        (("Development", "1", "1"), "1", "ambiguous"),
        (("Development", "Test", "TEST"), "test", "ambiguous"),
        (("Development", "2", "Production"), "02", "ambiguous"),
        (("Development", "Test", "Production"), "Staging", "stage"),
    ]  # fmt: skip
    for names, to, want in rows:
        if isinstance(want, int):
            assert pipeline_cmd.pick_stage(of(*names), to).order == want, (names, to)
            continue
        with pytest.raises(pipeline_cmd.Stop) as stop:
            pipeline_cmd.pick_stage(of(*names), to)
        assert stop.value.reason == want, (names, to)
