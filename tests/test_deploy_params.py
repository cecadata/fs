"""Parameter profiles and the datasource guard (#81).

Pure core: the swaps run on a staged copy, the repo is never written, the repo
guard finds a value of another env with `file:line`, and a model with a dynamic
data source is a finding. No test here reads a tenant (`no_socket`).
"""

from __future__ import annotations

import base64
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import materialize_pbip
from fabricsensei.cli import app
from fabricsensei.core.deploy import datasource, params
from fabricsensei.core.deploy.params import Item, Leak, ParamsError, Replace
from fabricsensei.core.profiles import Profile, ProfileError, ProfileStore

runner = CliRunner()

FIXTURES = Path(__file__).parent / "fixtures"
DEPLOY = FIXTURES / "deploy"
FIXTURE_CONFIG = FIXTURES / "config" / "profiles.yml"


def fake_id(letter: str) -> str:
    """A fictional id of one repeated letter, as the fixtures hold."""
    return "-".join(letter * size for size in (8, 4, 4, 4, 12))


DEV_WS, PROD_WS = fake_id("a"), fake_id("b")
DEV_LH, PROD_LH = fake_id("c"), fake_id("d")
DEV_CONN, PROD_CONN = fake_id("e"), fake_id("f")
NOTEBOOK_LOGICAL_ID = "00000000-0000-0000-0000-0000000000a3"
NOTEBOOK = "Load Sales.Notebook/notebook-content.py"

DEV_ID = "00000000-0000-0000-0000-0000000000d0"
PROD_ID = "00000000-0000-0000-0000-0000000000p0"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return materialize_pbip(DEPLOY / "repo_dev", tmp_path / "repo")


def snapshot(root: Path) -> dict[str, bytes]:
    """Every file of a tree, by relative path, with its bytes."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def client(**changes: object) -> Profile:
    """`acme` with `dev` and `prod` linked, `dev` marked dev, deploy envs set."""
    fields: dict = {
        "name": "acme",
        "tenant_id": "11111111-2222-3333-4444-555555555555",
        "client_id": "c",
        "microsoft_account": "operator@example.invalid",
        "workspace_map": {"dev": DEV_ID, "prod": PROD_ID},
        "stage": {DEV_ID: "dev"},
        "deploy": {"dev": DEV_ID, "prod": PROD_ID},
    }
    fields.update(changes)
    return Profile(**fields)


def write_params(root: Path, text: str) -> None:
    (root / "parameter.yml").write_text(text, encoding="utf-8")


# -- the stage -----------------------------------------------------------


def test_a_stage_never_writes_a_repo_file(repo: Path, tmp_path: Path) -> None:
    """Every repo file holds the same bytes after a stage, and no file is
    added or removed, for the repo's own env and for another."""
    before = snapshot(repo)
    for env in ("prod", "dev"):
        params.stage(repo, env, tmp=tmp_path / f"stage-{env}")
        assert snapshot(repo) == before, env


def test_a_stage_makes_the_swaps_of_the_env(repo: Path, tmp_path: Path) -> None:
    """Notebook and pipeline workspace and connection ids swap like the
    model's server and database. Filters keep each swap to its files."""
    staged = params.stage_repo(repo, "prod", tmp=tmp_path / "t")
    pipeline = "Daily Load.DataPipeline/pipeline-content.json"
    model = "Sales.SemanticModel/definition/expressions.tmdl"
    rows = [
        # (staged file, holds, holds no more)
        (NOTEBOOK, [PROD_WS, PROD_LH], [DEV_WS, DEV_LH]),
        (pipeline, [PROD_WS, PROD_CONN], [DEV_WS, DEV_CONN]),
        (model, ['expression Server = "prod-sql.example.invalid"', '"SalesProd"'],
         ["dev-sql.example.invalid", "SalesDev"]),
        # The partition names the parameters, not the values: nothing to swap.
        ("Sales.SemanticModel/definition/tables/Sales.tmdl",
         ["Sql.Database(Server, Database)"], []),
    ]  # fmt: skip
    for file, holds, gone in rows:
        text = (staged.dir / file).read_text(encoding="utf-8")
        for value in holds:
            assert value in text, (file, value)
        for value in gone:
            assert value not in text, (file, value)
    assert not (staged.dir / "README.md").exists(), "not an item folder"
    assert not (staged.dir / "parameter.yml").exists()
    assert {(swap.file, swap.entry) for swap in staged.swaps} == {
        (NOTEBOOK, 1), (pipeline, 1), (NOTEBOOK, 2), (pipeline, 3),
        (model, 4), (model, 5),
    }  # fmt: skip
    assert staged.unused == ()
    assert [item.type for item in staged.items] == [
        "DataPipeline", "Notebook", "SemanticModel",
    ]  # fmt: skip


def test_dynamic_values_and_unused_entries(repo: Path, tmp_path: Path) -> None:
    """`$workspace.$id` is the deploy env's workspace. An entry the repo no
    longer holds is `unused`. `$items` and `$sqlendpointid` wait for #79."""
    write_params(
        repo,
        "find_replace:\n"
        f'  - find_value: "{DEV_WS}"\n'
        '    replace_value: {prod: "$workspace.$id"}\n'
        "    item_type: Notebook\n"
        '  - find_value: "gone-from-the-repo"\n'
        "    replace_value: {prod: x}\n",
    )
    staged = params.stage_repo(repo, "prod", tmp=tmp_path / "a", profile=client())
    text = (staged.dir / NOTEBOOK).read_text(encoding="utf-8")
    assert PROD_ID in text and DEV_WS not in text
    assert staged.unused == (2,)
    rows = [
        # (value, profile, message part)
        ("$workspace.$id", None, "needs the client's deploy env 'prod'"),
        ("$workspace.$id", client(deploy={}), "has no deploy env 'prod'"),
        ("$items.Lakehouse.Sales_LH.$id", client(), "resolved by fs deploy --plan"),
        ("$sqlendpointid", client(), "resolved by fs deploy --plan"),
        ("$enviroment", client(), "an unknown dynamic value"),
    ]
    for number, (value, profile, part) in enumerate(rows):
        write_params(
            repo,
            "find_replace:\n  - find_value: a\n"
            f'    replace_value: {{prod: "{value}"}}\n',
        )
        with pytest.raises(ParamsError) as caught:
            params.stage(repo, "prod", tmp=tmp_path / f"r{number}", profile=profile)
        assert part in str(caught.value), value


def test_logical_ids_and_platform_files_stay(repo: Path, tmp_path: Path) -> None:
    """`.platform` holds the logical id the deploy binds by: no swap touches
    it, even an entry whose find value is in it. A pipeline keeps the logical
    id of the notebook it runs."""
    write_params(
        repo,
        "find_replace:\n"
        f"  - find_value: \"{NOTEBOOK_LOGICAL_ID}\"\n"
        "    replace_value: {prod: \"" + "9" * 8 + "\"}\n",
    )
    staged = params.stage(repo, "prod", tmp=tmp_path / "t")
    folders = ("Load Sales.Notebook", "Daily Load.DataPipeline", "Sales.SemanticModel")
    for folder in folders:
        assert (staged / folder / ".platform").read_bytes() == (
            repo / folder / ".platform"
        ).read_bytes(), folder
    # The one other file that holds the id swaps: the entry is applied.
    pipeline = (staged / "Daily Load.DataPipeline/pipeline-content.json").read_text()
    assert NOTEBOOK_LOGICAL_ID not in pipeline


def _link_file(repo: Path) -> None:
    (repo / "Load Sales.Notebook" / "linked.py").symlink_to(repo / "README.md")


def _link_item(repo: Path) -> None:
    outside = repo.parent / "outside.Notebook"
    outside.mkdir(exist_ok=True)
    (repo / "Linked.Notebook").symlink_to(outside)


def _link_params(repo: Path) -> None:
    real = repo.parent / "real-parameter.yml"
    real.write_text((repo / "parameter.yml").read_text())
    (repo / "parameter.yml").unlink()
    (repo / "parameter.yml").symlink_to(real)


def _two_files(repo: Path) -> None:
    (repo / ".deploy").mkdir()
    (repo / ".deploy" / "parameter.yml").write_text("find_replace: []\n")


def _other_key(repo: Path) -> None:
    write_params(repo, "key_value_replace: []\n")


def _big_file(repo: Path) -> None:
    big = repo / "Load Sales.Notebook" / "big.py"
    big.write_bytes(b"#" * (params.MAX_TEXT_BYTES + 1))


def test_a_stage_refuses_what_it_cannot_copy_safely(tmp_path: Path) -> None:
    """Each row on a fresh repo: the stage refuses, and the repo is unchanged."""
    rows: list[tuple[Callable[[Path], None] | None, str, str]] = [
        # (setup, env, message part)
        (None, "test", "names no value for env 'test'"),
        (_link_file, "prod", "is a symlink"),
        (_link_item, "prod", "is a symlinked item folder"),
        (_link_params, "prod", "is a symlink or not a file"),
        (_two_files, "prod", "both parameter.yml and .deploy/parameter.yml"),
        (_other_key, "prod", "uses 'key_value_replace'"),
        (_big_file, "prod", "larger than 8 MB"),
    ]
    for number, (setup, env, part) in enumerate(rows):
        root = materialize_pbip(DEPLOY / "repo_dev", tmp_path / f"repo{number}")
        if setup:
            setup(root)
        before = snapshot(root)
        with pytest.raises(ParamsError) as caught:
            params.stage(root, env, tmp=tmp_path / f"t{number}")
        assert part in str(caught.value), (setup, env)
        assert snapshot(root) == before, setup
    # A used tmp, and a tmp inside the repo.
    root = materialize_pbip(DEPLOY / "repo_dev", tmp_path / "again")
    (tmp_path / "used" / "stage").mkdir(parents=True)
    for tmp, part in [(tmp_path / "used", "exists"),
                      (root / "stage-here", "inside the repo")]:  # fmt: skip
        with pytest.raises(ParamsError) as caught:
            params.stage(root, "prod", tmp=tmp)
        assert part in str(caught.value), tmp
    assert not (root / "stage-here").exists()


def test_a_tmp_inside_the_repo_is_found_by_identity(repo: Path) -> None:
    """On a case-insensitive volume `REPO/t` is inside `repo`. A path-text
    check misses it; the stage would land in the repo."""
    changed = repo.parent / repo.name.upper()
    same = changed.exists() and os.path.samefile(changed, repo)
    tmp = changed / "t"
    if same:
        with pytest.raises(ParamsError, match="inside the repo"):
            params.stage(repo, "prod", tmp=tmp)
        assert not (repo / "t").exists()
    else:
        assert params.stage(repo, "prod", tmp=tmp).is_dir()


# -- the file --------------------------------------------------------------


def test_parameter_yml_refuses_what_fs_cannot_read() -> None:
    """A file fs cannot read safely is refused, and the message never quotes
    a replace value."""
    secret = "Server=prod.example.invalid;Password=x"
    entry = (
        'find_replace:\n  - find_value: "a"\n'
        f'    replace_value: {{prod: "{secret}"}}\n'
    )
    head = "find_replace:\n  - find_value: a\n"
    rows = [
        ("find_replace: {}\n", "must be a list"),
        ("find_replace:\n  - replace_value: {prod: b}\n", "find_value must be"),
        (head + "    replace_value: b\n", "must map an env"),
        (head + "    replace_value: {prod: b}\n    item_typ: Notebook\n",
         "unknown key 'item_typ'"),
        ("find_replace:\n  - find_value: '('\n    replace_value: {prod: b}\n"
         "    is_regex: 'true'\n", "not a valid regex"),
        ("find_replace:\n  - find_value: '(a+)+$'\n    replace_value: {prod: b}\n"
         "    is_regex: 'true'\n", "regex too costly"),
        (head + "    replace_value: {prod: b}\n    is_regex: maybe\n",
         "is_regex must be"),
        (head + "    replace_value: {prod: [b]}\n", "is not a string"),
        (head + f'    replace_value: {{prod: b, PROD: "{secret}"}}\n',
         "differ only in case"),
        ("find_replace: [\n", "not valid YAML"),
        ("x: &big [1]\nfind_replace: []\n", "anchor or alias"),
        ("find_replace: []\n#" + "x" * params.MAX_PARAMETER_BYTES, "larger than 1 MB"),
        (entry + "  - find_value: b\n    replace_value: {prod: c}\n    item_name: 3\n",
         "entry 2: item_name"),
    ]  # fmt: skip
    for text, part in rows:
        with pytest.raises(ParamsError) as caught:
            params.parse_params(text)
        assert part in str(caught.value), text[:80]
        assert secret not in str(caught.value)
    assert params.parse_params("").entries == ()
    parsed = params.parse_params(entry)
    assert parsed.entries[0].value_for("PROD") == secret
    assert parsed.envs == ("prod",)
    # Read here, refused by a stage: other keys and the values #79 resolves.
    later = params.parse_params(
        "spark_pool: []\n" + head + "    replace_value: {prod: $items.Notebook.x.$id}\n"
    )
    assert later.other_keys == ("spark_pool",)


def test_a_nested_quantifier_is_too_costly() -> None:
    rows = [
        ("(a+)+", True), ("(a*)*", True), (r"(\d+)*", True), ("((ab)+)+", True),
        ("(a{2,})+", True), ("(a+)", False), ("([+*])+", False),
        ('Server = "([^"]+)"', False), ("(ab){2,}", False), ("(?:x|y)+", False),
    ]  # fmt: skip
    for pattern, costly in rows:
        assert params.too_costly(pattern) is costly, pattern


def test_filters_pick_the_files_an_entry_swaps() -> None:
    notebook = Item(name="Load Sales", type="Notebook", folder="Load Sales.Notebook")
    model = Item(name="Sales", type="SemanticModel", folder="Sales.SemanticModel")
    path = "Load Sales.Notebook/notebook-content.py"
    deep = "Sales.SemanticModel/definition/tables/x.tmdl"
    rows = [
        # (filters, item, path, applies)
        ({}, notebook, path, True),
        ({"item_types": ("notebook",)}, notebook, path, True),
        ({"item_types": ("Report", "DataPipeline")}, notebook, path, False),
        ({"item_names": ("Load Sales",)}, notebook, path, True),
        ({"item_names": ("Load sales",)}, notebook, path, False),
        ({"file_paths": ("Load Sales.Notebook/*.py",)}, notebook, path, True),
        ({"file_paths": ("*.json",)}, notebook, path, False),
        ({"item_types": ("Notebook",), "item_names": ("Other",)}, notebook, path,
         False),
        # `*` stays in one folder, `**` crosses.
        ({"file_paths": ("Sales.SemanticModel/definition/*.tmdl",)}, model, deep,
         False),
        ({"file_paths": ("Sales.SemanticModel/**/*.tmdl",)}, model, deep, True),
        ({"file_paths": ("**/x.tmdl",)}, model, deep, True),
        ({"file_paths": ("*.tmdl",)}, model, deep, False),
    ]  # fmt: skip
    for filters, item, file, applies in rows:
        entry = Replace(number=1, find="x", values={"prod": "y"}, **filters)
        assert entry.applies_to(item, file) is applies, (filters, file)
    leading = params.parse_params(
        "find_replace:\n  - find_value: a\n    replace_value: {prod: b}\n"
        "    file_path: ['/x/y.py', './z/*.json', 'w\\v.tmdl']\n"
    )
    assert leading.entries[0].file_paths == ("x/y.py", "z/*.json", "w/v.tmdl")


def test_a_regex_entry_replaces_its_first_group() -> None:
    rows = [
        # (find, is_regex, text, out, count)
        ('Server = "([^"]+)"', True, 'Server = "dev"; Server = "dev2"',
         'Server = "P"; Server = "P"', 2),
        ("dev-[0-9]+", True, "a dev-12 b", "a P b", 1),
        ("dev.", False, "dev. devX", "P devX", 1),
        ("none", False, "dev", "dev", 0),
    ]  # fmt: skip
    for find, is_regex, text, out, count in rows:
        entry = Replace(number=1, find=find, values={"prod": "P"}, is_regex=is_regex)
        assert entry.apply(text, "P") == (out, count), find


# -- the repo guard --------------------------------------------------------


def test_the_guard_finds_a_prod_literal_by_file_and_line(tmp_path: Path) -> None:
    leaked = materialize_pbip(DEPLOY / "repo_leaked", tmp_path / "leaked")
    clean = materialize_pbip(DEPLOY / "repo_dev", tmp_path / "clean")
    found = params.check_repo_dev_literal(leaked, params.load_params(leaked))
    assert found == [Leak(NOTEBOOK, 5, "prod", 1)]
    assert found[0].text == (
        f"{NOTEBOOK}:5: holds the prod value of parameter.yml entry 1"
    )
    assert PROD_WS not in found[0].text
    assert params.check_repo_dev_literal(clean, params.load_params(clean)) == []

    escaped = "\\u0062" + PROD_WS[1:]
    joined = f'"{PROD_WS[:13]}" & "{PROD_WS[13:]}"'
    rows: list[tuple[str, bytes, bool]] = [
        # (file, bytes, a finding)
        ("notes.md", f"see {PROD_WS}\n".encode(), False),  # not an item folder
        (NOTEBOOK, f"see {PROD_WS}\n".encode(), True),
        (NOTEBOOK, f"see {PROD_WS.upper()}\n".encode(), True),
        (NOTEBOOK, f"see {PROD_WS}\n".encode("utf-16"), True),
        (NOTEBOOK, f'{{"ws": "{escaped}"}}\n'.encode(), True),
        (NOTEBOOK, f"see x{PROD_WS}x and {PROD_WS}-2\n".encode(), False),
        (NOTEBOOK, f"{joined}\n".encode(), False),  # the documented limit
        (NOTEBOOK, b"\x00\x01" + PROD_WS.encode(), False),  # binary
    ]
    for number, (file, data, finding) in enumerate(rows):
        root = materialize_pbip(DEPLOY / "repo_leaked", tmp_path / f"row{number}")
        (root / NOTEBOOK).write_text("clean\n")
        (root / file).write_bytes(data)
        got = params.check_repo_dev_literal(root, params.load_params(root))
        assert bool(got) is finding, (file, data[:40])
    # Another env's value equal to the find value is the dev value: no leak.
    same = params.parse_params(
        f'find_replace:\n  - find_value: "{PROD_WS}"\n'
        f'    replace_value: {{prod: "{PROD_WS}"}}\n'
    )
    assert params.check_repo_dev_literal(leaked, same) == []
    # `.deploy/parameter.yml`, with a key a stage refuses, is still read.
    text = (leaked / "parameter.yml").read_text()
    (leaked / "parameter.yml").unlink()
    (leaked / ".deploy").mkdir()
    (leaked / ".deploy" / "parameter.yml").write_text("spark_pool: []\n" + text)
    assert params.check_params(leaked).leaks == (Leak(NOTEBOOK, 5, "prod", 1),)


def test_check_params_exits_2_on_a_leak(tmp_path: Path, config_home: Path) -> None:
    """`fs deploy --check-params` for a pre-commit hook: local only."""
    leaked = materialize_pbip(DEPLOY / "repo_leaked", tmp_path / "leaked")
    clean = materialize_pbip(DEPLOY / "repo_dev", tmp_path / "clean")
    bare = tmp_path / "bare"
    bare.mkdir()
    broken = tmp_path / "broken"
    broken.mkdir()
    write_params(
        broken,
        "find_replace:\n  - find_value: a\n    replace_value: {prod: b, PROD: c}\n",
    )
    rows = [
        # (args, exit, unanswered, findings)
        (["--check-params", "--path", str(clean)], 0, None, 0),
        (["--check-params", "--path", str(leaked)], 2, "prod-literal", 1),
        (["--check-params", "--path", str(bare)], 0, None, 0),
        (["--check-params", "--path", str(broken)], 2, "params", None),
        (["--check-params", "--path", str(tmp_path / "nope")], 2, "path", None),
        # A scope is not read: the check needs no client and no tenant.
        (["nobody/dev", "--check-params", "--path", str(leaked)], 2,
         "prod-literal", 1),
        # The repo is always dev: there is no `--env`.
        (["--check-params", "--env", "prod"], 2, "usage", None),
        # With neither mode: the plan of #79 asks for `--plan`.
        ([], 2, "command", None),
        (["--plan"], 2, "scope", None),
    ]  # fmt: skip
    for args, code, reason, findings in rows:
        result = runner.invoke(app, ["--json", "deploy", *args])
        assert result.exit_code == code, (args, result.output)
        body = json.loads(result.stdout)
        if reason:
            assert body["unanswered"] == [reason], args
        if findings is not None:
            assert len(body["findings"]) == findings, args
            assert body["env"] == "dev", args
    printed = runner.invoke(app, ["deploy", "--check-params", "--path", str(leaked)])
    assert printed.exit_code == 2
    assert "notebook-content.py:5: holds the prod value" in printed.stderr
    assert PROD_WS not in printed.output + printed.stderr


# -- the datasource-static check -------------------------------------------


def tmdl_model(source: str, parameters: str = "") -> dict[str, str]:
    """One table whose M partition is `source`, and its expressions."""
    table = (
        "table T\n\tpartition T = m\n\t\tmode: import\n\t\tsource =\n"
        + "".join(f"\t\t\t\t{line}\n" for line in source.splitlines())
        + "\n\tcolumn A\n\t\tsourceColumn: A\n"
    )
    return {
        "definition/tables/T.tmdl": table,
        "definition/expressions.tmdl": parameters,
    }


PARAM = ' meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]'


def test_a_datasource_is_static_only_by_literal_or_literal_parameter() -> None:
    params_ok = f'expression S = "sql.example.invalid"{PARAM}\n' + (
        f'expression D = "Sales"{PARAM}\n'
    )
    params_computed = f'expression S = "sql" & ".example.invalid"{PARAM}\n'
    # The meta record is in a comment: S is no parameter.
    params_commented = 'expression S = "a" & X /* meta [IsParameterQuery=true] */\n'
    call = "let\n    Source = {}\nin\n    Source"
    rows = [
        # (source, parameters, findings as (connector, argument, reason))
        (call.format('Sql.Database("sql.example.invalid", "Sales")'), "", []),
        (call.format("Sql.Database(S, D)"), params_ok, []),
        (call.format('Sql.Database(#"S", "Sales", [Query="select 1, 2"])'),
         params_ok, []),
        (call.format('Sql.Database("a" & "b", "Sales")'), "",
         [("Sql.Database", 1, "a computed value")]),
        (call.format("Sql.Database(S, Db)"), params_ok,
         [("Sql.Database", 2, "not a model parameter")]),
        (call.format('Sql.Database(S, "Sales")'), params_computed,
         [("Sql.Database", 1, "a parameter with a computed value")]),
        (call.format('Sql.Database(S, "Sales")'), params_commented,
         [("Sql.Database", 1, "not a model parameter")]),
        (call.format('Web.Contents(Text.Combine({"https://a", "b"}))'), "",
         [("Web.Contents", 1, "a computed value")]),
        (call.format('Snowflake.Databases("acct.example.invalid", W)'), "",
         [("Snowflake.Databases", 2, "not a model parameter")]),
        (call.format("Excel.Workbook(Binary.Buffer(x))"), "", []),
        # A comma inside a string literal is not an argument break.
        (call.format('Sql.Database("a,b", "c""d")'), "", []),
        # Fabric and SAP sources. `null` and a record of literals are static.
        (call.format("Lakehouse.Contents(null)"), "", []),
        (call.format("Lakehouse.Contents([HierarchicalNavigation=true])"), "", []),
        (call.format("Fabric.Warehouse([])"), "", []),
        (call.format("SapHana.Database(Host)"), "",
         [("SapHana.Database", 1, "not a model parameter")]),
        # Fail closed: M built at refresh time.
        (call.format('Value.NativeQuery(Sql.Database("a", "b"), "select 1")'), "",
         []),
        (call.format('Value.NativeQuery(Sql.Database("a", "b"), Q)'), "",
         [("Value.NativeQuery", 2, "not a model parameter")]),
        (call.format('Expression.Evaluate("Sql.Database(x, y)", #shared)'), "",
         [("Expression.Evaluate", 0, "evaluates M text"),
          ("#shared", 0, "reads the whole environment")]),
        (call.format('Record.Field(#shared, "Sql.Database")("a", "b")'), "",
         [("#shared", 0, "reads the whole environment")]),
        # Comments and strings hold no call.
        ('// Sql.Database("a" & "b", "c")\n/* Web.Contents(u) */\n'
         + call.format('Sql.Database("x", "y")'), "", []),
        # A meta record in a partition does not make it a parameter.
        (call.format('Sql.Database("a" & "b", "c") meta [IsParameterQuery=true]'),
         "", [("Sql.Database", 1, "a computed value")]),
    ]  # fmt: skip
    for source, parameters, want in rows:
        got = datasource.check_datasource_static(tmdl_model(source, parameters))
        assert [(f.connector, f.argument, f.reason) for f in got] == want, source
        assert all(f.owner == "partition T/T" for f in got), source
    evaluated = datasource.check_datasource_static(
        tmdl_model(call.format('Expression.Evaluate("1")'))
    )
    assert evaluated[0].text == (
        "definition/tables/T.tmdl: partition T/T uses Expression.Evaluate "
        "(evaluates M text)"
    )


def test_a_dynamic_model_fails_loudly_local_and_published(tmp_path: Path) -> None:
    """The preflight reads the folder (#79), the verify reads the published
    definition (#80). Both find the same three dynamic arguments."""
    model = materialize_pbip(DEPLOY / "model_dynamic", tmp_path / "m")
    folder = model / "Orders.SemanticModel"
    local = datasource.check_datasource_static(datasource.parts_from_folder(folder))
    want = [
        ("partition Orders/Orders", "Sql.Database", 1, "a computed value"),
        ("partition Orders/Orders", "Sql.Database", 2,
         "a parameter with a computed value"),
        ("partition Rates/Rates", "Web.Contents", 1, "not a model parameter"),
    ]  # fmt: skip
    assert [(f.owner, f.connector, f.argument, f.reason) for f in local] == want
    assert local[0].text == (
        "definition/tables/Orders.tmdl: partition Orders/Orders calls "
        "Sql.Database with a dynamic server (a computed value)"
    )
    published = [
        {"path": path, "payload": base64.b64encode(text.encode()).decode(),
         "payloadType": "InlineBase64"}
        for path, text in datasource.parts_from_folder(folder).items()
    ]  # fmt: skip
    published.append({"path": "definition.pbism", "payload": "e30="})
    remote = datasource.parts_from_definition(published)
    assert datasource.check_datasource_static(remote) == local
    # TMSL: the same rule on a `model.bim`.
    bim = {"model": {
        "expressions": [{"name": "S", "kind": "m",
                         "expression": ['"sql" & "x"' + PARAM]}],
        "tables": [{"name": "T", "partitions": [{"name": "P", "source": {
            "type": "m", "expression": ["let", "  s = Sql.Database(S, \"D\")",
                                        "in", "  s"]}}]}],
    }}  # fmt: skip
    found = datasource.check_datasource_static({"model.bim": json.dumps(bim)})
    assert [(f.owner, f.argument) for f in found] == [("partition T/P", 1)]
    # The dev-literal sample model is static.
    clean = materialize_pbip(DEPLOY / "repo_dev", tmp_path / "clean")
    parts = datasource.parts_from_folder(clean / "Sales.SemanticModel")
    assert datasource.check_datasource_static(parts) == []


# -- the profile -----------------------------------------------------------


def test_a_deploy_env_names_a_linked_workspace_of_its_stage() -> None:
    profile = client(deploy={"dev": DEV_ID, "prod": PROD_ID, "uat": PROD_ID,
                             "test": "gone-id"})  # fmt: skip
    assert profile.deploy_target("prod") == ("prod", PROD_ID)
    assert profile.deploy_target("dev") == ("dev", DEV_ID)
    # Not a stage word: no stage rule.
    assert profile.deploy_target("uat") == ("prod", PROD_ID)
    rows = [
        (profile, "prd", "has no deploy env 'prd' (set: dev, prod, test, uat)"),
        (profile, "test", "no longer linked"),
        # A relink to another workspace drops the env.
        (client(workspace_map={"dev": DEV_ID, "prod": fake_id("9")}), "prod",
         "no longer linked"),
        # `dev` points at a workspace marked prod.
        (client(deploy={"dev": PROD_ID}), "dev", "which is marked prod"),
        (client(stage={}), "dev", "which is marked prod"),
    ]  # fmt: skip
    for who, env, part in rows:
        with pytest.raises(ProfileError) as caught:
            who.deploy_target(env)
        assert part in str(caught.value), (env, part)
    bad = client(deploy={"Prod": PROD_ID})
    with pytest.raises(ProfileError):
        bad.validate()
    assert Profile.from_dict(
        {**bad.to_dict(), "deploy": {"prod": PROD_ID}}
    ).deploy == {"prod": PROD_ID}


def test_clients_edit_sets_a_deploy_env_and_reads_no_tenant(config_home: Path) -> None:
    """Linked workspaces only, saved by id. The fixture has no fake tenant,
    so a read would fail the test (`no_socket`)."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    rows = [
        # (flags, exit, deploy after)
        (["--deploy-env", "dev=dev", "--deploy-env", f"prod={PROD_ID}"], 0,
         {"dev": DEV_ID, "prod": PROD_ID}),
        (["--deploy-env", "test=nope"], 2, None),
        (["--deploy-env", "prod"], 2, None),
        (["--deploy-env", "Prod=prod"], 2, None),
        (["--deploy-env", "dev="], 0, {"prod": PROD_ID}),
    ]  # fmt: skip
    for flags, code, deploy in rows:
        result = runner.invoke(app, ["--json", "clients", "edit", "acme", *flags])
        assert result.exit_code == code, (flags, result.output)
        if code == 0:
            assert json.loads(result.stdout)["deploy"] == deploy, flags
    assert ProfileStore.load().get("acme").deploy == {"prod": PROD_ID}
    printed = runner.invoke(app, ["clients", "edit", "acme", "--deploy-env", "dev=dev"])
    assert printed.exit_code == 0, printed.output
    assert "acme · deploy" in printed.output
    assert DEV_ID not in printed.output, "the table names the linked workspace"


# -- what a stage copies -----------------------------------------------------


def model_folder(repo: Path) -> Path:
    return next(repo.glob("*.SemanticModel"))


def test_a_hard_linked_file_is_not_staged(repo: Path, tmp_path: Path) -> None:
    """The local scan refuses a hard link: the copy must not take it either."""
    outside = tmp_path / "outside.tmdl"
    outside.write_text("// another path can change this\n")
    os.link(outside, model_folder(repo) / "linked.tmdl")
    with pytest.raises(ParamsError, match="hard links"):
        params.stage(repo, "prod", tmp=tmp_path / "t")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFO on this OS")
def test_a_fifo_is_refused_with_a_message_not_a_traceback(
    repo: Path, tmp_path: Path
) -> None:
    os.mkfifo(model_folder(repo) / "pipe")
    with pytest.raises(ParamsError, match="not a regular file"):
        params.stage(repo, "prod", tmp=tmp_path / "t")


def test_a_file_over_the_size_rule_is_not_staged(repo: Path, tmp_path: Path) -> None:
    big = model_folder(repo) / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(params.STAGE_MAX_FILE + 1)
    with pytest.raises(ParamsError, match="MB"):
        params.stage(repo, "prod", tmp=tmp_path / "t")


def test_what_the_deploy_never_sends_is_neither_checked_nor_staged(
    repo: Path, tmp_path: Path
) -> None:
    """PBI Desktop keeps a model cache over 20 MB in `.pbi/`. The deploy
    never sends it, so the stage skips it: no refusal, and no copy."""
    local = model_folder(repo) / ".pbi"
    local.mkdir(exist_ok=True)
    with (local / "cache.abf").open("wb") as handle:
        handle.truncate(params.STAGE_MAX_FILE + 1)
    with (model_folder(repo) / "cache.abf").open("wb") as handle:
        handle.truncate(params.STAGE_MAX_FILE + 1)
    staged = params.stage(repo, "prod", tmp=tmp_path / "t")
    folder = staged / model_folder(repo).name
    assert folder.is_dir()
    assert not (folder / ".pbi").exists()
    assert not (folder / "cache.abf").exists()


def link_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this OS made no symlink")


def test_a_linked_deploy_folder_is_not_read(repo: Path, tmp_path: Path) -> None:
    """A `.deploy/` that is a link reads a `parameter.yml` outside the repo."""
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "parameter.yml").write_text("find_replace: []\n")
    for name in params.PARAMETER_PATHS:
        (repo / name).unlink(missing_ok=True)
    link_or_skip(repo / ".deploy", outside)
    with pytest.raises(ParamsError, match="symlink"):
        params.load_params(repo)
