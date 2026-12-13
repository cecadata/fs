"""`fs deploy --plan` (#79): the preflight and the item plan.

The repo is `tests/fixtures/deploy_sample/` (a fictional PBIP model and
report, a notebook, a pipeline), materialized per test. The workspace is
`tests/fixtures/rest_recorded/items_deploy.json`, in the documented shape of
"Items - List Items". The tenant is a fake behind the session factory of
`cli/gate.py`: nothing sends a request, and the plan sends nothing at all.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate, state
from fabricsensei.core.deploy import local
from fabricsensei.core.deploy import stage as stage_seam
from fabricsensei.core.deploy.git import (
    SAFE_ENV,
    SAFE_OPTIONS,
    STATUS,
    GitState,
    read_git_state,
)
from fabricsensei.core.deploy.plan import (
    LOGICAL_SWAP,
    NO_HEAD,
    NO_REPO,
    NO_UPSTREAM,
    NOT_PUSHED,
    STATE_UNKNOWN,
    TAKEN_OVER,
    WAITS,
    Deployed,
    build,
    last_deploys,
    parse_cloud,
)
from fabricsensei.core.profiles import Profile
from fabricsensei.core.writes import deploy as deploy_write
from fabricsensei.fabric import send as send_step
from test_gate import DEV_ID, make_profile, save, token_for

runner = CliRunner()

MANIFEST = Path(__file__).parent / "fixtures" / "deploy_sample" / "manifest.json"
MODEL_ID = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000b1"
NOTEBOOK_ID = "aaaaaaaa-aaaa-aaaa-aaaa-0000000000b3"
HEAD = "a" * 40
SCOPE = "acme/dev"
#: A change time before the journal rows of these tests.
EARLY = "2026-10-14T09:00:00Z"
DEPLOYED_AT = "2026-10-14T10:00:00+00:00"


def materialize(root: Path, case: str = "") -> Path:
    """The fixture repo, with the files of one variant, or its links."""
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    files = {**manifest["files"], **manifest["variants"].get(case, {})}
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = body if isinstance(body, str) else json.dumps(body, indent=2)
        path.write_text(text, encoding="utf-8")
    for name, target in manifest["links"].get(case, {}).items():
        outside = (root / name).parent / target
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("table Shared\n", encoding="utf-8")
        (root / name).symlink_to(target)
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return materialize(tmp_path / "repo")


def cloud_rows() -> list[dict[str, Any]]:
    return copy.deepcopy(load_rest_fixture("items_deploy")["value"])


def known_rows() -> list[dict[str, Any]]:
    """Every item of the repo in the workspace, each with a change time."""
    rows = cloud_rows()
    rows += [
        {"id": "aaaaaaaa-aaaa-aaaa-aaaa-0000000000b2", "displayName": "Sales Overview",
         "type": "Report"},
        {"id": "aaaaaaaa-aaaa-aaaa-aaaa-0000000000b4", "displayName": "Nightly",
         "type": "DataPipeline"},
    ]  # fmt: skip
    for row in rows:
        row["lastUpdatedDate"] = EARLY
    return rows


def clean(root: Path) -> GitState:
    return GitState(
        repo=True, toplevel=root, head=HEAD, upstream="origin/main", pushed=True
    )


def plan_of(
    root: Path,
    rows: list[dict[str, Any]] | None = None,
    *,
    deployed: dict[str, Deployed] | None = None,
    git: GitState | None = None,
    take_over: bool = False,
    staged: Path | None = None,
):
    return build(
        root=root,
        staged=staged or root,
        items=local.enumerate_items(root),
        cloud=parse_cloud(cloud_rows() if rows is None else rows),
        deployed=deployed or {},
        git=git or clean(root),
        take_over=take_over,
        scope=SCOPE,
    )


def part(row: Any, path: str) -> bytes:
    (found,) = [p.payload for p in row.parts if p.path == path]
    return found


def journal_row(values: dict[str, str], *, status: str = "done") -> dict[str, Any]:
    return {
        "status": status,
        "old_value": json.dumps({label: "absent" for label in values}),
        "new_value": json.dumps(values),
        "finished_utc": DEPLOYED_AT,
    }


# -- the local items ---------------------------------------------------------


def test_each_item_folder_is_one_item_with_its_parts(repo: Path) -> None:
    """`.platform` names the item. Every file is a part, by its path in the
    folder, except `.pbi/` and the other dot files; `.platform` is one. The
    format follows the parts. A part goes out base64."""
    items = {item.label: item for item in local.enumerate_items(repo)}
    rows = [
        # (label, type, logical id, parts)
        ("model Sales", "SemanticModel", "aaaaaaaa-aaaa-aaaa-aaaa-0000000000c1",
         [".platform", "definition.pbism", "definition/database.tmdl",
          "definition/model.tmdl", "definition/tables/Orders.tmdl"]),
        ("report Sales Overview", "Report", "aaaaaaaa-aaaa-aaaa-aaaa-0000000000c2",
         [".platform", "definition.pbir", "definition/report.json",
          "definition/version.json"]),
        ("notebook Load Orders", "Notebook", "aaaaaaaa-aaaa-aaaa-aaaa-0000000000c3",
         [".platform", "notebook-content.py"]),
        ("pipeline Nightly", "DataPipeline", "aaaaaaaa-aaaa-aaaa-aaaa-0000000000c4",
         [".platform", "pipeline-content.json"]),
    ]  # fmt: skip
    assert sorted(items) == sorted(row[0] for row in rows)
    for label, item_type, logical, paths in rows:
        item = items[label]
        read = local.read_parts(local.scan(item.folder, repo))
        got = (item.type, item.logical_id, [p.path for p in read.parts])
        assert got == (item_type, logical, paths), label
        assert read.failures == [], label
    body = local.Part("a.txt", b"\x00bytes").body()
    assert body["payloadType"] == "InlineBase64"
    assert base64.b64decode(body["payload"]) == b"\x00bytes"


def test_the_format_follows_the_parts() -> None:
    """TMDL or TMSL, PBIR or PBIR-Legacy, ipynb or the API's default."""
    rows = [
        ("SemanticModel", ["definition/model.tmdl"], "TMDL"),
        ("SemanticModel", ["model.bim"], "TMSL"),
        ("SemanticModel", ["definition.pbism"], None),
        ("Report", ["definition/report.json"], "PBIR"),
        ("Report", ["report.json"], "PBIR-Legacy"),
        ("Notebook", ["notebook-content.ipynb"], "ipynb"),
        ("Notebook", ["notebook-content.py"], None),
        ("DataPipeline", ["pipeline-content.json"], None),
    ]
    for item_type, paths, want in rows:
        parts = tuple(local.Part(path, b"{}") for path in paths)
        assert local.definition_format(item_type, parts) == want, (item_type, paths)


@pytest.mark.skipif(
    sys.platform == "win32", reason="os.mkfifo and POSIX link and mode rules"
)
def test_each_file_is_read_safely_or_refused(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link inside the repo is read through. A link that leaves the repo
    or points nowhere, a hard link, a pipe, a file over the cap, a folder
    that cannot be listed: each refuses, by rule, and nothing is left out in
    silence."""
    folder = repo / "Load Orders.Notebook"
    content = folder / "notebook-content.py"

    def read() -> local.Read:
        return local.read_parts(local.scan(folder, repo))

    (folder / "inside.py").symlink_to("notebook-content.py")
    got = {p.path: p.payload for p in read().parts}
    assert got["inside.py"] == content.read_bytes()
    (folder / "inside.py").unlink()
    (folder / "gone.py").symlink_to("nowhere.py")
    assert local.scan(folder, repo).escapes == ["gone.py"]
    (folder / "gone.py").unlink()
    os.link(content, tmp_path / "twin.py")
    assert read().failures == [("file", "notebook-content.py has 2 hard links — "
                                "another path can change it")]  # fmt: skip
    (tmp_path / "twin.py").unlink()
    os.mkfifo(folder / "pipe.py")
    assert read().failures == [("file", "pipe.py is not a regular file")]
    (folder / "pipe.py").unlink()
    monkeypatch.setattr(local, "MAX_FILE_BYTES", 8)
    assert [rule for rule, _ in read().failures] == ["size", "size"]
    monkeypatch.setattr(local, "MAX_FILE_BYTES", 2**20)
    monkeypatch.setattr(local, "MAX_ITEM_BYTES", 8)
    assert read().failures == [("size", "the definition is over 0 MB")]
    monkeypatch.setattr(local, "MAX_ITEM_BYTES", 2**20)
    locked = folder / "locked"
    locked.mkdir()
    (locked / "a.py").write_text("x")
    locked.chmod(0)
    try:
        failures = read().failures
    finally:
        locked.chmod(0o755)
    assert failures == [("read", "the folder locked could not be listed")]


# -- the plan -----------------------------------------------------------------


def test_items_match_by_type_and_name_in_deploy_order(repo: Path) -> None:
    """Held: the model and the notebook (update, id held). New: the report
    and the pipeline (create). Notebooks, pipelines, models, then reports.
    The report bound by path to a held model is bound to its id. A report
    whose model this deploy creates leaves the plan, with a `⚠` row."""
    result = plan_of(repo)
    assert result.failures == ()
    got = [(r.label, r.action, r.item_id) for r in result.items]
    assert got == [
        ("notebook Load Orders", "update", NOTEBOOK_ID),
        ("pipeline Nightly", "create", ""),
        ("model Sales", "update", MODEL_ID),
        ("report Sales Overview", "create", ""),
    ]
    report = result.items[-1]
    assert report.binding is not None
    assert (report.binding.model, report.binding.model_id) == ("Sales", MODEL_ID)
    pbir = json.loads(part(report, "definition.pbir"))
    assert pbir["datasetReference"] == {
        "byConnection": {"connectionString": f"semanticmodelid={MODEL_ID}"}
    }
    assert pbir["version"] == "4.0"
    on_disk = (repo / "Sales Overview.Report" / "definition.pbir").read_text()
    assert "byPath" in on_disk
    # The pipeline names the notebook by its logicalId: it is sent with the
    # notebook's id in the workspace (#80). The swap is tested in
    # `test_deploy_confirm.py`.
    assert LOGICAL_SWAP.format(
        label="pipeline Nightly", other="notebook Load Orders", item_id=NOTEBOOK_ID
    ) in result.warnings
    rows = [row for row in cloud_rows() if row["type"] != "SemanticModel"]
    waiting = plan_of(repo, rows)
    assert "report Sales Overview" not in [r.label for r in waiting.items]
    assert WAITS.format(name="Sales Overview", model="Sales") in waiting.warnings


def test_a_skip_needs_the_hash_the_id_and_a_known_state(repo: Path) -> None:
    """The tenant's definition is not read (it is a POST). A held item is a
    skip only when its last `fs` deploy sent this hash to this item id, and
    the tenant gives a change time that is not after it. No change time is
    an update with a `⚠` row. Only a `done` row that changed it counts."""
    rows = known_rows()
    model_hash = {r.label: r for r in plan_of(repo, rows).items}[
        "model Sales"
    ].definition_hash
    held = f"{model_hash}@{MODEL_ID}"

    def model(journal: list[dict[str, Any]], cloud: list[dict[str, Any]]):
        result = plan_of(repo, cloud, deployed=last_deploys(journal))
        return {r.label: r for r in result.items}["model Sales"], result.warnings

    no_time = cloud_rows()
    cases = [
        # (journal rows, cloud rows, action of the model, before)
        ([], rows, "update", "unknown"),
        ([journal_row({"model Sales": held})], rows, "skip", held),
        # A create row has no id: the next plan updates.
        ([journal_row({"model Sales": model_hash})], rows, "update", model_hash),
        # A recreated item has another id.
        ([journal_row({"model Sales": f"{model_hash}@other"})], rows, "update",
         f"{model_hash}@other"),
        ([journal_row({"model Sales": f"sha256:x@{MODEL_ID}"})], rows, "update",
         f"sha256:x@{MODEL_ID}"),
        ([journal_row({"model Sales": held}, status="sent")], rows, "update",
         "unknown"),
        # No change time from the tenant: never a skip.
        ([journal_row({"model Sales": held})], no_time, "update", held),
    ]  # fmt: skip
    for journal, cloud, action, before in cases:
        row, _ = model(journal, cloud)
        assert (row.action, row.before) == (action, before), (journal, action)
    _, warnings = model([journal_row({"model Sales": held})], no_time)
    assert STATE_UNKNOWN.format(label="model Sales") in warnings
    # A run where the model was a skip leaves the older row in charge.
    older = journal_row({"model Sales": f"sha256:x@{MODEL_ID}"})
    kept = {**journal_row({"model Sales": held}),
            "old_value": json.dumps({"model Sales": held})}  # fmt: skip
    assert last_deploys([older, kept])["model Sales"].definition_hash == "sha256:x"


def variant(tmp_path: Path, case: str) -> Path:
    return materialize(tmp_path / case / "repo", case)


def test_each_preflight_rule_refuses_with_a_fix_line(tmp_path: Path) -> None:
    """Each rule, on its fixture case: the rule, the item, the words, and a
    fix line. A failure makes no item row."""
    base = materialize(tmp_path / "base")
    when = datetime(2026, 10, 14, 10, 0, tzinfo=UTC)
    deployed_model = {"model Sales": Deployed("sha256:x", when, MODEL_ID)}

    def renamed(name: str, *, keep: bool = False) -> list[dict[str, Any]]:
        rows = cloud_rows()
        twin = {**rows[0], "displayName": name, "logicalId": None,
                "id": "aaaaaaaa-aaaa-aaaa-aaaa-0000000000fe"}  # fmt: skip
        return [*rows, twin] if keep else [twin, *rows[1:]]

    def twins() -> list[dict[str, Any]]:
        rows = cloud_rows()
        return [*rows, {**rows[0], "id": "aaaaaaaa-aaaa-aaaa-aaaa-0000000000ff"}]

    def changed_by_someone() -> list[dict[str, Any]]:
        rows = cloud_rows()
        rows[0].update(
            lastUpdatedDate="2026-10-14T12:00:00Z", modifiedBy="A Person"
        )
        return rows

    def without_platform() -> Path:
        root = materialize(tmp_path / "noplatform")
        (root / "Load Orders.Notebook" / ".platform").unlink()
        return root

    def local_twin() -> Path:
        root = materialize(tmp_path / "twin")
        shutil.copytree(
            root / "Load Orders.Notebook", root / "Load Orders 2.Notebook"
        )
        return root

    def bound_to(path: str, name: str) -> Path:
        root = materialize(tmp_path / name)
        pbir = root / "Sales Overview.Report" / "definition.pbir"
        pbir.write_text(json.dumps({"datasetReference": {"byPath": {"path": path}}}))
        return root

    def empty() -> Path:
        root = tmp_path / "empty"
        root.mkdir()
        return root

    dirty = replace(clean(base), changed=("Load Orders.Notebook/notebook-content.py",))
    unread = GitState(repo=True, toplevel=base, head=HEAD, problem="x")
    cases = [
        # (repo, cloud rows, git, journal, rule, item, words, fix words)
        (empty(), None, None, None, "items", "", "no item folder", "--path"),
        (without_platform(), None, None, None, "platform",
         "notebook Load Orders.Notebook", ".platform is missing", "displayName"),
        (local_twin(), None, None, None, "name", "notebook Load Orders",
         "2 folders deploy under this name", "own displayName"),
        (variant(tmp_path, "name_mismatch"), None, None, None, "name",
         "model Sales Model", "with its logicalId is named 'Sales'",
         "set displayName in Sales.SemanticModel/.platform to 'Sales'"),
        (base, renamed("sales"), None, None, "name", "model Sales",
         "model 'sales', the same name in another case", "rename the workspace"),
        # A folded twin is refused next to an exact match too, and a format
        # character (zero width) does not hide one.
        (base, renamed("SALES", keep=True), None, None, "name", "model Sales",
         "model 'SALES', the same name", "rename the workspace"),
        (base, renamed("Sa​les", keep=True), None, None, "name",
         "model Sales", "the same name in another case", "rename"),
        (base, twins(), None, None, "name", "model Sales",
         "holds 2 items with this name", "remove the extra"),
        (variant(tmp_path, "symlink"), None, None, None, "symlink", "model Sales",
         "definition/tables/Shared.tmdl is a symlink that leaves the repo",
         "inside the repo"),
        (variant(tmp_path, "dynamic_datasource"), None, None, None, "datasource",
         "model Sales", "definition/tables/Orders.tmdl: partition Orders/Orders "
         "calls Sql.Database with a dynamic server", "dev server and database as text"),
        (variant(tmp_path, "unbound_report"), None, None, None, "binding",
         "report Sales Overview", "by path to ../Gone.SemanticModel",
         "deploy the model first"),
        (bound_to("../../outside.SemanticModel", "up"), None, None, None,
         "binding", "report Sales Overview", "outside the deploy folder",
         "inside the repo"),
        (bound_to("/abs/Sales.SemanticModel", "abs"), None, None, None,
         "binding", "report Sales Overview", "outside the deploy folder",
         "inside the repo"),
        (base, None, dirty, None, "local-changes", "notebook Load Orders",
         "1 file(s) changed and not committed", "commit the changes"),
        (base, None, unread, None, "local-changes", "",
         "git status could not be read", "run git status"),
        (base, changed_by_someone(), None, deployed_model, "portal-changes",
         "model Sales", "changed in the workspace 2026-10-14 12:00 UTC by A Person",
         f"run fs deploy --plan {SCOPE} --take-over-portal-changes"),
    ]  # fmt: skip
    for root, rows, git, journal, rule, item, words, fix in cases:
        result = plan_of(root, rows, git=git, deployed=journal)
        assert result.items == (), (rule, words)
        failure = next(f for f in result.failures if f.rule == rule)
        assert failure.item == item, (rule, failure)
        assert words in failure.message, (rule, failure.message)
        assert fix in failure.fix, (rule, failure.fix)
    # The clean repo passes every rule, and a change that is not sent (the
    # local settings in `.pbi/`) refuses nothing.
    assert plan_of(base).failures == ()
    local_only = replace(clean(base), changed=("Sales.SemanticModel/.pbi/x.json",))
    assert plan_of(base, git=local_only).failures == ()


def test_a_portal_change_taken_over_is_a_warn_row_bound_in_the_digest(
    repo: Path,
) -> None:
    """`--take-over-portal-changes`: the change is a `⚠` row, not a failure.
    The row is in the plan digest: another author is another plan."""
    rows = cloud_rows()
    rows[0].update(lastUpdatedDate="2026-10-14T12:00:00Z", modifiedBy="A Person")
    journal = [journal_row({"model Sales": f"sha256:x@{MODEL_ID}"})]

    def digest(author: str, take_over: bool) -> tuple[str, tuple[str, ...]]:
        changed = copy.deepcopy(rows)
        changed[0]["modifiedBy"] = author
        write = deploy_write.Deploy(
            repo,
            SCOPE,
            take_over=take_over,
            git=clean,
            journal=lambda *_: journal,
        )
        plan = gate.make_plan(
            write, gate.Target(make_profile(), "dev"), lambda _: {"value": changed}
        )
        return plan.digest, plan.draft.warnings

    one, warnings = digest("A Person", True)
    assert TAKEN_OVER.format(
        label="model Sales", when="2026-10-14 12:00 UTC", who="A Person"
    ) in warnings
    assert STATE_UNKNOWN.format(label="notebook Load Orders") in warnings
    assert digest("Another Person", True)[0] != one
    with pytest.raises(deploy_write.PreflightFailed) as refused:
        digest("A Person", False)
    assert refused.value.reason == "preflight"
    assert "--take-over-portal-changes" in refused.value.message


def test_git_state_makes_the_warn_rows(repo: Path) -> None:
    """HEAD not pushed, no upstream, no commit, no repo: a `⚠` row each, and
    no refusal."""
    head = HEAD[:7]
    rows = [
        (clean(repo), []),
        (replace(clean(repo), pushed=False), [NOT_PUSHED.format(head=head)]),
        (replace(clean(repo), upstream="", pushed=False),
         [NO_UPSTREAM.format(head=head)]),
        (replace(clean(repo), head=""), [NO_HEAD]),
        (GitState(repo=False, problem="not in a git repo"),
         [NO_REPO.format(problem="not in a git repo")]),
    ]  # fmt: skip
    for git, want in rows:
        result = plan_of(repo, git=git)
        assert result.failures == (), git
        git_rows = [w for w in result.warnings if w.startswith(("HEAD", "the "))]
        assert git_rows == want, git


def test_git_is_read_with_plain_read_only_calls(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An argument list, no shell, the options that turn off a configured
    program, `-C <folder>`, the safe env, and only `rev-parse`, `status` and
    `rev-list`. On a real repo: the changed files by their path from the top
    of the repo, and no HEAD before the first commit."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    answers = {
        "--show-toplevel": f"{repo}\n",
        "HEAD": f"{HEAD}\n",
        "--porcelain=v1": " M Sales.SemanticModel/x.tmdl\0?? new.txt\0",
        "@{u}": "origin/main\n",
        "--count": "2\n",
    }

    def run(argv: list[str], **options: Any) -> Any:
        calls.append((argv, options))
        out = next((v for k, v in answers.items() if k in argv), "")
        return subprocess.CompletedProcess(argv, 0, out, "")

    got = read_git_state(repo, run)
    assert got.changed == ("Sales.SemanticModel/x.tmdl", "new.txt")
    assert (got.head, got.upstream, got.pushed) == (HEAD, "origin/main", False)
    assert SAFE_OPTIONS == (
        "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
        "-c", "core.hooksPath=/dev/null",
    )  # fmt: skip
    assert "--ignore-submodules=all" in STATUS and "--no-renames" in STATUS
    for argv, options in calls:
        assert argv[: 3 + len(SAFE_OPTIONS)] == [
            "git", *SAFE_OPTIONS, "-C", str(repo)
        ], argv
        verb = argv[3 + len(SAFE_OPTIONS)]
        assert verb in {"rev-parse", "status", "rev-list"}, argv
        if verb == "status":
            assert tuple(argv[3 + len(SAFE_OPTIONS):]) == STATUS
        assert "shell" not in options and options["stdin"] == subprocess.DEVNULL
        assert options["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
        assert options["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert SAFE_ENV == {"GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

    def missing(argv: list[str], **_: Any) -> Any:
        raise FileNotFoundError("git")

    assert read_git_state(repo, missing).problem == "git could not be run"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    assert read_git_state(repo).repo is False
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    real = read_git_state(repo)
    assert real.repo and real.head == "" and real.problem == ""
    assert "Sales.SemanticModel/definition/model.tmdl" in real.changed
    refused = plan_of(repo, git=real)
    assert {f.rule for f in refused.failures} == {"local-changes"}


def test_the_preflight_datasource_rule_is_the_check_of_81(tmp_path: Path) -> None:
    """The plan's `datasource` failures are `check_datasource_static`'s
    findings, one each, on the staged parts. The rule's own table is in
    `tests/test_deploy_params.py`."""
    from fabricsensei.core.deploy.datasource import (
        check_datasource_static,
        parts_from_folder,
    )

    root = variant(tmp_path, "dynamic_datasource")
    found = check_datasource_static(parts_from_folder(root / "Sales.SemanticModel"))
    failures = [f for f in plan_of(root).failures if f.rule == "datasource"]
    assert [f.message for f in failures] == [f.text for f in found]
    # Server is a parameter built from another one; Database is a literal
    # parameter, which is static (#81).
    assert [(f.argument, f.reason) for f in found] == [
        (1, "a parameter with a computed value")
    ]


def test_tenant_names_are_redacted_where_they_are_printed(tmp_path: Path) -> None:
    """A workspace name that holds an email or a host is cut before it
    reaches a failure line."""
    base = materialize(tmp_path / "repo")
    rows = cloud_rows()
    # The same logicalId under another name: the name is in the failure.
    rows[0]["displayName"] = "Sales a.person@example.invalid"
    result = plan_of(base, rows)
    (failure,) = [f for f in result.failures if f.rule == "name"]
    assert "logicalId" in failure.message
    assert "a.person@example.invalid" not in f"{failure.message} {failure.fix}"


# -- the write type -----------------------------------------------------------


def test_the_requests_are_posts_inside_the_workspace(repo: Path) -> None:
    """Create: a POST to the item list with the name, the type and the
    definition. Update: a POST to `updateDefinition?updateMetadata=True`.
    No new verb and no path outside the workspace: no gate change. A byte
    changed in a sent file is another digest."""
    target = gate.Target(make_profile(), "dev")
    write = deploy_write.Deploy(repo, SCOPE, git=clean, journal=lambda *_: [])
    reads: list[str] = []

    def read(path: str) -> Any:
        reads.append(path)
        return {"value": cloud_rows()}

    plan = gate.make_plan(write, target, read)
    assert reads == [f"/workspaces/{DEV_ID}/items"]
    requests = [(r.method, r.path) for r in plan.draft.requests]
    base = f"/workspaces/{DEV_ID}/items"
    update = "/updateDefinition?updateMetadata=True"
    assert requests == [
        ("POST", f"{base}/{NOTEBOOK_ID}{update}"),
        ("POST", base),
        ("POST", f"{base}/{MODEL_ID}{update}"),
        ("POST", base),
    ]
    for request in plan.draft.requests:
        assert send_step._path_is_bound(request.path, DEV_ID), request.path
    report = json.loads(plan.draft.requests[-1].body or b"{}")
    assert (report["displayName"], report["type"]) == ("Sales Overview", "Report")
    assert report["definition"]["format"] == "PBIR"
    assert {p["path"] for p in report["definition"]["parts"]} >= {"definition.pbir"}
    held = json.loads(plan.draft.requests[2].body or b"{}")
    assert set(held) == {"definition"}
    assert plan.params == {"repo": str(repo.resolve()),
                           "take_over_portal_changes": False}
    (repo / "Nightly.DataPipeline" / "pipeline-content.json").write_text("{}")
    assert gate.make_plan(write, target, read).digest != plan.digest
    # A report waiting for its model is no request: every body can be sent.
    rows = [row for row in cloud_rows() if row["type"] != "SemanticModel"]
    waiting = gate.make_plan(write, target, lambda _: {"value": rows})
    for request in waiting.draft.requests:
        assert b"byPath" not in (request.body or b""), request.path


def test_the_item_list_is_read_whole(repo: Path) -> None:
    """Every page, by its continuation token; more than 20 pages decides
    nothing."""
    pages = [{"value": cloud_rows()[:1], "continuationToken": "a b"},
             {"value": cloud_rows()[1:]}]  # fmt: skip
    reads: list[str] = []

    def read(path: str) -> Any:
        reads.append(path)
        return pages[len(reads) - 1]

    rows = deploy_write.list_items(read, DEV_ID, SCOPE)
    assert len(rows) == 3
    assert reads[1] == f"/workspaces/{DEV_ID}/items?continuationToken=a%20b"
    endless = {"value": [], "continuationToken": "a"}
    with pytest.raises(gate.GateRefused) as cut:
        deploy_write.list_items(lambda _: endless, DEV_ID, SCOPE)
    assert "more than 20 pages" in cut.value.message


def test_verify_reads_the_ids_back(repo: Path) -> None:
    """Every held id is still there, every created item is there, no planned
    name is there twice, folded, and each type holds the count the plan
    expects (#80)."""
    write = deploy_write.Deploy(repo, SCOPE, git=clean, journal=lambda *_: [])
    target = gate.Target(make_profile(), "dev")
    plan = gate.make_plan(write, target, lambda _: {"value": cloud_rows()})
    model = next(r for r in plan.draft.requests if MODEL_ID in r.path)
    definition = json.loads(model.body or b"{}")
    new_ids = iter(["aaaaaaaa-aaaa-aaaa-aaaa-0000000000e0",
                    "aaaaaaaa-aaaa-aaaa-aaaa-0000000000e1"])  # fmt: skip
    sent = tuple(
        gate.Sent(200) if "updateDefinition" in r.path
        else gate.Sent(201, body={"id": next(new_ids)})
        for r in plan.draft.requests
    )  # fmt: skip

    def read_back(path: str, rows: list[dict[str, Any]]) -> Any:
        if path.endswith("/getDefinition"):
            return gate.Sent(200, body=definition)
        return {"value": rows}

    created = [
        {"id": f"aaaaaaaa-aaaa-aaaa-aaaa-0000000000e{n}", "displayName": name,
         "type": kind}
        for n, (name, kind) in enumerate(
            [("Nightly", "DataPipeline"), ("Sales Overview", "Report")])
    ]  # fmt: skip
    after = cloud_rows() + created
    rows = [
        (after, []),
        (cloud_rows(), ["pipeline Nightly was created",
                        "report Sales Overview was created",
                        deploy_write.CREATED_ID.format(
                            label="pipeline Nightly", item_id=created[0]["id"]),
                        deploy_write.CREATED_ID.format(
                            label="report Sales Overview",
                            item_id=created[1]["id"]),
                        "1 pipeline item(s) (the workspace holds 0)",
                        "1 report item(s) (the workspace holds 0)"]),
        ([r for r in after if r["id"] != MODEL_ID] + [{**after[0], "id": "x"}],
         [f"model Sales kept its id {MODEL_ID}"]),
        ([*after, {**after[0], "id": "y", "displayName": "SALES"}],
         ["one model named Sales (the workspace holds 2)",
          "1 model item(s) (the workspace holds 2)"]),
    ]  # fmt: skip
    for listing, unmet in rows:
        got = write.verify(plan, lambda p, rows=listing: read_back(p, rows), sent)
        assert list(got) == unmet, unmet


# -- the command --------------------------------------------------------------


@dataclass
class FakeWorkspace:
    """The item list of `dev`, behind a session whose client sends nothing."""

    rows: list[dict[str, Any]] = field(default_factory=cloud_rows)
    reads: list[str] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    def read(self, path: str) -> Any:
        self.reads.append(path)
        return {"value": self.rows}

    def refuse(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a plan sends nothing: {request.method}")

    def open(self, profile: Profile) -> cli_gate.Session:
        self.opened.append(profile.name)
        http = httpx.Client(
            transport=httpx.MockTransport(self.refuse),
            base_url="https://tenant.invalid/v1",
            headers={"Authorization": f"Bearer {token_for(gate.PLACEHOLDER_TENANT)}"},
        )
        return cli_gate.Session(http=http, read=self.read)


@pytest.fixture
def workspace(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspace:
    fake = FakeWorkspace()
    monkeypatch.setattr(cli_gate, "open_session", fake.open)
    monkeypatch.setattr(deploy_write, "read_git_state", clean)
    return fake


def deploy(*args: str, json_mode: bool = True):
    return runner.invoke(
        app, [*(["--json"] if json_mode else []), "deploy", *args],
        env={"COLUMNS": "200"},
    )  # fmt: skip


def hashes() -> int:
    with state.state() as db:
        return int(db.execute("SELECT COUNT(*) FROM plan_hashes").fetchone()[0])


def test_the_plan_prints_each_item_and_a_plan_hash(
    repo: Path, workspace: FakeWorkspace
) -> None:
    """Exit 0. Each item: the action, the id held or new, the binding, `✓`
    preflight. A plan hash for `--confirm`. `--json` is versioned."""
    save(make_profile())
    result = deploy(SCOPE, "--plan", "--path", str(repo))
    assert result.exit_code == 0, result.output + result.stderr
    body = json.loads(result.stdout)
    assert body["schema_version"] == deploy_write.SCHEMA_VERSION == 1
    assert (body["status"], body["commit"], body["operation"]) == (
        "planned", HEAD, "workspace.deploy"
    )
    assert len(body["plan_hash"]) == 16 and hashes() == 1
    assert body["counts"] == {"create": 2, "update": 2, "skip": 0}
    assert [(i["action"], i["id_held"], i["preflight"]) for i in body["items"]] == [
        ("update", True, "pass"), ("create", False, "pass"),
        ("update", True, "pass"), ("create", False, "pass"),
    ]  # fmt: skip
    assert body["items"][-1]["binding"] == {
        "model": "Sales", "model_id": MODEL_ID, "source": "deploy"
    }  # fmt: skip
    assert workspace.reads == [f"/workspaces/{DEV_ID}/items"]
    text = deploy(SCOPE, "--plan", "--path", str(repo), json_mode=False).stdout
    for line in (
        "deploy plan · acme/dev · stage dev · 4 item(s): 2 create · 2 update · 0 skip",
        f"  ✓ update · model Sales · id held {MODEL_ID}",
        "  ✓ create · pipeline Nightly · new id",
        "  ✓ create · report Sales Overview · new id · bound to model Sales (by id)",
        "  ⚠ model Sales: portal state unknown — this update replaces it",
        "plan hash: ",
    ):
        assert line in text, line


def test_a_report_that_waits_for_its_model_is_a_warn_row(
    repo: Path, workspace: FakeWorkspace
) -> None:
    """The model is new, so the report has no id to bind to: it leaves this
    plan with a `⚠` row, and the hash covers what can be sent."""
    save(make_profile())
    workspace.rows = [r for r in cloud_rows() if r["type"] != "SemanticModel"]
    result = deploy(SCOPE, "--plan", "--path", str(repo))
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert [i["name"] for i in body["items"]] == ["Load Orders", "Nightly", "Sales"]
    wait = WAITS.format(name="Sales Overview", model="Sales")
    assert wait in body["warnings"]
    text = deploy(SCOPE, "--plan", "--path", str(repo), json_mode=False).stdout
    assert f"  ⚠ {wait}" in text


def test_nothing_to_deploy_exits_0_with_no_hash(
    repo: Path, workspace: FakeWorkspace
) -> None:
    """Every item known in the workspace, unchanged since the `fs` deploy
    that sent these very files: `noop`, exit 0, no plan hash."""
    save(make_profile())
    workspace.rows = known_rows()
    items = plan_of(repo, known_rows()).items
    with state.state() as db:
        db.execute(
            "INSERT INTO write_journal (started_utc, finished_utc, profile, "
            "tenant_id, workspace_id, operation, step, steps, method, path, "
            "old_value, new_value, status) VALUES (?, ?, 'acme', ?, ?, ?, 1, 1, "
            "'POST', '/x', ?, ?, 'done')",
            (
                DEPLOYED_AT, DEPLOYED_AT, gate.PLACEHOLDER_TENANT, DEV_ID,
                deploy_write.OPERATION,
                json.dumps({r.label: "absent" for r in items}),
                json.dumps({r.label: r.after for r in items}),
            ),
        )  # fmt: skip
        db.commit()
    result = deploy(SCOPE, "--plan", "--path", str(repo))
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert (body["status"], body["plan_hash"]) == ("noop", None)
    assert body["counts"] == {"create": 0, "update": 0, "skip": 4}
    assert hashes() == 0
    human = deploy(SCOPE, "--plan", "--path", str(repo), json_mode=False)
    assert "nothing to deploy" in human.stdout


def test_the_stage_seam_is_entered_once_per_run(
    repo: Path, tmp_path: Path, workspace: FakeWorkspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`stage(repo_dir, env, *, tmp, profile)` is a context manager: entered
    once, with the target's stage, left at the end. The parts are read from
    the folder it yields: a temporary copy of the item folders (#81), gone
    when the run ends."""
    with stage_seam.stage(repo, "dev", tmp=None) as copy:
        assert copy != repo and copy.is_dir()
        content = "Nightly.DataPipeline/pipeline-content.json"
        assert (copy / content).read_bytes() == (repo / content).read_bytes()
    assert not copy.exists(), "the temporary stage is removed"
    staged = tmp_path / "staged"
    shutil.copytree(repo, staged)
    (staged / "Nightly.DataPipeline" / "pipeline-content.json").write_text('{"x": 1}')
    seen: list[str] = []

    @contextmanager
    def swap(
        root: Path, env: str, *, tmp: Path | None = None, profile: Any = None
    ) -> Iterator[Path]:
        seen.append(f"enter {env}")
        yield staged
        seen.append("leave")

    monkeypatch.setattr(stage_seam, "stage", swap)
    save(make_profile())
    body = json.loads(deploy(SCOPE, "--plan", "--path", str(repo)).stdout)
    assert seen == ["enter dev", "leave"]
    want = {r.label: r.definition_hash for r in plan_of(repo, staged=staged).items}
    got = {i["name"]: i["definition_hash"] for i in body["items"]}
    assert got["Nightly"] == want["pipeline Nightly"]
    assert got["Nightly"] != plan_of(repo).items[1].definition_hash


def test_a_preflight_failure_exits_2_with_its_fix_and_no_hash(
    tmp_path: Path, workspace: FakeWorkspace
) -> None:
    """Every failure and its fix line, `unanswered` `preflight`, no plan
    hash. A local failure reads no tenant: no session is opened."""
    save(make_profile())
    rows = [
        (variant(tmp_path, "dynamic_datasource"), "datasource", []),
        (variant(tmp_path, "unbound_report"), "binding", ["acme"]),
    ]
    for root, rule, opened in rows:
        workspace.opened.clear()
        result = deploy(SCOPE, "--plan", "--path", str(root))
        assert result.exit_code == 2, result.output
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["preflight"], body
        assert [f["rule"] for f in body["failures"]] == [rule]
        assert "fix: " in body["error"] and "no plan hash" in body["error"]
        assert set(body) == {"error", "unanswered", "schema_version", "failures"}
        assert workspace.opened == opened, rule
        human = deploy(SCOPE, "--plan", "--path", str(root), json_mode=False)
        assert "    fix: " in human.stderr, rule
    assert hashes() == 0


def test_the_command_refuses_before_any_read(
    repo: Path, workspace: FakeWorkspace
) -> None:
    """No `--plan`, a bad scope, no client, a client with no write opt-in, an
    unlinked workspace, writes off, no folder: exit 2, nothing read."""
    save(make_profile())
    rows = [
        ((SCOPE,), "command"),
        (("acme", "--plan"), "scope"),
        (("nobody/dev", "--plan"), "profile"),
        (("acme/test", "--plan"), "workspace"),
        ((SCOPE, "--plan", "--path", str(repo / "nope")), "path"),
    ]
    for args, reason in rows:
        result = deploy(*args)
        assert result.exit_code == 2, args
        assert json.loads(result.stdout)["unanswered"] == [reason], args
    # The stage of #81 refuses a parameter.yml it cannot apply, before any read.
    (repo / "parameter.yml").write_text("key_value_replace: []\n")
    refused = deploy(SCOPE, "--plan", "--path", str(repo))
    assert json.loads(refused.stdout)["unanswered"] == ["params"], refused.output
    (repo / "parameter.yml").unlink()
    save(make_profile(tenant_id="11111111-2222-3333-4444-555555555555"))
    assert json.loads(deploy(SCOPE, "--plan").stdout)["unanswered"] == ["tenant"]
    save(make_profile(writes_allowed_tenant=""))
    assert json.loads(deploy(SCOPE, "--plan").stdout)["unanswered"] == ["tenant"]
    save(make_profile(writes={}))
    off = deploy(SCOPE, "--plan", "--path", str(repo))
    assert json.loads(off.stdout)["unanswered"] == ["writes-off"]
    assert workspace.opened == [] and workspace.reads == []
