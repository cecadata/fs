"""`fs blip` — the receipt of ADR 0003 §5, drawn from board rows.

The renderer is asserted on rows built here, so every bucket has a case the
recorded estate does not carry. The command is asserted through the recorded
transport: one fresh read, the same `--json` contract, a filter prints the board.
"""

from __future__ import annotations

import copy
import json
import shlex
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.color import ColorType
from rich.console import Console
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app, tokens
from fabricsensei.cli import status as status_cmd
from fabricsensei.cli.screens import blip
from fabricsensei.core import fleet
from fabricsensei.core.activity import ACTION_PUBLISH, Event
from fabricsensei.core.refresh import (
    STATE_DISABLED,
    STATE_FAILED,
    STATE_OK,
    STATE_RUNNING,
    RefreshRun,
    describe_error,
    summarize,
)
from fabricsensei.core.runs import TYPE_WORDS, summarize_runs

runner = CliRunner()
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
NOW = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
WIDE = "売上分析モデル売上分析モデル"  # 14 characters, 28 cells
HINT = "not on this receipt"
OPERATOR = "operator@example.invalid"
ANOTHER = "another.operator@example.invalid"
#: The two hint lines, after `⚠ N finding(s) not on this receipt › fs `.
BY_FILTER, BY_JSON = "blip{} --drift --anomaly", "--json blip{}"
TEALS = {tokens.TEAL, tokens.TEAL_LIGHT, tokens.TEAL_DEEP, tokens.TEAL_PALE}


def row(
    model: str,
    state: str | None = STATE_OK,
    *,
    ago: timedelta = timedelta(hours=1),
    error: str = "",
    undated: bool = False,
    client: str = "acme",
) -> fleet.BoardRow:
    """One board row whose latest run is `state`, or unread when `None`."""
    place = {"profile": client, "workspace": "prod", "workspace_id": "ws"}
    if state is None:
        status = fleet.SOURCE_UNAVAILABLE
        return fleet.BoardRow(model=model, refresh_status=status, **place)
    end = NOW - ago
    runs = [
        RefreshRun(
            id="1",
            state=state,
            start_utc=end - timedelta(minutes=2),
            end_utc=None if state == STATE_RUNNING else end,
            error=error,
        )
    ]
    if undated:
        runs.append(RefreshRun(id="0", state=STATE_FAILED))
    return fleet.BoardRow(
        model=model, refresh=summarize(runs), refresh_status=fleet.SOURCE_READ, **place
    )


def failed(model: str = "Sales", error: str = "boom") -> fleet.BoardRow:
    return row(model, STATE_FAILED, error=error)


def drifted(made: fleet.BoardRow) -> fleet.BoardRow:
    """The same row, on a model that changed after its last publish."""
    publish = Event(
        profile=made.profile,
        tenant_id="11111111-2222-3333-4444-555555555555",
        workspace_id=made.workspace_id,
        action=ACTION_PUBLISH,
        when=NOW - timedelta(days=2),
        model=made.model,
    )
    journal = fleet.JournalView(
        last_activity=publish, last_publish=publish, status=fleet.SOURCE_READ
    )
    return replace(made, modified_utc=NOW - timedelta(hours=3), journal=journal)


def taken_over(made: fleet.BoardRow) -> fleet.BoardRow:
    """The same row, owned by an account the profile does not expect."""
    return replace(made, owner=ANOTHER, expected_owner=OPERATOR)


def text(rows, *, clients: int = 1, width: int = 120, scope: str = "") -> str:
    out = Console(width=width, record=True, color_system=None)
    out.print(blip.blip(rows, clients=clients, width=width, now=NOW, scope=scope))
    return out.export_text()


def segments(rows: list[fleet.BoardRow]):
    out = Console(width=120, color_system="truecolor", force_terminal=True)
    return list(out.render(blip.blip(rows, clients=1, width=120, now=NOW)))


def hint_lines(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines() if HINT in line]


def hint(count: int, command: str, scope: str = "") -> str:
    noun = "finding" if count == 1 else "findings"
    return f"⚠ {count} {noun} {HINT} › fs {command.format(scope and ' ' + scope)}"


def exit_code(rows: list[fleet.BoardRow]) -> int:
    view = status_cmd.BoardView(scoped=rows, rows=rows)
    return status_cmd.exit_code(view, filters=fleet.Filters(), unanswered=())


# -- the receipt --------------------------------------------------------


def test_every_row_lands_in_one_bucket_and_an_unknown_is_never_a_failure() -> None:
    cases = [
        (row("a", STATE_FAILED), blip.FAILED),
        (row("a", STATE_OK, undated=True), blip.OK),
        (row("a", STATE_OK), blip.OK),
        (row("a", STATE_DISABLED), blip.OFF),
        (row("a", STATE_RUNNING), blip.UNKNOWN),
        (row("a", None), blip.UNKNOWN),
    ]
    for made, bucket in cases:
        assert blip.bucket(made) == bucket, made
    rows = [row("a", None), row("b", STATE_OK)]
    assert blip.healthy(rows) == "100%"
    assert "✗ 0 failed · ⚠ 1 unknown · ○ 0 off · ✓ 1 ok" in text(rows)


def test_exit_one_on_a_failed_or_undated_refresh_and_zero_on_an_unknown() -> None:
    """ADR 0001 §4, on the rows the receipt draws."""
    assert exit_code([failed("a"), row("b")]) == 1
    assert exit_code([row("a", None), row("b")]) == 0
    assert exit_code([row("a", STATE_DISABLED), row("b", STATE_RUNNING)]) == 0
    # The receipt, `--failed` and Radar judge "failed" by the latest run. An
    # undated failure is still a finding: the exit code is `1`.
    undated = row("beta", STATE_OK, undated=True)
    assert blip.bucket(undated) == blip.OK
    assert fleet.Filters(failed=True).matches(undated) is False
    assert exit_code([undated]) == 1


def test_the_receipt_prints_in_the_locked_order() -> None:
    out = text([failed(), row("Finance")], clients=2)
    marks = [
        "fs · blip",
        "B L I P",
        "2 clients",
        "2 items",
        "50% healthy",
        "✗ failed",
        "✓ ok",
        "✗ 1 failed",
        "more in radar  › fs radar",
    ]
    places = [out.index(mark) for mark in marks]
    assert places == sorted(places), out
    # Each table shows the five newest, then counts the rest.
    out = text([row(f"m{n}", ago=timedelta(hours=n)) for n in range(1, 8)])
    listed = [line.split()[1] for line in out.splitlines() if line.startswith("✓  ")]
    assert listed == ["m1", "m2", "m3", "m4", "m5"]
    assert "+ 2 more" in out
    assert "✓ ok   7" in out
    assert "refreshed" not in out and "last run" not in out
    out = text([], clients=0)  # an empty scope still prints every part
    for part in ("B L I P", "0 clients", "0 items", "— healthy", "none", "✗ 0 failed"):
        assert part in out, part
    error = json.dumps({"errorDescription": "Credentials   are\nmissing"})
    assert "Credentials are missing" in text([failed(error=error)]), "one line"
    ages = [
        (timedelta(seconds=20), "1m"),
        (timedelta(minutes=59), "59m"),
        (timedelta(hours=5), "5h"),
        (timedelta(days=3), "3d"),
        (timedelta(days=45), "1mo"),
        (timedelta(days=800), "2y"),
    ]
    for ago, label in ages:
        assert blip.age(NOW - ago, NOW).plain == label, ago


def test_the_receipt_fits_the_terminal_and_measures_in_cells() -> None:
    rows = [failed("a-very-long-model-name"), row("x", client="a-long-client-name")]
    lines = [ln for ln in text(rows).splitlines() if ln.startswith(("✗   ", "✓   "))]
    bad, ok = lines
    assert bad.index("acme") == ok.index("a-long-client-name"), lines
    assert bad.index("1h") == ok.index("1h"), "the two tables share their widths"
    # A table wider than the terminal loses its glyph column to rich.
    rows = [
        failed("Northwind_Long_Model_Name_For_Width", "x" * 200),
        row("Contoso-FinancialReporting", client="a-very-long-client-name"),
        row(WIDE),
    ]
    for width in (60, 80, 90, 120, 200):
        lines = text(rows, width=width).splitlines()
        assert all(cell_len(line.rstrip()) <= width for line in lines), width
        assert any(line.startswith("✗   Nort") for line in lines), width
        assert any(line.startswith("✓   Cont") for line in lines), width
    # Counted as 14 characters, the name is cut with room to spare.
    model_w, _, _ = blip.widths([row(WIDE)], 120)
    assert model_w == cell_len(WIDE)
    assert WIDE in text([row(WIDE)])


def test_tenant_text_cannot_paint_the_terminal() -> None:
    name = "Sa\x1b[31mles\x9b1m ‮[red]x[/]"
    out = text([row(name, STATE_FAILED, error="bad\x1b[0m")])
    for byte in ("\x1b", "\x9b", "‮"):
        assert byte not in out
    assert "[red]x[/]" in out


def test_teal_is_only_on_the_mark_the_tag_and_the_meter() -> None:
    """Printed output is for light terminals too (ADR 0003 §2)."""
    for segment in segments([failed(), row("Finance")]):
        color = segment.style.color if segment.style else None
        if segment.text in ("✓", "✗") and color:
            # State is an ANSI name, so the theme picks the shade.
            assert color.type == ColorType.STANDARD, segment
        if color is None or color.type != ColorType.TRUECOLOR:
            continue
        if color.triplet.hex.upper() not in TEALS:
            continue
        allowed = segment.text.strip() in ("fs · blip", "") or all(
            "⠀" <= ch <= "⣿" or ch in "━ " for ch in segment.text
        )
        assert allowed, segment.text
    # The hint is dim and has no colour.
    rows = [drifted(row("Sales")), taken_over(row("Stock"))]
    hits = [seg for seg in segments(rows) if HINT in seg.text]
    assert len(hits) == 2
    for hit in hits:
        assert hit.style.dim is True
        assert hit.style.color is None
        assert hit.style.bold is not True


# -- run items: one list with the models (the lock of #140) --------------


def run_item(name: str, kind: str = "Notebook", state: str | None = STATE_OK, **more):
    """A run item row. `state` is its latest run, or `"none"` for no run."""
    if state == "none":
        made = replace(
            row(name, None), refresh=summarize_runs(()), refresh_status="read"
        )
    else:
        made = row(name, state, **more)
    return replace(made, item_type=kind)


def test_a_run_item_is_a_row_of_the_same_list_with_its_type_as_a_word() -> None:
    kinds = {"SemanticModel": "model", **TYPE_WORDS}
    assert list(kinds.values()) == [
        "model", "notebook", "pipeline", "dataflow", "spark job", "copy job",
    ]  # fmt: skip
    # One flat list: each type is a row of the same table, the word in one
    # column that never moves, under the glyph a model has.
    for state, glyph in ((STATE_OK, "✓"), (STATE_FAILED, "✗")):
        rows = [run_item(f"n{n}", kind, state) for n, kind in enumerate(kinds)]
        lines = [ln for ln in text(rows).splitlines() if ln.startswith(f"{glyph}   n")]
        head = next(ln for ln in text(rows).splitlines() if ln.strip()[:4] == "item")
        last = "took" if state == STATE_OK else "reason"
        assert head.split() == ["item", "type", "where", "age", last]
        assert len(lines) == blip.TOP, "the 5 newest, then the count"
        for line, word in zip(lines, kinds.values(), strict=False):
            assert line[head.index("type") :].startswith(f"{word:<9}   "), line
    assert blip.TYPE_W == 9 == cell_len("spark job")
    # The failure of a run item can be an object: its message is the reason.
    reason = json.dumps({"errorCode": "UserError", "message": "The step  failed."})
    out = text([run_item("Orders", "DataPipeline", STATE_FAILED, error=reason)])
    assert "pipeline" in out and "The step failed." in out and "UserError" not in out
    # That message is tenant text. A call in it prints in the short form, and
    # no host, no URL path and no full id is printed. The model reason is not
    # changed, and `--json` keeps the raw text.
    ws, item = "aaaaaaaa-1111-2222-3333-444444444444", (
        "aaaaaaaa-aaaa-aaaa-aaaa-000000000002"
    )
    url = f"https://onelake.example.invalid/v1/workspaces/{ws}/items/{item}/load"
    planted = [
        f"Copy of item {item} failed. See {url} for the log.",
        f"GET {url} answered with status 404 for workspace {ws}.",
    ]
    for message in planted:
        made = run_item("Orders", "DataPipeline", STATE_FAILED,
                        error=json.dumps({"message": message}))  # fmt: skip
        shown = " ".join(text([made], width=200).split())
        for secret in (ws, item, "example.invalid", "/v1/workspaces", "https://"):
            assert secret not in shown, (message, secret)
        assert blip.reason(made).startswith(("Copy of item [id] failed.", "GET load,"))
        assert message in made.to_dict()["refresh"]["latest"]["error"], "raw in json"
        as_model = replace(made, item_type="SemanticModel")
        assert blip.reason(as_model) == describe_error(json.dumps({"message": message}))

    # Healthy is one number over the models and run items with an outcome.
    # Only a failed item is not healthy, and one failure never reads `100%`.
    # No run and no ended run are unknown: `—`, and `· M unknown` after it.
    ok = [row(f"m{n}") for n in range(199)]
    cases = [
        ([*ok, run_item("a")], "100% healthy", "200 items"),
        ([*ok, run_item("a", "CopyJob", STATE_FAILED)], "99% healthy",
         "200 items"),
        ([run_item("a", state="none"), run_item("b", state=STATE_RUNNING)],
         "— healthy · 2 unknown", "2 items"),
        ([row("m"), run_item("a", state="none")], "100% healthy · 1 unknown",
         "2 items"),
        ([run_item("a", "Dataflow", STATE_FAILED)], "0% healthy", "1 item "),
    ]  # fmt: skip
    for rows, percent, count in cases:
        out = text(rows)
        assert percent in out and count in out, (percent, count)

    # No run, or no run that ended: never `✓` and in no table. An item with no
    # run is counted ONE time, on its own line, and not as unknown.
    never = run_item("Never", state="none")
    queued = run_item("Queued", "DataPipeline", STATE_RUNNING)
    assert blip.bucket(never) == blip.NEVER == "never run"
    assert blip.bucket(queued) == blip.UNKNOWN
    out = text([never, queued, row("Sales")])
    assert "✓ ok   1" in out and "Never" not in out and "Queued" not in out
    assert "✗ 0 failed · ⚠ 1 unknown · ○ 0 off · ✓ 1 ok" in out
    assert out.count("never run") == 1 and "3 items" in out
    lines = [
        # (the rows, the scope, the `never run` line or none)
        ([never, queued], "", "○ never run · 1 item › fs --json blip"),
        ([never, run_item("b", state="none")], "acme",
         "○ never run · 2 items › fs --json blip acme"),
        ([queued, row("Sales")], "", None),
        # A model with no refresh keeps the state it had: no line.
        ([replace(row("m", None), refresh=summarize(()), refresh_status="read")],
         "", None),
    ]  # fmt: skip
    for rows, scope, want in lines:
        got = [ln.strip() for ln in text(rows, scope=scope).splitlines()
               if "never run" in ln]  # fmt: skip
        assert got == ([want] if want else []), (rows, scope)
    # After the summary line, before the hint and the last line.
    out = text([never, drifted(row("Sales"))])
    marks = ("✗ 0 failed", "○ never run", HINT, "more in radar")
    places = [out.index(mark) for mark in marks]
    assert places == sorted(places), out


# -- the hint: exit 1 with an empty failed table ------------------------


def test_the_hint_names_the_command_that_shows_each_finding() -> None:
    drift, owner = drifted(row("Sales")), taken_over(row("Stock"))
    undated = row("Hours", STATE_OK, undated=True)
    three = taken_over(drifted(row("Sales", STATE_OK, undated=True)))
    fine, unread = row("Finance"), row("Hours", None)
    assert drift.findings == ("drift",)
    assert three.findings == ("undated_failure", "drift", "owner_drift")
    for made, finding in ((owner, "owner_drift"), (undated, "undated_failure")):
        assert made.findings == (finding,)
        assert fleet.apply_filters([made], blip.HINT_FILTERS) == [], "no filter"
    two_drifts = [drift, drifted(row("Stock")), fine, unread]
    assert len(fleet.apply_filters(two_drifts, blip.HINT_FILTERS)) == 2
    cases = [
        (two_drifts, "", [hint(2, BY_FILTER)]),
        ([drift, fine], "", [hint(1, BY_FILTER)]),
        ([owner, fine], "", [hint(1, BY_JSON)]),
        ([undated, fine], "", [hint(1, BY_JSON)]),
        # Both kinds print two lines with their own counts.
        ([drift, owner, undated, fine], "", [hint(1, BY_FILTER), hint(2, BY_JSON)]),
        # A row with three findings is one row on one line.
        ([three, fine], "", [hint(1, BY_FILTER)]),
        (
            [drift, owner],
            "acme/Sales",
            [hint(1, BY_FILTER, "acme/Sales"), hint(1, BY_JSON, "acme/Sales")],
        ),
        # No hint when the receipt lists a failure, or no row has a finding.
        ([failed(), drifted(row("Stock")), taken_over(row("Hours"))], "", []),
        ([row("Sales"), unread], "", []),
    ]
    for rows, scope, want in cases:
        assert hint_lines(text(rows, scope=scope)) == want, (rows, scope)
    assert blip.hints([]) == []
    assert hint(2, BY_FILTER) == (
        "⚠ 2 findings not on this receipt › fs blip --drift --anomaly"
    )
    assert hint(1, BY_JSON, "acme") == (
        "⚠ 1 finding not on this receipt › fs --json blip acme"
    )
    # After the summary line, before the last line.
    out = text(two_drifts)
    marks = ("✗ 0 failed", hint(2, BY_FILTER), "more in radar")
    places = [out.index(mark) for mark in marks]
    assert places == sorted(places), out


# -- the command --------------------------------------------------------


@pytest.fixture
def estate(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return estate_client


def run(*args: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "200"})


def dated_items() -> dict:
    """The recorded items plus one date field: each changed a moment ago."""
    items = copy.deepcopy(load_rest_fixture("items"))
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for item in items["value"]:
        item["lastUpdatedDate"] = stamp
    return items


def script_findings(estate, *, owner: str = OPERATOR, refreshes: str = "") -> None:
    """`dev` reads first (items, owners, one history), then `prod` items.

    The journal fixture holds one publish, for `Sales` in `prod`, days back. So
    with that journal `prod/Sales` has drift, and `dev/Sales` has what `owner`
    and `refreshes` give it.
    """
    owners = copy.deepcopy(load_rest_fixture("datasets"))
    for dataset in owners["value"]:
        dataset["configuredBy"] = owner
    estate.queue(200, body=dated_items())
    estate.queue(200, body=owners)
    estate.queue(200, body=load_rest_fixture(refreshes or "refresh_history"))
    estate.queue(200, body=dated_items())


def named(result) -> list[tuple[int, list[str]]]:
    """Each hint line as (its count, the arguments of the command it names)."""
    out = []
    for line in hint_lines(result.stdout):
        count = int(line.split()[1])
        out.append((count, shlex.split(line.split("› ", 1)[1])[1:]))
    return out


def rows_of(estate, args: list[str], **script) -> list[dict]:
    """The rows one named command shows, on the same fixture."""
    script_findings(estate, **script)
    extra = [] if "--json" in args else ["--json"]
    return json.loads(run(*extra, *args).stdout)["rows"]


def unfiltered(rows: list[dict]) -> list[dict]:
    """The rows with a finding that `--drift --anomaly` does not select."""
    return [
        made
        for made in rows
        if made["findings"] and not {"drift", "anomaly"} & set(made["findings"])
    ]


def test_blip_prints_the_receipt_from_one_fresh_read_every_time(estate) -> None:
    """One fresh read, no cache (ADR 0003 §5), by every name Blip answers to."""
    result = run("blip")
    assert result.exit_code == 0, result.output
    assert "B L I P" in result.stdout
    assert "LAST RUN" not in result.stdout
    assert HINT not in result.output, "no hint on exit zero"
    for args in (("blip",), ("acme",)):
        before = len(estate.requests)
        assert run(*args).exit_code == 0, args
        first = len(estate.requests) - before
        assert run(*args).exit_code == 0, args
        assert first and len(estate.requests) == before + 2 * first, args


def test_a_filter_prints_the_board_and_json_is_one_contract(estate) -> None:
    """The receipt has no drift or age column, so a filter prints the board."""
    for flags in (("--stale", "1"), ("--failed",)):
        result = run("blip", *flags)
        assert "LAST RUN" in result.stdout or "no item matched" in result.stdout
        assert "LAST REFRESH" not in result.stdout and "MODEL" not in result.stdout
        assert "B L I P" not in result.stdout
    receipt = json.loads(run("--json", "blip").stdout)
    board = json.loads(run("--json", "blip", "--stale", "1").stdout)
    assert receipt.keys() == board.keys()
    # The recorded refreshes are old, so the filter keeps every row that has
    # one: the same rows, in the same shape.
    kept = [row for row in receipt["rows"] if row in board["rows"]]
    assert kept == board["rows"] and kept


def test_blip_counts_the_rows_its_filter_command_selects(
    estate, seeded_journal
) -> None:
    script_findings(estate)
    result = run("blip")
    assert result.exit_code == 1, result.output
    assert "✗ 0 failed" in result.stdout
    assert hint_lines(result.stdout) == [hint(1, BY_FILTER)]
    ((count, args),) = named(result)
    assert args == ["blip", "--drift", "--anomaly"]
    assert len(rows_of(estate, args)) == count == 1
    # The exact command, as a person runs it: the board, with that row.
    script_findings(estate)
    board = run(*args)
    assert board.exit_code == 1
    assert "1 item(s)" in board.stdout
    # `--json` gets no hint key and no hint text.
    script_findings(estate)
    assert HINT not in run("--json", "blip").stdout


def test_blip_names_a_command_for_an_anomaly_and_for_an_owner_change(estate) -> None:
    script = {"refreshes": "refresh_history_anomaly"}
    script_findings(estate, **script)
    result = run("blip")
    assert result.exit_code == 1, result.output
    ((count, args),) = named(result)
    assert args == ["blip", "--drift", "--anomaly"]
    shown = rows_of(estate, args, **script)
    assert len(shown) == count == 1
    assert shown[0]["findings"] == ["anomaly"]
    # A finding no filter selects: the command it names shows the row.
    script = {"owner": ANOTHER}
    script_findings(estate, **script)
    result = run("blip")
    assert result.exit_code == 1, result.output
    assert hint_lines(result.stdout) == [hint(1, BY_JSON)]
    ((count, args),) = named(result)
    shown = unfiltered(rows_of(estate, args, **script))
    assert len(shown) == count == 1
    assert shown[0]["findings"] == ["owner_drift"]
    # The filters the other line names show none of these rows.
    assert rows_of(estate, ["blip", "--drift", "--anomaly"], **script) == []


def test_both_lines_keep_the_scope_and_count_what_they_name(
    estate, seeded_journal
) -> None:
    script = {"owner": ANOTHER}
    cases = [
        (("blip",), []),
        (("blip", "acme/Sales"), ["acme/Sales"]),
        (("blip", "acme"), ["acme"]),
        (("--profile", "acme", "blip"), ["acme"]),
    ]
    for typed, scope in cases:
        script_findings(estate, **script)
        result = run(*typed)
        assert result.exit_code == 1, (typed, result.output)
        (filtered, first), (rest, second) = named(result)
        assert first == ["blip", *scope, "--drift", "--anomaly"], typed
        assert second == ["--json", "blip", *scope], typed
        assert len(rows_of(estate, first, **script)) == filtered == 1, typed
        assert len(unfiltered(rows_of(estate, second, **script))) == rest == 1, typed


def test_blip_prints_no_hint_when_a_refresh_failed_or_on_exit_two(
    estate, seeded_journal
) -> None:
    script_findings(estate, owner=ANOTHER)
    estate.queue(200, body=load_rest_fixture("datasets"))
    estate.queue(200, body=load_rest_fixture("refresh_history_failed"))
    result = run("blip")
    assert result.exit_code == 1, result.output
    assert "✗ 1 failed" in result.stdout
    assert HINT not in result.output
    # Exit `2` leaves no row in scope, and the hint is made from rows alone.
    # The same fixture prints both lines without the scope, so a hint that did
    # not come from the rows in scope would print here.
    script_findings(estate, owner=ANOTHER)
    assert len(hint_lines(run("blip").stdout)) == 2
    script_findings(estate, owner=ANOTHER)
    result = run("blip", "acme/nope")
    assert result.exit_code == 2, result.output
    assert "B L I P" in result.stdout
    assert "no model and no run item named nope in scope." in result.output
    assert HINT not in result.output
