"""The publish workflow and the version source.

The workflow uploads to PyPI, so its controls are held here exactly, not in a
review. `violations` reads every workflow file and names each control that a
file breaks:

- `publish.yml` starts on a dispatch only, with a required `version` input.
- Each of its jobs carries the exact guard: the public repo, the branch `main`.
- Each of its jobs is exactly the steps below, in order: name, action, script
  (whitespace aside), env and inputs. No script holds an expression.
- Its publish job runs in the `pypi` environment, and is the one job of any
  workflow that can mint an id token or use the PyPI publish action.
- No workflow reads a secret, uploads from a script, has a job-level `uses:`,
  has `write-all`, or uses an action not pinned to a full commit SHA.

A table of broken copies proves that each control is checked: each one must
give a violation.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

import fabricsensei

ROOT = Path(__file__).parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
PUBLISH = "publish.yml"
#: The public repo the mirror script pushes to. The workflow runs there only.
PUBLIC_REPO = "cecadata/fs"
GUARD = f"github.repository == '{PUBLIC_REPO}' && github.ref == 'refs/heads/main'"
PUBLISH_ACTION = "pypa/gh-action-pypi-publish@"
SHA = re.compile(r"^[a-z0-9_.-]+/[a-z0-9_./-]+@[0-9a-f]{40}$")
SECRET = re.compile(r"\$\{\{[^}]*\bsecrets\b", re.IGNORECASE)
#: A script that could upload a package. Only the publish job uploads, and it
#: does it with the pinned action, never from a script.
UPLOADS = re.compile(
    r"twine|pypi|\bupload\b|\b(uv|flit|poetry|hatch|pdm)\s+publish\b", re.IGNORECASE
)

CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_UV = "astral-sh/setup-uv@c18668ad3cf93ea998bef934396af7bb5c839dc7"
UPLOAD = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
DOWNLOAD = "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
PYPI = PUBLISH_ACTION + "dc37677b2e1c63e2034f94d8a5b11f265b73ba33"

WANT = {"WANT": "${{ inputs.version }}"}
TIP_CHECK = """
set -euo pipefail
tip="$(git ls-remote "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git" refs/heads/main | cut -f1)"
if [ -z "$tip" ] || [ "$tip" != "$GITHUB_SHA" ]; then
  echo "This run is at $GITHUB_SHA, main is at ${tip:-nothing}. Nothing is published." >&2
  exit 1
fi
"""  # noqa: E501

#: Every step of each job of `publish.yml`, in order.
STEPS: dict[str, list[dict[str, Any]]] = {
    "build": [
        {"uses": CHECKOUT, "with": {"persist-credentials": False}},
        {"name": "Check the commit is the tip of main", "run": TIP_CHECK},
        {
            "uses": SETUP_UV,
            "with": {
                "version": "0.11.8",
                "python-version": "3.12.9",
                "enable-cache": False,
            },
        },
        {
            "name": "Check the version",
            "env": WANT,
            "run": """
                set -euo pipefail
                have="$(uv run --no-project python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
                if [ "$have" != "$WANT" ]; then
                  echo "pyproject.toml says $have, the input says $WANT. Nothing is published." >&2
                  exit 1
                fi
            """,  # noqa: E501
        },
        {"name": "Install", "run": "uv sync --locked --group build"},
        {"name": "Lint", "run": "uv run --locked ruff check"},
        {
            "name": "Test",
            "env": {"_TYPER_FORCE_DISABLE_TERMINAL": "1"},
            "run": "uv run --locked pytest",
        },
        {
            "name": "Build",
            "run": "uv build --no-build-isolation --python .venv/bin/python"
            " --out-dir dist",
        },
        {
            "name": "Check the files",
            "env": WANT,
            "run": """
                set -euo pipefail
                ls -l dist
                test -f "dist/fabricsensei-$WANT.tar.gz"
                test -f "dist/fabricsensei-$WANT-py3-none-any.whl"
                test "$(ls dist | wc -l)" -eq 2
            """,
        },
        {
            "name": "Wheel and sdist contents",
            "env": {"FS_DIST_DIR": "dist"},
            "run": "uv run --locked pytest -q tests/test_wheel_contents.py",
        },
        {
            "uses": UPLOAD,
            "with": {
                "name": "dist",
                "path": "dist/",
                "if-no-files-found": "error",
                "retention-days": 7,
            },
        },
    ],
    "publish": [
        {"uses": DOWNLOAD, "with": {"name": "dist", "path": "dist/"}},
        {"name": "Check the commit is still the tip of main", "run": TIP_CHECK},
        {"uses": PYPI},
    ],
}


def load_workflows() -> dict[str, dict[str, Any]]:
    paths = [*WORKFLOWS.rglob("*.yml"), *WORKFLOWS.rglob("*.yaml")]
    return {
        path.relative_to(WORKFLOWS).as_posix(): yaml.safe_load(
            path.read_text(encoding="utf-8")
        )
        for path in sorted(paths)
    }


def triggers(workflow: dict[str, Any]) -> Any:
    # YAML 1.1 reads the bare key `on` as the boolean `True`.
    return workflow.get("on", workflow.get(True))


def norm(text: Any) -> str:
    return " ".join(str(text).split())


def norm_step(step: dict[str, Any]) -> dict[str, Any]:
    out = dict(step)
    if "run" in out:
        out["run"] = norm(out["run"])
    if "uses" in out:
        out["uses"] = str(out["uses"]).casefold()
    return out


def strings(value: Any) -> Iterator[str]:
    """Every key and value of a workflow, as text."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif value is not None:
        yield str(value)


def violations(flows: dict[str, dict[str, Any]]) -> list[str]:
    found: list[str] = []
    for name, flow in flows.items():
        if any(SECRET.search(text) for text in strings(flow)):
            found.append(f"{name}: reads a secret")
        top = flow.get("permissions")
        if not isinstance(top, dict) or "id-token" in top:
            found.append(f"{name}: top permissions {top!r}")
        for job_name, job in flow.get("jobs", {}).items():
            where = f"{name}/{job_name}"
            mints = (name, job_name) == (PUBLISH, "publish")
            if "uses" in job:
                found.append(f"{where}: job-level uses")
            perms = job.get("permissions", {})
            if not isinstance(perms, dict):
                found.append(f"{where}: permissions {perms!r}")
            elif "id-token" in perms and not mints:
                found.append(f"{where}: id-token")
            for step in job.get("steps", []):
                if UPLOADS.search(str(step.get("run", ""))) and not mints:
                    found.append(f"{where}: uploads from a script")
                if "uses" not in step:
                    continue
                uses = str(step["uses"]).casefold()
                if not SHA.match(uses):
                    found.append(f"{where}: not pinned {uses}")
                if uses.startswith(PUBLISH_ACTION) and not mints:
                    found.append(f"{where}: PyPI publish action")

    flow = flows.get(PUBLISH)
    if flow is None:
        return [*found, f"{PUBLISH}: missing"]
    on = triggers(flow)
    if not isinstance(on, dict) or list(on) != ["workflow_dispatch"]:
        found.append(f"{PUBLISH}: triggers {on!r}")
    else:
        inputs = (on["workflow_dispatch"] or {}).get("inputs", {})
        version = inputs.get("version") or {}
        if (version.get("required"), version.get("type")) != (True, "string"):
            found.append(f"{PUBLISH}: version input {version!r}")
    if flow.get("permissions") != {"contents": "read"}:
        found.append(f"{PUBLISH}: top permissions")
    jobs = flow.get("jobs", {})
    if set(jobs) != set(STEPS):
        return [*found, f"{PUBLISH}: jobs {sorted(jobs)}"]
    for job_name, job in jobs.items():
        if norm(job.get("if")) != GUARD:
            found.append(f"{PUBLISH}/{job_name}: guard {job.get('if')!r}")
        steps = job.get("steps", [])
        for step in steps:
            if "${{" in str(step.get("run", "")):
                found.append(f"{PUBLISH}/{job_name}: expression in {step.get('name')}")
        got = [norm_step(step) for step in steps]
        if got != [norm_step(step) for step in STEPS[job_name]]:
            found.append(f"{PUBLISH}/{job_name}: steps")
    build, publish = jobs["build"], jobs["publish"]
    if "permissions" in build:
        found.append(f"{PUBLISH}/build: permissions")
    if publish.get("permissions") != {"id-token": "write"}:
        found.append(f"{PUBLISH}/publish: permissions")
    if (publish.get("environment") or {}).get("name") != "pypi":
        found.append(f"{PUBLISH}/publish: environment")
    if publish.get("needs") != "build":
        found.append(f"{PUBLISH}/publish: needs")
    return found


def test_every_workflow_keeps_the_release_controls() -> None:
    flows = load_workflows()
    assert PUBLISH in flows and "ci.yml" in flows
    assert violations(flows) == []


def _job(flows: dict[str, Any], job: str) -> dict[str, Any]:
    return flows[PUBLISH]["jobs"][job]


def _step(flows: dict[str, Any], job: str, name: str) -> dict[str, Any]:
    return next(s for s in _job(flows, job)["steps"] if s.get("name") == name)


def _drop(job: str, name: str) -> Callable[[dict[str, Any]], None]:
    def breaks(flows: dict[str, Any]) -> None:
        _job(flows, job)["steps"].remove(_step(flows, job, name))

    breaks.__name__ = f"no {name!r} in {job}"
    return breaks


def _negated_guard(flows: dict[str, Any]) -> None:
    _job(flows, "publish")["if"] = f"!({GUARD})"


def _widened_guard(flows: dict[str, Any]) -> None:
    _job(flows, "build")["if"] = f"{GUARD} || true"


def _push_trigger(flows: dict[str, Any]) -> None:
    triggers(flows[PUBLISH])["push"] = {"tags": ["v*"]}


def _second_publishing_workflow(flows: dict[str, Any]) -> None:
    flows["nested/release.yaml"] = copy.deepcopy(flows[PUBLISH])


def _extra_action_in_publish(flows: dict[str, Any]) -> None:
    _job(flows, "publish")["steps"].insert(1, {"uses": CHECKOUT})


def _unlocked_sync(flows: dict[str, Any]) -> None:
    _step(flows, "build", "Install")["run"] = "uv sync --group build"


def _build_isolation_on(flows: dict[str, Any]) -> None:
    _step(flows, "build", "Build")["run"] = "uv build --out-dir dist"


def _job_level_uses(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["reuse"] = {"uses": "acme/flows/.github/x.yml@" + "a" * 40}


def _unpinned_action(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["verify"]["steps"][0]["uses"] = "actions/checkout@v7"


def _publish_action_in_capitals(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["verify"]["steps"].append({"uses": PYPI.upper()})


def _secret_token(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["verify"]["steps"].append(
        {"run": "echo ok", "env": {"TOKEN": "${{ secrets.PYPI_TOKEN }}"}}
    )


def _twine_upload(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["verify"]["steps"].append(
        {"run": "uvx twine upload dist/*"}
    )


def _uv_publish(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["verify"]["steps"].append({"run": "uv publish"})


def _pypi_in_a_script(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["jobs"]["verify"]["steps"].append(
        {"run": "curl -F content=@dist/x.whl https://upload.pypi.org/legacy/"}
    )


def _id_token_in_build(flows: dict[str, Any]) -> None:
    _job(flows, "build")["permissions"] = {"id-token": "write"}


def _write_all(flows: dict[str, Any]) -> None:
    flows["ci.yml"]["permissions"] = "write-all"


def _expression_in_a_script(flows: dict[str, Any]) -> None:
    _step(flows, "build", "Lint")["run"] = "echo ${{ inputs.version }}"


BROKEN = [
    _negated_guard,
    _widened_guard,
    _push_trigger,
    _second_publishing_workflow,
    _extra_action_in_publish,
    _drop("build", "Check the commit is the tip of main"),
    _drop("build", "Check the version"),
    _drop("build", "Wheel and sdist contents"),
    _drop("publish", "Check the commit is still the tip of main"),
    _unlocked_sync,
    _build_isolation_on,
    _job_level_uses,
    _unpinned_action,
    _publish_action_in_capitals,
    _secret_token,
    _twine_upload,
    _uv_publish,
    _pypi_in_a_script,
    _id_token_in_build,
    _write_all,
    _expression_in_a_script,
]


def test_each_broken_control_is_a_violation() -> None:
    real = load_workflows()
    for breaks in BROKEN:
        flows = copy.deepcopy(real)
        breaks(flows)
        assert violations(flows), breaks.__name__


#: The cost rule of `ci.yml`. A private repo pays for its runner minutes, so a
#: pull request or a push there starts no job: a person starts a run by hand.
#: A public repo pays nothing and runs the full matrix on each change.
PUBLIC = "!github.event.repository.private"
CI_IF = {
    "verify": f"${{{{ {PUBLIC} || github.event_name == 'workflow_dispatch' }}}}",
    "wheel": f"${{{{ {PUBLIC} || github.event_name == 'workflow_dispatch' }}}}",
    "package": f"${{{{ {PUBLIC} || inputs.full }}}}",
}
CI_MATRIX = {
    "os": f"${{{{ fromJSON(({PUBLIC} || inputs.full)"
    """ && '["ubuntu-latest", "macos-latest", "windows-latest"]'"""
    """ || '["ubuntu-latest"]') }}""",
    "python": f"${{{{ fromJSON(({PUBLIC} || inputs.full)"
    """ && '["3.12", "3.13"]' || '["3.12"]') }}""",
}


def test_ci_starts_a_job_in_a_private_repo_only_by_hand() -> None:
    flow = load_workflows()["ci.yml"]
    on = triggers(flow)
    assert set(on) == {"pull_request", "push", "workflow_dispatch"}
    full = on["workflow_dispatch"]["inputs"]["full"]
    assert (full["type"], full["default"]) == ("boolean", False)
    jobs = flow["jobs"]
    assert {name: norm(job.get("if")) for name, job in jobs.items()} == CI_IF
    assert jobs["verify"]["strategy"]["matrix"] == CI_MATRIX
    # A push never cancels a run started by hand, and a short run never
    # cancels a full one.
    assert flow["concurrency"] == {
        "group": "ci-${{ github.event_name }}-${{ inputs.full }}-${{ github.ref }}",
        "cancel-in-progress": True,
    }


def test_the_version_has_one_source() -> None:
    source = (ROOT / "src" / "fabricsensei" / "__init__.py").read_text(encoding="utf-8")
    assert not re.search(r"""__version__\s*=\s*["']""", source)
    assert 'version("fabricsensei")' in source


def test_a_tree_with_no_install_reads_an_unknown_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise fabricsensei.PackageNotFoundError(name)

    monkeypatch.setattr(fabricsensei, "version", missing)
    assert fabricsensei._installed_version() == "0+unknown"
