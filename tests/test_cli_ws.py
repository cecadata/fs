"""`fs ws` — tables, `--json`, exit codes, fleet and scoped modes.

Every read here goes through the recorded transport. No socket is opened, and
no tenant is reached (ADR §11, §13).
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import has_banner, load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.core import state
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import RestError

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

#: Rich sizes its tables from `COLUMNS`; the runner's 80 truncates every cell.
WIDE_TERMINAL = {"COLUMNS": "160"}

#: The ids the recorded workspace list offers.
SALES_WS = "aaaaaaaa-1111-2222-3333-444444444444"
TWIN_ID = "ffffffff-1111-2222-3333-444444444444"
ELSE = "someone.else@example.invalid"
#: Two fictional workspace ids that no print of a failed read may hold.
PLANTED = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
PLANTED_TOO = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

BETA_LIST = ("--profile", "beta", "ws", "list")
ITEMS = ("--profile", "acme", "ws", "items", "prod")
AUDIT = ("--profile", "acme", "ws", "audit")


@pytest.fixture
def estate(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    """The fixture profiles in a throwaway home, in a directory no profile maps."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return estate_client


def run(*args: str):
    return runner.invoke(app, list(args), env=WIDE_TERMINAL)


def payload(*args: str) -> dict:
    result = run("--json", *args)
    assert result.stdout.strip(), result.output
    return json.loads(result.stdout)


def recorded(name: str) -> list[dict]:
    return copy.deepcopy(load_rest_fixture(name)["value"])


def queue_workspace(estate, *, items=None, datasets=None) -> None:
    """Script one workspace read: the items call, then the owners call.

    The cache is dropped first, or a read cached earlier in the test answers.
    """
    state.reset()
    estate.queue(200, body={"value": items or recorded("items")})
    estate.queue(200, body={"value": datasets or recorded("datasets")})


# -- ws list ------------------------------------------------------------


def test_list_renders_the_named_columns_and_fresh_reaches_the_client(estate) -> None:
    result = run(*BETA_LIST)
    assert result.exit_code == 0, result.output
    for column in ("WORKSPACE", "ID", "CAPACITY", "LINKED AS", "SOURCE", "Sales"):
        assert column in result.output, column
    assert estate.opened[-1]["fresh"] is False
    run("--fresh", *BETA_LIST)
    assert estate.opened[-1]["fresh"] is True


def test_list_json_is_the_stable_contract_with_no_banner(estate, forced_tty) -> None:
    result = run("--json", *BETA_LIST)
    assert not has_banner(result.stdout)
    body = json.loads(result.stdout)
    assert (body["fleet"], body["count"]) == (False, 2)
    assert body["unreadable"] == body["dangling_links"] == []
    entry = body["profiles"][0]
    assert entry["profile"] == "beta"
    assert set(entry["provenance"]) == {"source", "fetched_utc", "from_cache", "stale"}
    assert set(entry["workspaces"][0]) == {
        "id", "name", "capacity_id", "description", "type", "linked_as",
    }  # fmt: skip
    # A linked workspace names each name it is linked as (#104: a list the
    # pin sees with a row).
    assert run("--profile", "beta", "clients", "link", "Sales").exit_code == 0
    linked = json.loads(run("--json", *BETA_LIST).stdout)["profiles"][0]
    assert ["Sales"] in [row["linked_as"] for row in linked["workspaces"]]


def test_a_lost_link_is_a_finding_and_fleet_mode_covers_every_profile(
    estate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acme` links two ids the recorded tenant does not offer — exit 1."""
    assert run("--profile", "acme", "ws", "list").exit_code == 1
    body = payload("--profile", "acme", "ws", "list")
    assert {row["linked_as"] for row in body["dangling_links"]} == {"dev", "prod"}

    assert "PROFILE" in run("ws", "list", "--all").output
    elsewhere = tmp_path / "somewhere-unmapped"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    body = payload("ws", "list", "--all")
    assert body["fleet"] is True
    assert [entry["profile"] for entry in body["profiles"]] == ["acme", "beta"]
    assert body["count"] == 4


def test_scoped_mode_resolves_the_profile_from_the_directory(
    estate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    added = run(
        "clients", "add", "scoped", "--tenant-id",
        "22222222-3333-4444-5555-666666666666",
        "--account", "operator@example.invalid", "--repo", str(repo),
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    monkeypatch.chdir(repo)
    body = payload("ws", "list")
    assert [entry["profile"] for entry in body["profiles"]] == ["scoped"]


# -- exit 2, and its `--json` envelope ----------------------------------


def test_every_exit_two_says_why_and_carries_a_json_envelope(
    estate, tmp_path: Path, pbip_sample: Path
) -> None:
    """A machine caller must never get an empty stdout and a bare number."""
    empty = tmp_path / "empty"
    empty.mkdir()
    #: a refusal to queue, args → `unanswered`, a word the print holds.
    table = [
        (403, BETA_LIST, ["workspaces"], ""),
        (404, ITEMS, ["items"], ""),
        (None, (*ITEMS[:-1], "Nowhere"), ["workspace"], "no workspace named"),
        # An unknown name, but the message that reports it must not be markup.
        (None, (*ITEMS[:-1], "[bold]prod"), ["workspace"], "[bold]prod"),
        (None, (*AUDIT, "prod", "--repo", str(empty)), ["local"], ""),
        (None, (*AUDIT, "--repo", "/nonexistent-path-for-a-test"), ["local"], ""),
        (
            None,
            ("--profile", "beta", "ws", "audit", "--repo", str(pbip_sample)),
            None,
            "no linked workspace",
        ),
    ]
    for refusal, args, unanswered, word in table:
        if refusal:
            estate.queue(refusal)
        printed = run(*args)
        assert printed.exit_code == 2, args
        assert word in printed.output, args
        if unanswered is None:
            continue
        if refusal:
            estate.queue(refusal)
        result = run("--json", *args)
        assert result.exit_code == 2, args
        body = json.loads(result.stdout)
        assert body["unanswered"] == unanswered, args
        assert body["count"] == 0 and body["error"], args


def test_a_failed_read_prints_the_short_call_and_no_host_path_or_id(
    estate, pbip_sample: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every `fs ws` and `fs clients` print of a failed read, with planted ids."""
    added = run(
        "clients", "add", "planted", "--tenant-id",
        "22222222-3333-4444-5555-666666666666", "--account",
        "operator@example.invalid",
        "--workspace", f"main={PLANTED}", "--workspace", f"other={PLANTED_TOO}",
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    on = ("--profile", "planted")
    repo = ("--repo", str(pbip_sample))
    items = {"value": recorded("items")}
    #: A failure text that names a full id in front of its call.
    named = (
        f"workspace {PLANTED}: GET https://api.fabric.microsoft.com/v1/workspaces "
        "failed, status 403"
    )
    #: the answers to queue (a text: the workspace listing fails with it), args,
    #: the exit code, the line the print holds.
    table = [
        (
            [named],
            (*on, "ws", "list"),
            2,
            "✗ no workspace listing could be read — "
            "planted: workspace [id]: GET workspaces, status 403",
        ),
        (
            [named],
            (*on, "clients", "link", "Sales"),
            2,
            "✗ planted: workspaces could not be read — "
            "workspace [id]: GET workspaces, status 403",
        ),
        (
            [named],
            ("clients", "edit", "planted", "--unwatch", "other"),
            0,
            "⚠ planted: the tenant's workspace list could not be read — "
            "workspace [id]: GET workspaces, status 403",
        ),
        (
            [403],
            (*on, "ws", "list"),
            2,
            "✗ no workspace listing could be read — "
            "planted: GET workspaces, status 403",
        ),
        (
            [403],
            ("ws", "list", "--all"),
            1,
            "⚠ acme: workspaces could not be read — GET workspaces, status 403",
        ),
        (
            [404],
            (*on, "ws", "items", "main"),
            2,
            "✗ planted: workspace 'main' could not be read — GET items, status 404",
        ),
        (
            [items, 403],
            (*on, "ws", "items", "main"),
            0,
            # The workspace by its name, never a cut `[id]` (#87).
            "⚠ owners unavailable for main: GET datasets, status 403",
        ),
        (
            [404],
            (*on, "ws", "audit", "main", *repo),
            2,
            "✗ no workspace could be reconciled — main: GET items, status 404",
        ),
        (
            [404],
            (*on, "ws", "audit", *repo),
            0,
            "⚠ main: could not be reconciled — GET items, status 404",
        ),
        (
            [items, 403],
            (*on, "ws", "audit", "main", *repo),
            0,
            "⚠ main: owners unavailable for main: GET datasets, status 403",
        ),
        (
            [403],
            (*on, "clients", "link", "Sales"),
            2,
            "✗ planted: workspaces could not be read — GET workspaces, status 403",
        ),
        (
            [403],
            ("clients", "edit", "planted", "--unwatch", "other"),
            0,
            "⚠ planted: the tenant's workspace list could not be read — "
            "GET workspaces, status 403",
        ),
    ]
    def refuse(text: str):
        def listing(*args, **kwargs):
            raise RestError(text, status_code=403)

        return listing

    for answers, args, code, line in table:
        state.reset()
        with monkeypatch.context() as patch:
            for answer in answers:
                if isinstance(answer, int):
                    estate.queue(answer)
                elif isinstance(answer, str):
                    patch.setattr(estate_port, "list_workspaces", refuse(answer))
                else:
                    estate.queue(200, body=answer)
            result = run(*args)
        assert not estate.scripted, (args, "every scripted answer was asked for")
        assert result.exit_code == code, (args, result.output)
        # The `✗` and `⚠` lines are the failure. A table of the saved config
        # (`fs clients edit`) is not, and it shows the ids the operator linked.
        said = "\n".join(
            row for row in result.output.splitlines() if row[:1] in ("✗", "⚠")
        )
        assert line in said, (args, result.output)
        for part in ("://", "api.", "/v1", PLANTED, PLANTED_TOO):
            assert part not in said, (args, part)

    # `--json` is not a print: the envelope keeps the raw text of the failure.
    for refusal, args in [
        (404, (*on, "ws", "items", "main")),
        (403, (*on, "clients", "link", "Sales")),
    ]:
        state.reset()
        estate.queue(refusal)
        result = run("--json", *args)
        assert result.exit_code == 2, (args, result.output)
        error = json.loads(result.stdout)["error"]
        assert "://" in error and f"status {refusal}" in error, (args, error)


def test_no_profile_under_json_is_an_envelope_too(config_home: Path) -> None:
    result = run("--json", "ws", "items", "anything")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["unanswered"] == ["profile"]


# -- ws items -----------------------------------------------------------


def test_the_printed_type_is_the_word_of_the_screens() -> None:
    """The lock of #140 for a model and the run items; any other type in
    lower case words."""
    from fabricsensei.core import runs

    words = {
        "SemanticModel": "model", "Notebook": "notebook", "DataPipeline": "pipeline",
        "Dataflow": "dataflow", "SparkJobDefinition": "spark job",
        "CopyJob": "copy job", "Report": "report",
        "PaginatedReport": "paginated report", "SQLEndpoint": "sql endpoint",
        "Lakehouse": "lakehouse", "": "",
    }  # fmt: skip
    for kind, word in words.items():
        assert runs.display_word(kind) == word, kind


def test_items_is_a_typed_inventory_with_owners(estate) -> None:
    result = run(*ITEMS)
    assert result.exit_code == 0, result.output
    for column in ("TYPE", "NAME", "ID", "OWNER", "Sales Overview"):
        assert column in result.output, column
    # The print says the words the screens use (#87), never the tenant's type.
    lines = result.output.splitlines()
    report = next(line for line in lines if "Sales Overview" in line)
    model = next(line for line in lines if "operator@example.invalid" in line)
    assert report.split()[0] == "report" and model.split()[0] == "model", lines
    assert "SemanticModel" not in result.output
    assert "2 item(s) — 1 report, 1 model" in result.output

    body = payload(*ITEMS)
    assert body["count"] == 2
    assert body["type_counts"] == {"Report": 1, "SemanticModel": 1}
    assert body["owner_status"] == "available"
    assert body["duplicates"] == []
    assert body["workspace"]["name"] == "prod"
    assert set(body["items"][0]) == {
        "id", "name", "type", "workspace_id", "description", "owner", "modified_utc",
    }  # fmt: skip
    # `configuredBy` is merged in as the owner.
    owners = {item["type"]: item["owner"] for item in body["items"]}
    assert owners == {"SemanticModel": "operator@example.invalid", "Report": None}

    body = payload(*ITEMS, "--type", "Report")
    assert body["count"] == 1
    assert [item["type"] for item in body["items"]] == ["Report"]
    # `--type` takes the printed word too.
    body = payload(*ITEMS, "--type", "model")
    assert [item["type"] for item in body["items"]] == ["SemanticModel"]
    # A workspace can be named by its display name.
    assert payload("--profile", "beta", "ws", "items", "Sales")["workspace"]["id"] == (
        SALES_WS
    )
    state.reset()
    before = len(estate.requests)
    run(*ITEMS, "--no-owners")
    assert len(estate.requests) - before == 1, "no owners call"


def test_items_a_duplicate_a_refused_owner_read_and_a_markup_name(estate) -> None:
    twin = recorded("items")[0]
    queue_workspace(estate, items=[twin, {**twin, "id": TWIN_ID}])
    assert run(*ITEMS).exit_code == 1, "a duplicate item is a finding"

    # Owners degrade without failing the inventory.
    state.reset()
    estate.queue(200, body={"value": recorded("items")})
    estate.queue(403)
    body = payload(*ITEMS)
    assert (body["owner_status"], body["count"]) == ("unavailable", 2)
    assert all(item["owner"] is None for item in body["items"])

    # Rich reads `[red]` in any string it prints: the brackets survive as
    # text, and the escape byte never reaches the terminal.
    rows = recorded("items")
    rows[0]["displayName"] = "[red]Sales\x1b[31m"
    queue_workspace(estate, items=rows)
    result = run(*ITEMS)
    assert result.exit_code == 0, result.output
    assert "[red]Sales" in result.output
    assert "\x1b[31m" not in result.output


# -- ws audit -----------------------------------------------------------


def test_a_matching_repo_reconciles_clean(estate, pbip_sample: Path) -> None:
    prod = (*AUDIT, "prod", "--repo", str(pbip_sample))
    result = run(*prod)
    assert result.exit_code == 0, result.output
    assert "reconciled" in result.output

    body = payload(*prod)
    assert body["count"] == 0
    assert set(body["counts"]) == {"missing", "extra", "duplicate", "owner_drift"}
    assert body["local"]["count"] == 2
    assert body["expected_owner"] == "operator@example.invalid"
    assert body["unreadable"] == []
    assert body["workspaces"][0]["workspace"] == "prod"

    # The expected owner can be named, and the owner check can be dropped.
    assert payload(*prod, "--owner", ELSE)["counts"]["owner_drift"] == 1
    body = payload(*prod, "--owner", ELSE, "--no-owner-check")
    assert (body["counts"]["owner_drift"], body["expected_owner"]) == (0, None)

    # No name means every linked workspace; `dev` refusing does not lose `prod`.
    every = (*AUDIT, "--repo", str(pbip_sample))
    assert [w["workspace"] for w in payload(*every)["workspaces"]] == ["dev", "prod"]
    state.reset()
    estate.queue(403)
    body = payload(*every)
    assert [w["workspace"] for w in body["workspaces"]] == ["prod"]
    assert body["unreadable"][0]["workspace"] == "dev"


def test_audit_detects_a_mismatch_a_duplicate_and_owner_drift(
    estate, pbip_sample: Path
) -> None:
    prod = (*AUDIT, "prod", "--repo", str(pbip_sample))
    renamed = recorded("items")
    renamed[0]["displayName"] = "Sale"
    queue_workspace(estate, items=renamed)
    body = payload(*prod)
    assert (body["counts"]["missing"], body["counts"]["extra"]) == (1, 1)
    kinds = {f["kind"]: f["name"] for f in body["workspaces"][0]["findings"]}
    assert (kinds["missing"], kinds["extra"]) == ("Sales", "Sale")
    queue_workspace(estate, items=renamed)
    result = run(*prod)
    assert result.exit_code == 1, result.output
    assert "missing" in result.output

    rows = recorded("items")
    queue_workspace(estate, items=[*rows, {**rows[0], "id": TWIN_ID}])
    assert payload(*prod)["counts"]["duplicate"] == 1

    datasets = recorded("datasets")
    datasets[0]["configuredBy"] = ELSE
    queue_workspace(estate, datasets=datasets)
    body = payload(*prod)
    assert body["counts"]["owner_drift"] == 1
    assert ELSE in body["workspaces"][0]["findings"][0]["detail"]

    # An owners read that failed is a note of its workspace (#104: a list
    # the pin sees with a row).
    state.reset()
    estate.queue(200, body={"value": recorded("items")})
    estate.queue(403)
    (row,) = payload(*prod)["workspaces"]
    assert row["notes"] and row["notes"][0].startswith("owners unavailable")


def test_a_local_project_nobody_could_parse_is_a_finding(
    estate, tmp_path: Path, pbip_malformed: Path
) -> None:
    body = payload(*AUDIT, "prod", "--repo", str(pbip_malformed))
    assert body["local"]["notes"]
    assert body["local"]["unreadable"] is True
    assert body["counts"]["missing"] == 3

    # A corrupt `.platform` whose folder happens to match must not exit 0:
    # nothing is missing or extra, the finding is that the names were guessed.
    corrupt = tmp_path / "corrupt"
    for folder in ("Sales.SemanticModel", "Sales Overview.Report"):
        (corrupt / folder).mkdir(parents=True)
        (corrupt / folder / ".platform").write_text("{ not json", encoding="utf-8")
    result = run(*AUDIT, "prod", "--repo", str(corrupt))
    assert result.exit_code == 1, result.output
    body = payload(*AUDIT, "prod", "--repo", str(corrupt))
    assert (body["count"], body["local"]["unreadable"]) == (0, True)

    # Two local projects under one name.
    twins = tmp_path / "twins"
    platform = {"metadata": {"displayName": "Sales", "type": "SemanticModel"}}
    for parent in ("a", "b"):
        folder = twins / parent / "Sales.SemanticModel"
        folder.mkdir(parents=True)
        folder.joinpath(".platform").write_text(json.dumps(platform), encoding="utf-8")
    body = payload(*AUDIT, "prod", "--repo", str(twins))
    assert body["counts"]["duplicate"] == 1
    duplicate = next(
        f for w in body["workspaces"] for f in w["findings"] if f["kind"] == "duplicate"
    )
    assert "local projects" in duplicate["detail"]


# -- the help surface ---------------------------------------------------


def test_ws_is_in_the_help_and_every_subcommand_has_help() -> None:
    result = run("--help")
    assert result.exit_code == 0
    assert "ws" in result.output
    for command in ("list", "items", "audit"):
        assert run("ws", command, "--help").exit_code == 0, command
