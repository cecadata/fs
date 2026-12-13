"""`fs repo init` (#275): the agent files of a Power BI repo, local only.

Every path of the kit: monitor only, no git, deploy with git, files that are
there, `--overwrite`, a CRLF repo, a settings merge, and `parameter.yml` made
from a fixture `expressions.tmdl` and read back by the real deploy stage.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import typer
import yaml
from typer.testing import CliRunner

from fabricsensei.cli import _ROOT_FLAGS, _ROOT_VALUE_OPTIONS, app, hoist_root_options
from fabricsensei.core import repokit
from fabricsensei.core.deploy import params as params_core
from fabricsensei.core.profiles import ProfileStore

runner = CliRunner()


@pytest.fixture(autouse=True)
def acme_client(config_home: Path) -> None:
    """`--client acme` names a client of this machine."""
    from fabricsensei.core.profiles import Profile

    store = ProfileStore()
    store.add(
        Profile(
            name="acme",
            tenant_id="11111111-2222-3333-4444-555555555555",
            client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            microsoft_account="operator@example.invalid",
        )
    )
    store.save()
ROOT = Path(__file__).parent.parent
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
ROOT_GROUP = typer.main.get_command(app)

EXPRESSIONS = (
    'expression Server = "dev-sql.example.invalid" meta [IsParameterQuery=true, '
    'Type="Text", IsParameterQueryRequired=true]\n'
    "\tlineageTag: 00000000-0000-0000-0000-0000000000b1\n\n"
    'expression \'Sales Db\' = "SalesDev" meta [IsParameterQuery=true, Type="Text"]\n'
    "\tlineageTag: 00000000-0000-0000-0000-0000000000b2\n\n"
    "expression Limit = 500 meta [IsParameterQuery=true, Type=\"Number\"]\n\n"
    'expression Env = "dev" & "x" meta [IsParameterQuery=true, Type="Text"]\n\n'
    'expression Helper = "not a parameter"\n'
)
#: Each kit file, as `files[]` lists them.
ORDER = [
    repokit.AGENTS_FILE,
    repokit.IMPORT_FILE,
    repokit.GITIGNORE,
    repokit.GITATTRIBUTES,
    repokit.PARAMETER_FILE,
    repokit.SETTINGS_FILE,
]


def make_repo(root: Path, *, newline: str = "\n", git: bool = False) -> Path:
    """A PBIP repo with one model whose parameters are in `expressions.tmdl`."""
    model = root / "Sales.SemanticModel"
    (model / "definition").mkdir(parents=True)
    platform = {
        "metadata": {"type": "SemanticModel", "displayName": "Sales"},
        "config": {
            "version": "2.0",
            "logicalId": "00000000-0000-0000-0000-0000000000a1",
        },
    }
    (model / ".platform").write_bytes(
        json.dumps(platform, indent=2).replace("\n", newline).encode()
    )
    (model / "definition" / "expressions.tmdl").write_bytes(
        EXPRESSIONS.replace("\n", newline).encode()
    )
    (model / "definition" / "model.tmdl").write_bytes(
        newline.join(["model Model", "\tculture: en-US", ""]).encode()
    )
    (root / "Sales.pbip").write_bytes(
        newline.join(['{', '  "version": "1.0"', '}', ""]).encode()
    )
    if git:
        init_git(root)
    return root


def init_git(root: Path) -> None:
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main",
             "-C", str(root), *args],
            check=True, capture_output=True,
        )  # fmt: skip


def run(root: Path, *flags: str) -> tuple[int, dict[str, Any]]:
    result = runner.invoke(app, ["--json", "repo", "init", "--path", str(root), *flags])
    return result.exit_code, json.loads(result.stdout)


def actions(body: dict[str, Any]) -> dict[str, str]:
    return {row["path"]: row["action"] for row in body["files"]}


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".git/" not in path.as_posix() + "/"
        and "/.git/" not in f"/{path.relative_to(root).as_posix()}"
    }


# -- the paths -------------------------------------------------------------


def test_plan_lists_every_file_and_writes_nothing(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    before = snapshot(root)
    code, body = run(root, "--plan", "--client", "acme")
    assert code == 0
    assert [row["path"] for row in body["files"]] == ORDER
    assert set(actions(body).values()) == {repokit.CREATE}
    assert body["plan"] is True and body["written"] == 0 and body["git_repo"] is True
    assert body["pieces"] == {"agents": True, "git": True, "deploy": True,
                              "settings": True}  # fmt: skip
    assert body["next_command"] == shlex.join(
        ["fs", "repo", "init", "--path", str(root), "--client", "acme"]
    )
    assert snapshot(root) == before


def test_deploy_with_git_writes_every_file_and_a_rerun_is_current(
    tmp_path: Path,
) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    code, body = run(root, "--client", "acme")
    assert code == 0 and body["written"] == 6
    agents = (root / repokit.AGENTS_FILE).read_text(encoding="utf-8")
    assert agents.startswith("# AGENTS.md\n\n" + repokit.MD_START)
    for words in ("fs --json blip acme", "## Deploy only through fs", "Gateway",
                  "Merged is not deployed", "SQL is read-only", "diagramLayout.json",
                  "Deploy only from `main`"):  # fmt: skip
        assert words in agents, words
    assert "<client>" not in agents
    assert (root / repokit.IMPORT_FILE).read_text() == f"{repokit.IMPORT_LINE}\n"
    ignore = (root / repokit.GITIGNORE).read_text()
    assert "**/.pbi/localSettings.json" in ignore and "**/.pbi/cache.abf" in ignore
    assert "*.tmdl text eol=lf" in (root / repokit.GITATTRIBUTES).read_text()
    # The folder is not linked to acme yet: the link is the next step.
    assert body["next_command"] == shlex.join(
        ["fs", "clients", "edit", "acme", "--repo", str(root.resolve())]
    )
    store = ProfileStore.load()
    store.link_repo(root, "acme")
    store.save()
    after = snapshot(root)
    code, again = run(root, "--client", "acme")
    assert code == 0 and again["written"] == 0
    assert again["next_command"] == shlex.join(
        ["fs", "deploy", "--check-params", "--path", str(root)]
    )
    assert set(actions(again).values()) == {repokit.SKIP}
    assert not any(row["attention"] for row in again["files"])
    assert snapshot(root) == after


def test_monitor_only_writes_the_agent_context_only(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    code, body = run(root, "--monitor-only")
    assert code == 0
    assert actions(body) == {
        repokit.AGENTS_FILE: repokit.CREATE,
        repokit.IMPORT_FILE: repokit.CREATE,
        **{path: repokit.SKIP for path in ORDER[2:]},
    }
    assert body["pieces"] == {"agents": True, "git": False, "deploy": False,
                              "settings": False}  # fmt: skip
    assert body["parameters"] == []
    agents = (root / repokit.AGENTS_FILE).read_text()
    assert "## Deploy only through fs" not in agents
    assert "fs --json blip <client>" in agents, "no client named: the placeholder"
    assert "## Every day" in agents
    assert "Close Power BI Desktop before a merge" in agents, "the repo has git"
    assert not (root / repokit.GITIGNORE).exists()
    assert not (root / repokit.SETTINGS_FILE).exists()
    assert not (root / repokit.PARAMETER_FILE).exists()
    assert body["next_command"] == "fs blip"


def test_no_git_skips_the_git_files_and_still_deploys(tmp_path: Path) -> None:
    """A folder outside any git repo, and `--no-git` inside one, alike."""
    outside = make_repo(tmp_path / "plain")
    inside = make_repo(tmp_path / "repo", git=True)
    for root, flags, why in ((outside, (), "no git repo"), (inside, ("--no-git",),
                             "--no-git")):  # fmt: skip
        code, body = run(root, *flags)
        assert code == 0
        rows = {row["path"]: row for row in body["files"]}
        for path in (repokit.GITIGNORE, repokit.GITATTRIBUTES):
            assert (rows[path]["action"], rows[path]["why"]) == (repokit.SKIP, why)
            assert not (root / path).exists()
        assert rows[repokit.PARAMETER_FILE]["action"] == repokit.CREATE
        agents = (root / repokit.AGENTS_FILE).read_text()
        assert "`no git repo` row" in agents
        assert "Merged is not deployed" not in agents
        assert "Deploy only from `main`" not in agents
    assert run(outside)[1]["git_repo"] is False


def test_no_deploy_and_no_settings(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    code, body = run(root, "--no-deploy", "--no-settings")
    assert code == 0
    rows = {row["path"]: row for row in body["files"]}
    assert rows[repokit.PARAMETER_FILE]["why"] == "--no-deploy"
    assert rows[repokit.SETTINGS_FILE]["why"] == "--no-settings"
    assert rows[repokit.GITIGNORE]["action"] == repokit.CREATE
    assert "## Deploy only through fs" not in (root / repokit.AGENTS_FILE).read_text()


# -- files that are there ----------------------------------------------------


def test_files_that_are_there_get_a_block_never_an_overwrite(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    (root / repokit.AGENTS_FILE).write_text("# Our rules\n\nBe kind.\n")
    (root / repokit.IMPORT_FILE).write_text("Our notes.")
    (root / repokit.GITIGNORE).write_text(".venv/\n")
    (root / repokit.GITATTRIBUTES).write_text("* text=auto\n")
    (root / repokit.PARAMETER_FILE).write_text("find_replace: []\n")
    code, body = run(root)
    assert code == 1, "two files are left for the person to read"
    rows = {row["path"]: row for row in body["files"]}
    assert rows[repokit.AGENTS_FILE]["action"] == repokit.APPEND
    agents = (root / repokit.AGENTS_FILE).read_text()
    assert agents.startswith("# Our rules\n\nBe kind.\n\n" + repokit.MD_START)
    assert agents.count("# AGENTS.md") == 0, "no second title"
    assert (root / repokit.IMPORT_FILE).read_text() == (
        f"Our notes.\n{repokit.IMPORT_LINE}\n"
    )
    assert (root / repokit.GITIGNORE).read_text().startswith(".venv/\n\n")
    # A `.gitattributes` of the person's own, and a parameter file: left.
    for path in (repokit.GITATTRIBUTES, repokit.PARAMETER_FILE):
        assert (rows[path]["action"], rows[path]["attention"]) == (repokit.SKIP, True)
    assert (root / repokit.GITATTRIBUTES).read_text() == "* text=auto\n"
    assert (root / repokit.PARAMETER_FILE).read_text() == "find_replace: []\n"


def test_overwrite_replaces_only_the_fs_block(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    run(root, "--client", "acme")
    agents = root / repokit.AGENTS_FILE
    agents.write_text(agents.read_text().replace("Unknown is not healthy", "Old text")
                      + "\nOur own line after the block.\n")  # fmt: skip
    (root / repokit.PARAMETER_FILE).write_text("find_replace: []\n")
    code, body = run(root, "--client", "acme")
    rows = {row["path"]: row for row in body["files"]}
    assert (rows[repokit.AGENTS_FILE]["action"], rows[repokit.AGENTS_FILE]["attention"]
            ) == (repokit.SKIP, True)  # fmt: skip
    assert "Old text" in agents.read_text()
    code, body = run(root, "--client", "acme", "--overwrite")
    assert code == 0
    assert actions(body)[repokit.AGENTS_FILE] == repokit.OVERWRITE
    assert actions(body)[repokit.PARAMETER_FILE] == repokit.OVERWRITE
    text = agents.read_text()
    assert "Old text" not in text and "Unknown is not healthy" in text
    assert text.endswith("\nOur own line after the block.\n")
    assert text.count(repokit.MD_START) == 1


def test_a_symlink_is_never_written_through(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("not ours\n")
    (root / repokit.AGENTS_FILE).symlink_to(elsewhere)
    code, body = run(root, "--overwrite")
    assert code == 1
    row = body["files"][0]
    assert (row["action"], row["attention"]) == (repokit.SKIP, True)
    assert elsewhere.read_text() == "not ours\n"


# -- line endings ------------------------------------------------------------


def test_a_crlf_repo_keeps_crlf_and_gets_no_lf_rule(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo", newline="\r\n", git=True)
    (root / repokit.GITIGNORE).write_bytes(b".venv/\r\n")
    code, body = run(root)
    assert code == 0
    rules = (root / repokit.GITATTRIBUTES).read_text()
    assert "*.tmdl -text" in rules
    assert "eol=" not in rules, "never force an ending on a repo"
    assert "CRLF kept" in {r["path"]: r["why"] for r in body["files"]}[
        repokit.GITATTRIBUTES
    ]
    # The block added to a CRLF file is CRLF too.
    ignore = (root / repokit.GITIGNORE).read_bytes()
    assert b"\n" not in ignore.replace(b"\r\n", b"")
    # The model files are not touched.
    assert b"\r\n" in (root / "Sales.SemanticModel/definition/expressions.tmdl"
                       ).read_bytes()  # fmt: skip


def test_mixed_line_endings_get_no_rule(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    (root / "Sales.pbip").write_bytes(b"{\r\n}\r\n")
    init_git(root)
    code, body = run(root)
    row = {r["path"]: r for r in body["files"]}[repokit.GITATTRIBUTES]
    assert (row["action"], row["attention"]) == (repokit.SKIP, True)
    assert row["why"].startswith("mixed line endings, as the git index holds them")
    assert not (root / repokit.GITATTRIBUTES).exists()


def test_the_files_on_disk_count_when_the_index_holds_none(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    code, body = run(root, "--plan")
    why = {r["path"]: r["why"] for r in body["files"]}[repokit.GITATTRIBUTES]
    assert why == "LF, as the files on disk hold"


# -- the agent settings ------------------------------------------------------


def test_settings_merge_into_a_file_that_is_there(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    settings = root / repokit.SETTINGS_FILE
    settings.parent.mkdir()
    own = {
        "model": "x",
        "permissions": {"allow": ["Bash(ls:*)"], "ask": [repokit.ASK_RULES[0]]},
    }
    settings.write_text(json.dumps(own))
    code, body = run(root)
    assert code == 0
    assert actions(body)[repokit.SETTINGS_FILE] == repokit.MERGE
    merged = json.loads(settings.read_text())
    assert merged["model"] == "x"
    permissions = merged["permissions"]
    assert permissions["allow"][0] == "Bash(ls:*)"
    assert set(repokit.allow_rules(None)) <= set(permissions["allow"])
    assert permissions["ask"] == list(repokit.ASK_RULES), "no rule twice"
    assert permissions["deny"] == list(repokit.DENY_RULES)
    code, body = run(root)
    assert actions(body)[repokit.SETTINGS_FILE] == repokit.SKIP


def test_a_new_kit_allows_reads_of_its_own_client_only(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    code, body = run(root, "--client", "acme")
    assert code == 0
    allow = json.loads((root / repokit.SETTINGS_FILE).read_text())["permissions"][
        "allow"
    ]
    assert allow == list(repokit.allow_rules("acme"))

    def ok(line: str) -> bool:
        return any(matches(rule, line) for rule in allow)

    for line in (
        "fs --json blip acme",
        "fs --json blip acme/Sales",
        "fs --json why acme/prod/Sales",
        "fs --json show acme/prod/Sales",
        "fs --json refresh history acme/Sales",
        "fs --json clients show acme",
        "fs --json selftest",
        "fs --json version",
    ):
        assert ok(line), line
    for line in (
        "fs --json blip",
        "fs --json blip beta",
        "fs --json blip acme2",
        "fs --json blip acme-old/Sales",
        "fs --json why beta/prod/Sales",
        "fs --json clients show beta",
        "fs --json clients list",
        "fs --json selftest --profile beta",
        "fs --json --profile beta blip acme",
        "fs --json logs acme",
    ):
        assert not ok(line), line
    assert asked("fs --json clients list")
    assert asked("fs --json --profile beta blip acme")


def test_each_daily_read_of_the_kit_text_is_allowed(tmp_path: Path) -> None:
    """The kit's own "Every day" reads run with no prompt: the allow rules
    hold each one, with the scope filled in and a flag after it."""
    text = repokit.render_template(client="acme", deploy=True, git=True)
    reads = [
        line.replace("<workspace>", "prod").replace("<name>", "Sales")
        .replace("<model>", "Sales")
        for line in re.findall(r"`(fs --json (?:blip|why|show|clients show)[^`]*)`",
                               text)
    ]  # fmt: skip
    assert len(reads) >= 3, reads
    for line in (*reads, "fs --json blip acme --changed"):
        assert allowed(line), line
        assert not asked(line), line
    # A scope names the client: a `--profile` after it does not change it.
    assert allowed("fs --json why acme/prod/Sales --profile beta")


def test_a_kit_with_no_client_allows_no_client_read(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    run(root)
    allow = json.loads((root / repokit.SETTINGS_FILE).read_text())["permissions"][
        "allow"
    ]
    assert allow == list(repokit.UNSCOPED_ALLOW)
    assert not any(matches(rule, "fs --json blip acme") for rule in allow)


def test_an_older_kit_loses_its_broad_rules_and_keeps_the_persons_own(
    tmp_path: Path,
) -> None:
    root = make_repo(tmp_path / "repo")
    settings = root / repokit.SETTINGS_FILE
    settings.parent.mkdir()
    own = ["Bash(ls:*)", "Bash(fs --json blip acme)"]
    old = {"permissions": {"allow": [*own, *repokit.LEGACY_ALLOW]}}
    settings.write_text(json.dumps(old))
    code, body = run(root, "--client", "acme")
    assert code == 0
    row = {r["path"]: r for r in body["files"]}[repokit.SETTINGS_FILE]
    assert row["action"] == repokit.MERGE
    assert f"removed: {len(repokit.LEGACY_ALLOW)} old allow rule(s)" in row["why"]
    allow = json.loads(settings.read_text())["permissions"]["allow"]
    assert allow[:2] == own
    assert not set(repokit.LEGACY_ALLOW) & set(allow)
    assert set(repokit.allow_rules("acme")) <= set(allow)
    assert len(allow) == len(set(allow)), "no rule twice"
    # Made again: nothing left to change.
    code, body = run(root, "--client", "acme")
    assert actions(body)[repokit.SETTINGS_FILE] == repokit.SKIP


def test_settings_that_are_no_json_object_are_left(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    settings = root / repokit.SETTINGS_FILE
    settings.parent.mkdir()
    for text in ("{not json", "[]", '{"permissions": {"ask": "Bash(x)"}}'):
        settings.write_text(text)
        code, body = run(root, "--overwrite")
        row = {r["path"]: r for r in body["files"]}[repokit.SETTINGS_FILE]
        assert (code, row["action"], row["attention"]) == (1, repokit.SKIP, True)
        assert settings.read_text() == text


def test_the_ask_rules_are_the_ones_agents_md_states() -> None:
    block = re.search(r'"ask": \[\n(.*?)\n    \]', AGENTS, re.DOTALL)
    assert block
    stated = re.findall(r'"([^"]+)"', block[1])
    assert stated == list(repokit.ASK_RULES)
    # Each allow rule still allows its read: no ask rule waits for it.
    for rule in repokit.allow_rules("acme"):
        line = rule.removeprefix("Bash(").removesuffix(")").removesuffix("*")
        line = line.removesuffix(":")
        line += "prod/Sales" if line.endswith("/") else ""
        assert allowed(line), rule
        assert not asked(line), rule
    denied = {re.sub(r"^\w+\(\*\*/|\)$", "", rule) for rule in repokit.DENY_RULES}
    assert denied == {"*.pbip", "*.pbir", ".platform", "diagramLayout.json"}


def matches(rule: str, line: str) -> bool:
    """A `Bash(...)` rule against one command line, as the agent tool states it.

    `:*` at the end is ` *`. A `*` is any text. A ` *` at the end that is the
    rule's only `*` also holds the bare command. An ask rule matches past a
    leading `NAME=value`.
    """
    if not rule.startswith("Bash("):
        return False
    content = rule.removeprefix("Bash(").removesuffix(")")
    if content.endswith(":*"):
        content = content.removesuffix(":*") + " *"
    bare = content.endswith(" *") and content.count("*") == 1
    if bare:
        content = content.removesuffix(" *")
    pattern = ".*".join(re.escape(part) for part in content.split("*"))
    if bare:
        pattern += "( .*)?"
    line = re.sub(r"^(\w+=\S*\s+)+", "", line)
    return re.fullmatch(pattern, line, re.DOTALL) is not None


def asked(line: str) -> bool:
    return any(matches(rule, line) for rule in repokit.ASK_RULES)


def allowed(line: str) -> bool:
    return any(matches(rule, line) for rule in repokit.allow_rules("acme"))


def command_words(tokens: list[str]) -> list[str]:
    """The words `fs` runs as its command, after the real root-option hoist."""
    rest = hoist_root_options(tokens)
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in _ROOT_VALUE_OPTIONS:
            index += 2
        elif token in _ROOT_FLAGS or token == "--" or token.startswith(
            ("--profile=", "-p")
        ):
            index += 1
        else:
            break
    return rest[index:]


def test_every_write_line_waits_with_any_root_option_and_either_name() -> None:
    """The ask list is a contract: a root option or the alias opens no write."""
    single = [
        *([flag] for flag in sorted(_ROOT_FLAGS)),
        *([option, "acme"] for option in sorted(_ROOT_VALUE_OPTIONS)),
        ["--profile=acme"],
        ["-pacme"],
    ]
    before = [
        [],
        *single,
        *(["--json", *form] for form in single),
        *([*form, "--json"] for form in single),
        ["--"],
        ["--json", "--"],
        ["--json", "-p", "acme", "--fresh"],
    ]
    seen = 0
    for name in ("fs", repokit.ALIAS):
        for command in repokit.WRITE_COMMANDS:
            words = command.split()
            spots = [(opts, words) for opts in before]
            if len(words) == 2:
                spots += [([], [words[0], *form, words[1]]) for form in single]
            for opts, middle in spots:
                for tail in ([], ["acme/dev", "--plan"]):
                    tokens = [*opts, *middle, *tail]
                    assert command_words(tokens)[: len(words)] == words, tokens
                    line = shlex.join([name, *tokens])
                    assert asked(line), line
                    assert asked(f"FS_PROFILE=acme {line}"), line
                    assert not allowed(line), line
                    seen += 1
    assert seen > 1000
    # No allow rule lets `fs logs` write a file.
    for line in (
        "fs --json logs acme --export /tmp/x.json",
        "fs --json logs --export /tmp/x.json",
    ):
        assert not allowed(line), line


# -- parameter.yml -----------------------------------------------------------


def test_parameter_yml_from_expressions_tmdl_runs_through_the_real_stage(
    tmp_path: Path,
) -> None:
    root = make_repo(tmp_path / "repo")
    code, body = run(root)
    assert code == 0
    rows = {row["name"]: row for row in body["parameters"]}
    assert {name for name, row in rows.items() if row["entry"]} == {
        "Server", "Sales Db",
    }  # fmt: skip
    assert rows["Limit"]["why"] == "its value is not a text literal"
    assert rows["Env"]["why"] == "its value is not a text literal"
    assert "Helper" not in rows, "not a parameter"
    text = (root / repokit.PARAMETER_FILE).read_text()
    assert "dev-sql.example.invalid" in text
    params = params_core.load_params(root)
    assert params.envs == ("dev",) and len(params.entries) == 2
    assert params_core.check_params(root).leaks == ()
    # A prod deploy refuses until the person fills in prod.
    with pytest.raises(params_core.ParamsError, match="names no value for env 'prod'"):
        params_core.stage_repo(root, "prod", tmp=tmp_path / "s1")
    # Filled in, the stage swaps each parameter on its own line, and only there.
    filled = text.replace('      # prod: ""', '      prod: "PROD-VALUE"', 1)
    filled = filled.replace('      # prod: ""', '      prod: "SalesProd"', 1)
    (root / repokit.PARAMETER_FILE).write_text(filled)
    staged = params_core.stage_repo(root, "prod", tmp=tmp_path / "s2")
    out = (staged.dir / "Sales.SemanticModel/definition/expressions.tmdl").read_text()
    assert 'expression Server = "PROD-VALUE" meta' in out
    assert "expression 'Sales Db' = \"SalesProd\" meta" in out
    assert out.count("PROD-VALUE") == 1 and "dev-sql" not in out
    dev = params_core.stage_repo(root, "dev", tmp=tmp_path / "s3")
    assert (dev.dir / "Sales.SemanticModel/definition/expressions.tmdl").read_text() \
        == EXPRESSIONS  # fmt: skip
    # The repo itself is never changed by a stage.
    assert (root / "Sales.SemanticModel/definition/expressions.tmdl").read_text() \
        == EXPRESSIONS  # fmt: skip


def test_no_parameter_means_no_parameter_yml(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "Sales.Report").mkdir(parents=True)
    code, body = run(root)
    row = {r["path"]: r for r in body["files"]}[repokit.PARAMETER_FILE]
    assert (code, row["action"], row["attention"]) == (0, repokit.SKIP, False)
    assert body["next_command"] == "fs blip"


def test_a_deploy_folder_parameter_file_is_the_one_used(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    (root / ".deploy").mkdir()
    (root / ".deploy" / repokit.PARAMETER_FILE).write_text("find_replace: []\n")
    code, body = run(root, "--overwrite")
    assert actions(body)[f".deploy/{repokit.PARAMETER_FILE}"] == repokit.OVERWRITE
    assert not (root / repokit.PARAMETER_FILE).exists(), "never two files"


# -- the edges ---------------------------------------------------------------


def test_refusals_exit_2_with_the_envelope(tmp_path: Path) -> None:
    code, body = run(tmp_path / "nope")
    assert (code, body["unanswered"]) == (2, ["path"])
    code, body = run(tmp_path, "--client", "Not A Name")
    assert (code, body["unanswered"]) == (2, ["client"])


def test_a_file_that_cannot_be_written_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(tmp_path / "repo")

    def refuse(*_: Any) -> None:
        raise PermissionError("no")

    monkeypatch.setattr(repokit.os, "replace", refuse)
    code, body = run(root)
    assert (code, body["unanswered"]) == (2, ["write"])
    assert repokit.AGENTS_FILE in body["error"]
    assert not list(root.glob(".*.fs-tmp"))


def test_the_printed_form_is_one_line_per_file_and_the_next_command(
    tmp_path: Path,
) -> None:
    root = make_repo(tmp_path / "repo", git=True)
    result = runner.invoke(app, ["repo", "init", "--path", str(root), "--plan"])
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0].startswith("fs · repo init  ·  repo  ·  monitor + deploy  ·  git")
    assert len(lines) == 1 + len(ORDER) + 2
    for line, path in zip(lines[1:7], ORDER, strict=True):
        assert line.startswith("  ✓ create") and path in line
    assert lines[-2] == "plan · nothing written"
    assert lines[-1] == "next  " + shlex.join(
        ["fs", "repo", "init", "--path", str(root)]
    )
    assert "\x1b" not in result.stdout, "no colour off a terminal"


def test_the_kit_text_names_nothing_internal() -> None:
    """The template ships to strangers' repos: no id, host, client or team.
    The word list is private, so the check holds the shapes that leak."""
    for deploy in (True, False):
        for git in (True, False):
            text = repokit.render_template(client=None, deploy=deploy, git=git)
            assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", text)
            assert not re.search(r"https?://|@[\w-]+\.\w", text)
            assert "{client}" not in text and "<!--" not in text
            numbers = re.findall(r"^(\d+)\. ", text, re.MULTILINE)
            assert numbers == [str(n) for n in _runs(numbers)], numbers


def _runs(numbers: list[str]) -> list[int]:
    """The numbers a list of steps should have: 1, 2, … per list."""
    out: list[int] = []
    for number in numbers:
        out.append(1 if number == "1" else out[-1] + 1)
    return out


def _unknown(line: str) -> list[str]:
    words = shlex.split(line)[1:]
    command: Any = ROOT_GROUP
    flags = {opt for param in ROOT_GROUP.params for opt in param.opts}
    bad = []
    for word in words:
        option = word.split("=", 1)[0]
        if option.startswith("-"):
            if option not in flags:
                bad.append(option)
        elif hasattr(command, "commands") and word in command.commands:
            command = command.commands[word]
            flags |= {opt for param in command.params for opt in param.opts}
    # `fs --json` alone is the command list, `fs --agent-info` the contract.
    if command is ROOT_GROUP and words not in (["--json"], ["--agent-info"]):
        bad.append("<no command>")
    return bad


def test_every_fs_line_of_every_day_and_the_kit_is_a_real_command() -> None:
    every_day = AGENTS.split("\n## Every day\n", 1)[1].split("\n## ", 1)[0]
    kit = repokit.render_template(client="acme", deploy=True, git=True)
    for text in (every_day, kit):
        lines = re.findall(r"`(fs [^`]+)`", text)
        assert len(lines) >= 8
        for line in lines:
            clean = re.sub(r"<[^>]+>", "x", line)
            assert _unknown(clean) == [], line
    for words in ("fs --json blip", "fs --json why", "fs --json logs acme --sweep",
                  "--check-params", "--plan-hash", "gateway", "8 refreshes a day",
                  "0 rows", "Merged is not deployed", "workspace name"):  # fmt: skip
        assert words in every_day, words


# -- review round 1: nothing lands outside the repo folder --------------------


@pytest.mark.parametrize(
    "linked",
    [".deploy", repokit.SETTINGS_FILE.split("/")[0], "nested/.deploy"],
)
def test_a_symlinked_folder_never_takes_a_write(tmp_path: Path, linked: str) -> None:
    """`.deploy`, the agent settings folder, and a parent of a nested path:
    a symlink on the way to a file makes it a `skip` with `attention`, even
    with `--overwrite`, and nothing is written outside the repo folder."""
    root = make_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    if linked == "nested/.deploy":
        (root / "nested").symlink_to(outside, target_is_directory=True)
        assert not repokit.contained(root, "nested/.deploy/parameter.yml")
        assert repokit.contained(root, "Sales.SemanticModel/.platform")
        return
    if linked == ".deploy":
        (outside / repokit.PARAMETER_FILE).write_text("find_replace: []\n")
    (root / linked).symlink_to(outside, target_is_directory=True)
    before = {p.name: p.read_bytes() for p in outside.iterdir()}
    code, body = run(root, "--overwrite")
    assert code == 1
    rows = {row["path"]: row for row in body["files"]}
    hit = [row for path, row in rows.items() if path.startswith(linked + "/")]
    assert hit and all(
        (row["action"], row["attention"], row["why"])
        == (repokit.SKIP, True, repokit.OUTSIDE)
        for row in hit
    ), hit
    assert {p.name: p.read_bytes() for p in outside.iterdir()} == before


def test_write_kit_checks_the_path_again(tmp_path: Path) -> None:
    """A folder swapped for a symlink after the plan: the write refuses."""
    root = make_repo(tmp_path / "repo")
    plan = repokit.plan_kit(root, repokit.Options())
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / repokit.SETTINGS_FILE.split("/")[0]).symlink_to(
        outside, target_is_directory=True
    )
    with pytest.raises(repokit.KitError, match="symlink"):
        repokit.write_kit(plan)
    assert list(outside.iterdir()) == []


def test_a_planted_temporary_symlink_is_not_followed(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    for name in (".AGENTS.md.fs-tmp", f".{repokit.AGENTS_FILE}.fs-tmp"):
        if not (root / name).exists():
            (root / name).symlink_to(victim)
    code, _ = run(root)
    assert code == 0
    assert victim.read_text() == "keep\n"
    agents = root / repokit.AGENTS_FILE
    assert agents.is_file() and not agents.is_symlink()
    assert repokit.MD_START in agents.read_text()


def test_settings_with_a_key_twice_are_left(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    settings = root / repokit.SETTINGS_FILE
    settings.parent.mkdir()
    text = '{"permissions": {"allow": []}, "permissions": {"ask": []}}'
    settings.write_text(text)
    code, body = run(root)
    row = {r["path"]: r for r in body["files"]}[repokit.SETTINGS_FILE]
    assert (code, row["action"], row["attention"]) == (1, repokit.SKIP, True)
    assert "twice" in row["why"]
    assert settings.read_text() == text


def test_a_merge_says_it_writes_the_file_again(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    settings = root / repokit.SETTINGS_FILE
    settings.parent.mkdir()
    settings.write_text(
        '{"permissions":{"allow":["Bash(ls:*)"]},"note":"é"}', encoding="utf-8"
    )
    code, body = run(root)
    row = {r["path"]: r for r in body["files"]}[repokit.SETTINGS_FILE]
    assert (code, row["action"]) == (0, repokit.MERGE)
    assert "written again as JSON" in row["why"]
    assert '"note": "é"' in settings.read_text(encoding="utf-8")


def test_the_printed_next_line_is_dim_then_bold(tmp_path: Path) -> None:
    from rich.text import Text

    from fabricsensei.cli import repo as repo_cmd

    root = make_repo(tmp_path / "repo")
    plan = repokit.plan_kit(root, repokit.Options())
    printed: list[Text] = []

    class Out:
        def print(self, value: Text) -> None:
            printed.append(value)

    original = repo_cmd.console
    repo_cmd.console = lambda **_: Out()  # type: ignore[assignment]
    try:
        repo_cmd.print_plan(plan, planned=True, path=None)
    finally:
        repo_cmd.console = original  # type: ignore[assignment]
    tail = printed[-1]
    assert tail.style == "" and [str(s.style) for s in tail.spans] == ["dim", "bold"]


def test_fs_repo_prints_no_client_banner(tmp_path: Path) -> None:
    from fabricsensei.cli import NO_BANNER

    assert "repo" in NO_BANNER


def test_clients_edit_repo_links_a_folder_to_a_client_that_is_there(
    tmp_path: Path, config_home: Path
) -> None:
    import shutil

    from fabricsensei.core.profiles import ProfileStore

    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(
        Path(__file__).parent / "fixtures" / "config" / "profiles.yml",
        config_home / "profiles.yml",
    )
    root = make_repo(tmp_path / "repo")
    result = runner.invoke(app, ["--json", "clients", "edit", "acme", "--repo",
                                 str(root)])  # fmt: skip
    assert result.exit_code == 0, result.output
    store = ProfileStore.load()
    assert store.repo_map[str(root.resolve())] == "acme"
    assert store.profile_for_path(root / "Sales.SemanticModel").name == "acme"
    shown = json.loads(runner.invoke(app, ["--json", "clients", "show", "acme"]).stdout)
    assert str(root.resolve()) in shown["linked_repos"]
    for line in (
        ["--json", "clients", "edit", "acme", "--repo", str(tmp_path / "nope")],
        ["--json", "clients", "edit", "--repo", str(root)],
    ):
        refused = runner.invoke(app, line)
        assert refused.exit_code == 2, line
    # The link is a change of `fs clients edit`: the ask rule holds it.
    assert "Bash(fs --json clients edit:*)" in repokit.ASK_RULES


# -- review round 2 -----------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps no POSIX mode bits")
def test_a_file_keeps_its_mode_and_a_new_one_follows_the_umask(
    tmp_path: Path,
) -> None:
    import os
    import stat as stat_mod

    root = make_repo(tmp_path / "repo")
    agents = root / repokit.AGENTS_FILE
    agents.write_text("# Ours\n")
    agents.chmod(0o644)
    umask = os.umask(0o022)
    try:
        code, _ = run(root)
    finally:
        os.umask(umask)
    assert code == 0
    assert stat_mod.S_IMODE(agents.stat().st_mode) == 0o644
    new = root / repokit.IMPORT_FILE
    assert stat_mod.S_IMODE(new.stat().st_mode) == 0o666 & ~0o022


def test_left_rows_are_said_and_never_called_current(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    run(root)
    (root / repokit.PARAMETER_FILE).write_text("find_replace: []\n")
    result = runner.invoke(app, ["repo", "init", "--path", str(root)])
    assert result.exit_code == 1
    lines = result.stdout.splitlines()
    assert lines[-2] == "1 file(s) left for you to read"
    assert "every file is current" not in result.stdout


def test_a_plan_says_the_files_it_would_leave(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    clean = runner.invoke(app, ["repo", "init", "--path", str(root), "--plan"])
    assert clean.exit_code == 0
    assert clean.stdout.splitlines()[-2] == "plan · nothing written"
    run(root)
    (root / repokit.PARAMETER_FILE).write_text("find_replace: []\n")
    before = snapshot(root)
    result = runner.invoke(app, ["repo", "init", "--path", str(root), "--plan"])
    assert result.exit_code == 1
    lines = result.stdout.splitlines()
    assert lines[-2] == "plan · nothing written · 1 file(s) left for you to read"
    assert snapshot(root) == before


def test_a_failed_write_names_the_files_written_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    root = make_repo(tmp_path / "repo")
    real = os.replace
    calls: list[int] = []

    def second_fails(source: Any, target: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise PermissionError("no")
        real(source, target)

    monkeypatch.setattr(repokit.os, "replace", second_fails)
    code, body = run(root)
    assert (code, body["unanswered"]) == (2, ["write"])
    assert body["error"].startswith(f"{repokit.IMPORT_FILE} could not be written")
    assert body["error"].endswith(f"written before it: {repokit.AGENTS_FILE}")
    assert (root / repokit.AGENTS_FILE).is_file()


def test_clients_edit_repo_answers_linked_repos_and_says_a_move(
    tmp_path: Path, config_home: Path
) -> None:
    import shutil

    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(
        Path(__file__).parent / "fixtures" / "config" / "profiles.yml",
        config_home / "profiles.yml",
    )
    from fabricsensei.core.profiles import ProfileStore

    other = next(name for name in ProfileStore.load().profiles if name != "acme")
    root = make_repo(tmp_path / "repo")
    first = runner.invoke(app, ["--json", "clients", "edit", other, "--repo",
                                str(root)])  # fmt: skip
    assert first.exit_code == 0, first.output
    moved = runner.invoke(app, ["--json", "clients", "edit", "acme", "--repo",
                                str(root)])  # fmt: skip
    assert moved.exit_code == 0, moved.output
    body = json.loads(moved.stdout)
    assert str(root.resolve()) in body["linked_repos"]
    assert f"was linked to {other}: it now links to acme" in moved.stderr
    assert ProfileStore.load().repo_map[str(root.resolve())] == "acme"


def test_a_secret_named_parameter_is_never_copied(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    tmdl = root / "Sales.SemanticModel" / "definition" / "expressions.tmdl"
    tmdl.write_text(
        EXPRESSIONS + "\n" + 'expression ApiKey = "fake-value-not-real" meta '
        '[IsParameterQuery=true, Type="Text"]\n',
        encoding="utf-8",
    )
    code, body = run(root)
    rows = {row["name"]: row for row in body["parameters"]}
    assert rows["ApiKey"]["entry"] is False
    assert "secret" in rows["ApiKey"]["why"]
    written = (root / repokit.PARAMETER_FILE).read_text()
    assert "fake-value-not-real" not in written and "ApiKey" not in written


def test_a_line_break_in_a_name_stays_on_its_comment_line() -> None:
    entry = repokit.Parameter(
        "Sales\n  - find_value: x", "Server", "a/expressions.tmdl", True, "ok",
        find="f", value="v",
    )
    text = repokit.parameter_yaml((entry,))
    assert sum(line.startswith("  - find_value:") for line in text.splitlines()) == 1
    assert yaml.safe_load(text)["find_replace"][0]["item_name"] == entry.model


def test_a_linked_definition_folder_is_not_read(tmp_path: Path) -> None:
    """`fs repo init` reads `expressions.tmdl` only inside the repo."""
    root = make_repo(tmp_path / "repo")
    model = root / "Sales.SemanticModel"
    outside = tmp_path / "elsewhere"
    (model / "definition").rename(outside)
    try:
        (model / "definition").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this OS made no symlink")
    code, body = run(root)
    assert body["parameters"] == []


def test_the_client_must_be_a_client_of_this_machine(tmp_path: Path) -> None:
    root = make_repo(tmp_path / "repo")
    code, body = run(root, "--client", "nobody")
    assert code == 2
    assert "run `fs connect` first" in body["error"]
    assert not (root / repokit.AGENTS_FILE).exists()


def test_a_folder_of_another_client_is_refused(tmp_path: Path) -> None:
    from fabricsensei.core.profiles import Profile

    root = make_repo(tmp_path / "repo")
    store = ProfileStore.load()
    store.add(
        Profile(
            name="beta",
            tenant_id="99999999-8888-7777-6666-555555555555",
            client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            microsoft_account="other@example.invalid",
        )
    )
    store.link_repo(root, "beta")
    store.save()
    code, body = run(root, "--client", "acme")
    assert code == 2
    assert "linked to client beta" in body["error"]
    assert not (root / repokit.AGENTS_FILE).exists()
