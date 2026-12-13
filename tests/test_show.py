"""`fs show` (#103): the Radar pane as print and JSON.

One function, two renderers: the pane and `fs show` both call
`core.radar.item_detail`. The fictional fleet (`core/demo.py`) answers with no
profile and no read. The reads of a real profile run on the recorded transport
of `conftest.estate_client`: nothing here sends a request.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import show as cli_show
from fabricsensei.cli.screens import fictional
from fabricsensei.cli.screens import radar as screen
from fabricsensei.core import board, radar, runs, show
from fabricsensei.core.refresh import (
    STATE_FAILED,
    STATE_OK,
    RefreshHealth,
    RefreshRun,
)

runner = CliRunner()
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
FICTIONAL = {"FS_PROTOTYPE_FICTIONAL": "1", "COLUMNS": "200"}
WHEN = datetime(2026, 9, 8, 6, 0, tzinfo=UTC)

#: The pane rows, frozen when `fs show` shipped (ADR 0003 §4, 2026-10-14).
#: Rows are appended below the last one. Nothing above it moves.
MODEL_ROWS = (
    "state", "started", "runs", "next", "owner", "reports", "failure", "portal",
)  # fmt: skip
RUN_ROWS = ("state", "last run", "took", "next run", "failure", "owner")


def fs(*args: str, env: dict[str, str] | None = None):
    return runner.invoke(app, list(args), env=env or FICTIONAL)


def fs_json(*args: str, env: dict[str, str] | None = None) -> tuple[int, dict]:
    result = fs("--json", "show", *args, env=env)
    return result.exit_code, json.loads(result.stdout)


def test_the_pane_and_fs_show_build_the_rows_with_one_function(monkeypatch) -> None:
    """Both renderers go through `radar.item_detail`: the pane's rows and the
    `--json` lines of `fs show` are the same rows, for a model and a run item."""
    called: list[str] = []
    real = radar.item_detail

    def spy(model, schedule, now, **kw):
        called.append(model.key)
        return real(model, schedule, WHEN, **kw)

    monkeypatch.setattr(radar, "item_detail", spy)
    estate, schedules = fictional.fictional_fleet(datetime.now().astimezone())
    for scope in ("acme/prod/Sales", "acme/prod/Nightly Load"):
        client, workspace, name = scope.split("/")
        (model,) = [
            m
            for m in estate.items
            if (m.client, m.row.workspace, m.row.name) == (client, workspace, name)
        ]
        pane = screen.FocusView()
        pane.model, pane.schedule = model, schedules[model.key]
        detail = pane.detail()
        # The print differs from the pane in one row only: the owner is a
        # handle (`show.public_lines`). `--json` gives each row plain (#87).
        rows = [(label, value.plain) for label, value in show.public_lines(detail)]
        _, body = fs_json(scope)
        assert called[-2:] == [model.key, model.key], scope
        assert [(r["label"], r["value"]) for r in body["lines"]] == [
            (label, show.plain_value(label, value, model))
            for label, value in show.public_lines(detail)
        ], scope
        pane_rows = [(label, value.plain) for label, value in detail.lines]
        assert [r for r in rows if r[0] != "owner"] == [
            r for r in pane_rows if r[0] != "owner"
        ], scope


def test_json_values_are_plain_and_the_state_is_the_word_of_blip() -> None:
    """Dogfood (#87): `lines[].value` held the pane's glyphs and sparkline,
    and the state word was the pane's (`never`, `schedule off`), not the
    `rows[].refresh.state` of `fs blip`. Now every value is plain text or
    `null`, and `state` and the state row say blip's word."""
    glyphs = ("✓", "✗", "⚠", "○", "…", "—", *"▁▂▃▄▅▆▇█")
    for scope in ("acme/prod/Sales", "acme/prod/Inventory", "acme/prod/Sales Legacy",
                  "acme/prod/Nightly Load", "acme/dev/Scratch", "acme/prod",
                  "globex/Analytics/Web Traffic"):  # fmt: skip
        _, body = fs_json(scope)
        for line in body["lines"]:
            value = line["value"]
            assert value is None or not any(g in value for g in glyphs), (scope, line)
        if "state" in body:
            first = body["lines"][0]["value"].split(" · ")[0]
            assert body["state"] == first, scope
            assert body["state"] in {
                "ok", "failed", "running", "disabled", "unknown", "no_runs"
            }, scope  # fmt: skip
    row = board.ItemRow(name="Sales", type=board.TYPE_SEMANTIC_MODEL, item_id="m1",
                        workspace="prod", workspace_id="w1")  # fmt: skip
    run = board.ItemRow(name="Load", type="Notebook", item_id="n1",
                        workspace="prod", workspace_id="w1")  # fmt: skip
    ended = RefreshRun(id="r1", status="Completed", state=STATE_OK, start_utc=WHEN,
                       end_utc=WHEN + timedelta(seconds=90))  # fmt: skip
    off = RefreshRun(id="r2", status="Disabled", state="disabled", start_utc=WHEN)
    cases = [
        # (model, the word of blip)
        (radar.Model("acme", row), "unknown"),
        (radar.Model("acme", row, health=RefreshHealth()), "unknown"),
        (radar.Model("acme", run, health=runs.summarize_runs([])), "no_runs"),
        (radar.Model("acme", row, health=RefreshHealth(latest=ended, runs=1,
                                                         durations=(90.0,))), "ok"),
        (radar.Model("acme", row, health=RefreshHealth(latest=off, runs=1)),
         "disabled"),
    ]  # fmt: skip
    for model, word in cases:
        assert show.state_word(model) == word, model
        detail = radar.item_detail(model, None, WHEN)
        lines = show._lines(show.public_lines(detail), model)
        assert lines[0]["value"].split(" · ")[0] == word, (word, lines[0])
    healthy = cases[3][0]
    lines = show._lines(
        show.public_lines(radar.item_detail(healthy, None, WHEN)), healthy
    )
    assert dict((r["label"], r["value"]) for r in lines)["runs"] == "1m30s"


def test_the_pane_row_order_is_frozen() -> None:
    """ADR 0003 §4: the order froze when `fs show` shipped. A model has eight
    rows, a run item six, in this order, in the pane and in `--json`."""
    assert board.MODEL_LABELS == MODEL_ROWS
    assert board.RUN_LABELS == RUN_ROWS
    for scope, want in (("acme/prod/Sales", MODEL_ROWS),
                        ("acme/prod/Nightly Load", RUN_ROWS)):  # fmt: skip
        _, body = fs_json(scope)
        assert tuple(line["label"] for line in body["lines"]) == want, scope
        text = printed(scope)
        got = [line.split("  ")[0] for line in text[1 : 1 + len(want)]]
        assert got == list(want), scope


def test_an_item_exits_1_only_for_a_finding() -> None:
    """`0` clean · `1` the newest run failed, or owner drift. An unknown, a
    running item and one that never ran are not findings."""
    table = [
        # (scope, exit code, findings, kind)
        ("acme/prod/Sales", 0, [], "model"),
        ("acme/prod/Inventory", 1, ["failed"], "model"),
        ("acme/prod/Sales Legacy", 0, [], "model"),
        ("acme/prod/Nightly Load", 1, ["failed"], "pipeline"),
        ("acme/prod/CRM Copy", 0, [], "copy job"),
        ("acme/dev/Scratch", 0, [], "notebook"),
        ("globex/Analytics/Web Traffic", 1, ["owner drift"], "model"),
        ("initech/Supply/Vendor Feed", 1, ["owner drift"], "copy job"),
    ]
    for scope, code, found, kind in table:
        got, body = fs_json(scope)
        row = (scope, got, body.get("findings"))
        assert (got, body["findings"], body["kind"]) == (code, found, kind), row
        assert body["schema_version"] == show.SCHEMA_VERSION, row
        assert fs("show", scope).exit_code == code, row
    _, body = fs_json("acme/prod/Sales")
    assert sorted(body) == sorted(
        [
            "schema_version", "profile", "workspace_id", "item_id", "kind",
            "radar_state", "findings", "source", "checked", "note", "name", "type",
            "workspace", "state", "state_read", "lines",
        ]
    )  # fmt: skip
    assert body["source"] == show.SOURCE_FICTIONAL
    # No full UPN leaves by `fs show`: the owner is a handle, in print and JSON.
    owners = [
        ("acme/prod/Sales", "lee"),
        ("globex/Analytics/Web Traffic", "owner drift · kim"),
    ]
    for scope, owner in owners:
        _, body = fs_json(scope)
        assert dict((r["label"], r["value"]) for r in body["lines"])["owner"] == owner
        for out in (fs("--json", "show", scope).stdout, fs("show", scope).stdout):
            assert "@" not in out, scope
    text = printed("acme/prod/Sales")
    assert text[0] == "acme/prod/Sales · model"
    assert text[-1] == cli_show.FICTIONAL


def printed(*args: str, env: dict[str, str] | None = None) -> list[str]:
    """The lines `fs show` prints, from its head line on: the banner above it
    is context, not output."""
    lines = fs("show", *args, env=env).stdout.splitlines()
    start = next(n for n, line in enumerate(lines) if line.startswith(args[0]))
    return lines[start:]


def test_an_unknown_state_prints_its_reason_line(monkeypatch) -> None:
    """Dogfood gap 13: a state row of `⚠ unknown` gets the reason line under
    the rows, and no other item does. A revert of the line in `cli/show.py`
    fails both unknown rows."""
    ok = RefreshHealth(
        latest=RefreshRun(id="1", state=STATE_OK, start_utc=WHEN, end_utc=WHEN),
        states=(STATE_OK,),
        runs=1,
    )
    model_reason = f"⚠ {show.UNKNOWN_MODEL}{show.UNKNOWN_TAIL}"
    run_reason = f"⚠ {show.UNKNOWN_RUN}{show.UNKNOWN_TAIL}"
    rows = [
        # (name, type, health, the reason line or "")
        ("Sales", board.TYPE_SEMANTIC_MODEL, ok, ""),
        ("Blind", board.TYPE_SEMANTIC_MODEL, None, model_reason),
        ("Load", runs.TYPE_NOTEBOOK, ok, ""),
        ("Dark", runs.TYPE_NOTEBOOK, None, run_reason),
    ]
    items = [
        radar.Model(
            "acme",
            board.ItemRow(
                name=name, type=kind, item_id=f"i{n}", workspace="prod",
                workspace_id="w1", state_read=health is not None,
            ),
            health,
            (),
        )  # fmt: skip
        for n, (name, kind, health, _) in enumerate(rows)
    ]
    space = radar.Space(
        name="prod", id="w1", status=radar.LOADED,
        models=tuple(m for m in items if not m.is_run),
        runs=tuple(m for m in items if m.is_run),
    )  # fmt: skip
    estate = radar.Estate((radar.Client("acme", spaces=(space,)),))
    monkeypatch.setattr(fictional, "fictional_fleet", lambda now: (estate, {}))
    for name, _, _, reason in rows:
        text = printed(f"acme/prod/{name}")
        assert (text[1].split("  ")[-1].strip() == board.UNKNOWN) is bool(reason)
        assert [line for line in text if line.startswith("⚠ the ")] == (
            [reason] if reason else []
        ), name


def twins(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fleet whose workspace holds a model and a notebook named `Sales`."""
    row = board.ItemRow(
        name="Sales", type=board.TYPE_SEMANTIC_MODEL, item_id="m1",
        workspace="prod", workspace_id="w1",
    )  # fmt: skip
    ok = RefreshHealth(
        latest=RefreshRun(id="1", state=STATE_OK, start_utc=WHEN, end_utc=WHEN),
        states=(STATE_OK,),
        runs=1,
    )
    note = board.ItemRow(
        name="sales", type=runs.TYPE_NOTEBOOK, item_id="n1",
        workspace="prod", workspace_id="w1",
    )  # fmt: skip
    space = radar.Space(
        name="prod",
        id="w1",
        status=radar.LOADED,
        models=(radar.Model("acme", row, ok, ()),),
        runs=(radar.Model("acme", note, ok, ()),),
    )
    estate = radar.Estate((radar.Client("acme", spaces=(space,)),))
    monkeypatch.setattr(fictional, "fictional_fleet", lambda now: (estate, {}))


#: A failure text that holds a secret, a host and a URL with a signature.
LEAKY = "Password=hunter2; Server=sql01.contoso.com; https://host/path?sig=secret"


def test_the_failure_text_is_cut_in_the_pane_and_in_fs_show(monkeypatch) -> None:
    """The cut sits in the shared builder: the pane, the print and `--json`
    show the same text, with no secret, host or URL in it."""
    failed = RefreshHealth(
        latest=RefreshRun(
            id="1", state=STATE_FAILED, start_utc=WHEN, end_utc=WHEN, error=LEAKY
        ),
        states=(STATE_FAILED,),
        runs=1,
    )
    rows = [
        board.ItemRow(name="Sales", type=board.TYPE_SEMANTIC_MODEL, item_id="m1",
                      workspace="prod", workspace_id="w1"),
        board.ItemRow(name="Load", type=runs.TYPE_NOTEBOOK, item_id="n1",
                      workspace="prod", workspace_id="w1"),
    ]  # fmt: skip
    models = [radar.Model("acme", row, failed, ()) for row in rows]
    space = radar.Space(
        name="prod", id="w1", status=radar.LOADED, models=(models[0],),
        runs=(models[1],),
    )  # fmt: skip
    estate = radar.Estate((radar.Client("acme", spaces=(space,)),))
    monkeypatch.setattr(fictional, "fictional_fleet", lambda now: (estate, {}))
    for model in models:
        pane = screen.FocusView()
        pane.model = model
        shown = dict(pane.detail().lines)["failure"].plain
        hint = screen.model_hint(model).plain
        code, body = fs_json(f"acme/prod/{model.row.name}")
        printed_text = fs("show", f"acme/prod/{model.row.name}").stdout
        row = dict((r["label"], r["value"]) for r in body["lines"])["failure"]
        assert (code, row) == (1, shown), model.row.name
        for text in (shown, hint, json.dumps(body), printed_text):
            for part in ("hunter2", "sql01", "contoso", "host/path", "sig=secret"):
                assert part not in text, (model.row.name, part, text)
        assert "Password=<redacted>" in shown, shown


def test_the_hint_names_the_one_item_with_its_type() -> None:
    """The pane's `fs show` line carries `--type`, so a model and a run item
    with one name in one workspace each get their own line."""
    estate, _ = fictional.fictional_fleet(datetime.now().astimezone())
    by_name = {m.row.name: m for m in estate.items if m.client == "acme"}
    table = [
        ("Sales", "fs show acme/prod/Sales --type model --json"),
        ("Nightly Load", "fs show 'acme/prod/Nightly Load' --type pipeline --json"),
        ("CRM Copy", "fs show 'acme/prod/CRM Copy' --type 'copy job' --json"),
    ]
    for name, want in table:
        assert screen.show_line(by_name[name]) == want, name


def test_a_read_the_budget_held_says_so_in_the_note(home, monkeypatch) -> None:
    """A schedule read stopped by the budget or a throttle: `next` is unknown,
    and `note` says why, in Radar's words."""
    plain = {"COLUMNS": "200"}
    for pause, word in (
        (screen.PollBreak(budget_until=WHEN), "call budget spent"),
        (screen.PollBreak(throttled_for=30.0), "throttled"),
    ):
        monkeypatch.setattr(screen, "_budget_break", lambda client, p=pause: p)
        _, body = fs_json("--fresh", "acme/prod/Sales", env=plain)
        assert body["note"] == f"{word} · next unknown", body["note"]
        assert dict((r["label"], r["value"]) for r in body["lines"])["next"] == (
            "unknown"
        )
    # With no profile behind it, a schedule is never read: unknown, no crash.
    space = radar.Space(name="prod", id="w1")
    loaded = cli_show.Loaded(
        radar.Client("acme"), space, source=show.SOURCE_SNAPSHOT, stage=""
    )
    row = board.ItemRow(name="Sales", type=board.TYPE_SEMANTIC_MODEL, item_id="m1",
                        workspace="prod", workspace_id="w1")  # fmt: skip
    assert loaded.schedule(radar.Model("acme", row), fresh=False) is None


def test_a_scope_that_names_no_one_item_exits_2_and_says_why(monkeypatch) -> None:
    twins(monkeypatch)
    table = [
        # (args, unanswered, words in `error`)
        (("acme",), "scope", "name a workspace or an item"),
        (("acme/",), "scope", "an empty name is not a wildcard"),
        (("nobody/prod/Sales",), "profile", "no client named 'nobody'"),
        (("acme/nope/Sales",), "workspace", "acme watches no workspace named 'nope'"),
        (("acme/prod/Nope",), "item", "has no model or run item named 'Nope'"),
        (("acme/prod/Sales",), "ambiguous",
         "'Sales' is more than one item in acme/prod: Sales (model), sales "
         "(notebook) — pass --type <word>."),
        (("acme/prod/Sales", "--type", "thing"), "scope", "--type takes one of"),
        (("acme/prod", "--type", "model"), "scope", "--type picks an item"),
    ]  # fmt: skip
    for args, reason, words in table:
        code, body = fs_json(*args)
        assert (code, body["unanswered"]) == (2, [reason]), (args, body)
        assert words in body["error"], (args, body["error"])
    # `--type` picks one of the two.
    for kind, item_id in (("model", "m1"), ("notebook", "n1")):
        code, body = fs_json("acme/prod/SALES", "--type", kind)
        assert (code, body["item_id"]) == (0, item_id), kind


def test_a_workspace_prints_its_rows_and_each_item() -> None:
    """`fs show client/workspace`: the stage and items rows of the v0.6 card
    that fs can fill today, then the v0.4 numbers. Exit 1 when any item has a
    finding."""
    code, body = fs_json("acme/prod")
    assert code == 1
    assert [line["label"] for line in body["lines"]] == list(show.WORKSPACE_LABELS)
    lines = {line["label"]: line["value"] for line in body["lines"]}
    # The healthy share is over the items with a known state (#243): 2 of 5.
    assert lines["items"] == "7 items · 60% healthy"
    assert (lines["failed"], lines["reports"]) == ("2", "10")
    # Failed first, as Radar orders the table.
    assert [i["radar_state"] for i in body["items"][:2]] == ["fail", "fail"]
    code, body = fs_json("acme/dev")
    assert code == 0 and all(not item["findings"] for item in body["items"])
    text = printed("acme/dev")
    assert text[0] == "acme/dev · workspace"
    assert [line.split("  ")[0] for line in text[1:6]] == list(show.WORKSPACE_LABELS)
    # Then one line for each item, failed first, as in `--json`.
    text = printed("acme/prod")
    _, body = fs_json("acme/prod")
    items = text[6 : 6 + len(body["items"])]
    assert items[:2] == [
        "✗ Inventory · model · failed",
        "✗ Nightly Load · pipeline · failed",
    ], items
    assert [line.split(" · ")[0][2:] for line in items] == [
        item["name"] for item in body["items"]
    ]
    assert body["items"][0]["type"] == board.TYPE_SEMANTIC_MODEL


@pytest.fixture
def home(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return estate_client


def test_a_real_client_reads_the_snapshot_and_fresh_reads_the_tenant(home) -> None:
    """As Radar: a workspace never read is read on the first show, then the
    snapshot answers with no item list read. `--fresh` reads the tenant."""
    plain = {"COLUMNS": "200"}

    def lists() -> int:
        return sum(1 for r in home.requests if r.url.path.rstrip("/").endswith("items"))

    code, body = fs_json("acme/prod/Sales", env=plain)
    assert code in (0, 1) and body["source"] == show.SOURCE_TENANT, body
    assert [line["label"] for line in body["lines"]] == list(MODEL_ROWS)
    read = lists()
    assert read > 0
    code, body = fs_json("acme/prod/Sales", env=plain)
    assert body["source"] == show.SOURCE_SNAPSHOT, body
    assert lists() == read, "the snapshot, never the tenant"
    code, body = fs_json("--fresh", "acme/prod/Sales", env=plain)
    assert body["source"] == show.SOURCE_TENANT, body
    assert lists() > read
    _, body = fs_json("acme/prod", env=plain)
    assert dict((r["label"], r["value"]) for r in body["lines"])["stage"] == "prod"


def test_an_item_and_a_workspace_print_one_provenance_format(home) -> None:
    """Dogfood (#87): the item said `read from the tenant <time>`, the
    workspace `from the snapshot of <time> · ...`. One format now: the
    `source` word of `--json`, then when the tenant answered."""
    import re

    plain = {"COLUMNS": "200"}
    line = re.compile(
        r"^source (?P<source>snapshot|tenant) · checked \d{4}-\d\d-\d\d \d\d:\d\d"
        r"(?P<hint> · --fresh reads the tenant)?$"
    )
    seen = []
    for args in (("acme/prod/Sales",), ("acme/prod/Sales",), ("acme/prod",)):
        last = printed(*args, env=plain)[-1]
        found = line.match(last)
        assert found, (args, last)
        assert bool(found["hint"]) == (found["source"] == "snapshot"), last
        seen.append(found["source"])
    assert seen == ["tenant", "snapshot", "snapshot"]
    assert printed("acme/prod/Sales", env=FICTIONAL)[-1] == (
        "source fictional · not your data"
    )


def test_a_snapshot_with_no_report_join_reads_the_join_once(home) -> None:
    """Dogfood (#87): `fs blip` and `fs ws` keep the item list and the
    histories, never the report join. `fs show` from that snapshot printed
    every item's `reports` row `unknown` while the workspace counted its
    reports. The join is now read from the tenant: one call, then kept."""
    from fabricsensei.core import state
    from fabricsensei.fabric.client import ENDPOINT_REPORTS

    plain = {"COLUMNS": "200"}

    def reports() -> int:
        return sum(1 for r in home.requests if r.url.path.endswith("/reports"))

    def row(body: dict) -> str:
        return dict((r["label"], r["value"]) for r in body["lines"])["reports"]

    _, body = fs_json("acme/prod/Sales", env=plain)
    joined = row(body)
    # `--json` is plain (#87): an unread join is `unknown`, a dash `null`.
    assert joined not in (None, "unknown"), joined
    with state.state() as db:
        db.execute("DELETE FROM rest_cache WHERE endpoint = ?", (ENDPOINT_REPORTS,))
        db.commit()
    before = reports()
    _, body = fs_json("acme/prod/Sales", env=plain)
    assert body["source"] == show.SOURCE_SNAPSHOT, body
    assert row(body) == joined and row(body) not in (None, "unknown")
    assert reports() == before + 1
    _, body = fs_json("acme/prod/Sales", env=plain)
    assert row(body) == joined and row(body) not in (None, "unknown")
    assert reports() == before + 1
