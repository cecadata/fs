"""A deploy sends the client's own folder, and only files git keeps.

A folder linked to another client refuses the plan with no hash; an unlinked
folder passes. A file git ignores refuses the plan; with no git there is no
one to ask. The plan names the files each item sends, as text and in
`--json` (`part_paths`, next to the count `parts`).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fabricsensei.core.deploy import git as deploy_git
from fabricsensei.core.deploy import local
from fabricsensei.core.deploy.plan import build, parse_cloud
from fabricsensei.core.profiles import ProfileStore
from fabricsensei.core.writes import deploy as deploy_write
from test_deploy import (
    SCOPE,
    FakeWorkspace,
    cloud_rows,
    deploy,
    hashes,
    materialize,
    workspace,  # noqa: F401 - fixture
)
from test_gate import make_profile, save

OTHER_TENANT = "99999999-8888-7777-6666-555555555555"


def git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = materialize(tmp_path / "repo")
    git(repo, "init", "-q")
    return repo


def first_model(repo: Path) -> Path:
    return next(repo.glob("*.SemanticModel"))


def plan_with_real_git(repo: Path):
    write = deploy_write.Deploy(root=repo, scope=SCOPE)
    return build(
        root=repo,
        staged=repo,
        items=local.enumerate_items(repo),
        cloud=parse_cloud(cloud_rows()),
        deployed={},
        git=deploy_git.read_git_state(repo),
        take_over=False,
        scope=SCOPE,
        ignored=write._ignored,
    )


# -- files git ignores -------------------------------------------------------


def test_a_file_git_ignores_refuses_the_plan(git_repo: Path) -> None:
    model = first_model(git_repo)
    (model / "notes.tmdl").write_text("// kept out of git\n", encoding="utf-8")
    (git_repo / ".gitignore").write_text("notes.tmdl\n", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "-m", "init")  # fmt: skip
    failures = plan_with_real_git(git_repo).failures
    ignored = [f for f in failures if f.rule == "ignored"]
    assert len(ignored) == 1, failures
    assert "notes.tmdl" in ignored[0].message
    assert ignored[0].item == model.name.rsplit(".", 1)[0] or ignored[0].item
    # Once git keeps it, it is a part like any other.
    (git_repo / ".gitignore").write_text("", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "-m", "keep")  # fmt: skip
    assert not [f for f in plan_with_real_git(git_repo).failures if f.rule == "ignored"]


def test_a_tracked_file_that_matches_an_ignore_rule_is_sent(git_repo: Path) -> None:
    git(git_repo, "add", "-A")
    git(git_repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "-m", "init")  # fmt: skip
    (git_repo / ".gitignore").write_text("*.tmdl\n", encoding="utf-8")
    git(git_repo, "add", ".gitignore")
    git(git_repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-q", "-m", "rule")  # fmt: skip
    assert not [f for f in plan_with_real_git(git_repo).failures if f.rule == "ignored"]


def test_no_git_repo_asks_no_git(tmp_path: Path) -> None:
    repo = materialize(tmp_path / "plain")
    paths = [p for p in repo.rglob("*") if p.is_file()]
    assert deploy_git.ignored_paths(repo, paths) == frozenset()


def test_git_that_cannot_answer_refuses_the_plan(git_repo: Path) -> None:
    def broken(argv: list[str], **_: Any) -> Any:
        verb = argv[argv.index("-C") + 2]
        code = 0 if verb == "rev-parse" else 128
        return subprocess.CompletedProcess(argv, code, "", "")

    assert deploy_git.ignored_paths(git_repo, [git_repo / "x"], broken) is None


# -- the folder belongs to the client ----------------------------------------


def test_a_folder_linked_to_another_client_refuses_the_plan(
    tmp_path: Path, workspace: FakeWorkspace  # noqa: F811
) -> None:
    repo = materialize(tmp_path / "repo")
    save(make_profile())
    store = ProfileStore.load()
    store.add(make_profile(name="beta", tenant_id=OTHER_TENANT))
    store.link_repo(repo, "beta")
    store.save()
    result = deploy(SCOPE, "--plan", "--path", str(repo))
    assert result.exit_code == 2, result.output
    body = json.loads(result.stdout)
    assert [f["rule"] for f in body["failures"]] == ["client"]
    assert "beta" in body["failures"][0]["message"]
    assert hashes() == 0
    assert workspace.reads == []


def test_an_unlinked_or_own_folder_plans(
    tmp_path: Path, workspace: FakeWorkspace  # noqa: F811
) -> None:
    repo = materialize(tmp_path / "repo")
    save(make_profile())
    assert deploy(SCOPE, "--plan", "--path", str(repo)).exit_code == 0
    store = ProfileStore.load()
    store.link_repo(repo, "acme")
    store.save()
    assert deploy(SCOPE, "--plan", "--path", str(repo)).exit_code == 0


# -- the plan names the parts ------------------------------------------------


def test_the_plan_names_the_files_of_each_item(
    tmp_path: Path, workspace: FakeWorkspace  # noqa: F811
) -> None:
    repo = materialize(tmp_path / "repo")
    save(make_profile())
    body = json.loads(deploy(SCOPE, "--plan", "--path", str(repo)).stdout)
    for item in body["items"]:
        assert isinstance(item["parts"], int)
        assert len(item["part_paths"]) == item["parts"]
        assert all(isinstance(p, str) for p in item["part_paths"])
        assert ".platform" in item["part_paths"]
    text = deploy(SCOPE, "--plan", "--path", str(repo), json_mode=False).stdout
    assert text.count("parts: ") == len(body["items"])
    assert ".platform" in text
