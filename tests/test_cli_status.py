"""`fs blip` — the fleet board, and the receipt over the same reads.

Every read goes through the recorded transport (ADR §11, §13). The honest cases
are the ones to hold: a column with no source renders unknown, an unknown never
becomes a finding, and a filter nobody could evaluate is an exit `2`.
"""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from conftest import has_banner, load_rest_fixture
from fabricsensei.cli import app, hoist_root_options
from fabricsensei.cli import status as status_cmd
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import fleet, refresh
from fabricsensei.fabric import estate as estate_mod
from fabricsensei.fabric.client import call_of, short_call

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

#: Rich sizes its tables from `COLUMNS`; the runner's 80 truncates every cell.
WIDE_TERMINAL = {"COLUMNS": "200"}

TENANT = "11111111-2222-3333-4444-555555555555"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"

#: A state filter prints the board (ADR 0004 §7). The recorded refreshes are
#: old, so this one matches every model that has a refresh.
BOARD = ("blip", "--stale", "1")
GLYPHS = ("✓", "✗", "⚠")


@pytest.fixture
def estate(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    """The fixture profiles in a throwaway home, reading recorded responses."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return estate_client


def run(*args: str, **env: str):
    return runner.invoke(app, list(args), env={**WIDE_TERMINAL, **env})


def payload(*args: str) -> dict:
    result = run("--json", *args)
    assert result.stdout.strip(), result.output
    return json.loads(result.stdout)


def body(*rows: dict) -> dict:
    return {"value": list(rows)}


def recorded(name: str) -> list[dict]:
    return copy.deepcopy(load_rest_fixture(name)["value"])


@pytest.fixture
def solo(estate, config_home: Path):
    """One profile with one linked workspace, so scripting is unambiguous."""
    (config_home / "profiles.yml").unlink()
    created = run(
        "clients", "add", "solo", "--tenant-id", TENANT,
        "--account", "operator@example.invalid", "--workspace", f"prod={PROD_WS}",
    )  # fmt: skip
    assert created.exit_code == 0, created.output
    assert run("clients", "use", "solo").exit_code == 0
    return estate


def script(estate, *, items="items", owners="datasets", refreshes=("refresh_history",)):
    """Queue one board's reads in call order: items, owners, one history per model.

    A name is a recording, a list is rows, a number is a refusal.
    """
    for answer in (items, owners, *refreshes):
        if isinstance(answer, int):
            estate.queue(answer, body={})
        else:
            rows = recorded(answer) if isinstance(answer, str) else answer
            estate.queue(200, body=body(*rows))


def ask(estate, *args: str, **reads):
    """Script one board, run it under `--json`, and prove every read was used."""
    script(estate, **reads)
    result = run("--json", *args)
    assert estate.scripted == [], (args, reads)
    return result, json.loads(result.stdout)


# -- the board ----------------------------------------------------------


def test_the_printed_board_and_the_pipe(estate) -> None:
    """A filter prints the board; a pipe gets no banner, no ANSI and never JSON."""
    board = run(*BOARD)
    assert board.exit_code == 1, board.output
    for column in (
        "CLIENT", "ITEM", "TYPE", "LAST RUN", "DURATION", "DRIFT", "OWNER",
        "LAST PUBLISH", "LAST ACTIVITY", "Sales", "→ fs ",
    ):  # fmt: skip
        assert column in board.output, column
    # A redirect is not a request for the machine contract.
    with pytest.raises(json.JSONDecodeError):
        json.loads(board.stdout)

    for env in ({}, {"NO_COLOR": "1"}):
        plain = run("blip", **env)
        assert plain.exit_code == 0, env
        assert "no linked workspace" in plain.output, env
        assert not has_banner(plain.stdout), env
        assert "\x1b[" not in plain.output, env
        # `NO_COLOR` strips ANSI only: the glyphs are content (ADR §5).
        assert any(glyph in plain.output for glyph in GLYPHS), env


def test_a_terminal_gets_the_banner_and_no_color_keeps_it(estate, forced_tty) -> None:
    assert run("blip").stdout.startswith("fs · blip  ·  acme")
    result = run("blip", NO_COLOR="1")
    assert result.stdout.startswith("fs · blip  ·  acme")
    assert "\x1b[" not in result.stdout
    assert any(glyph in result.stdout for glyph in GLYPHS)


def test_json_is_a_contract_wherever_it_is_typed(estate, forced_tty) -> None:
    """`--json` is a root option; an operator types it at the end of the line."""
    for command in (
        ("--json", "blip"), ("blip", "--json"), ("logs", "--json"),
        ("ws", "list", "--json"), ("ws", "items", "prod", "--json"),
        ("clients", "list", "--json"), ("version", "--json"),
    ):  # fmt: skip
        result = run(*command)
        assert "No such option" not in result.output, command
        assert not has_banner(result.stdout), command
        board = json.loads(result.stdout)
        assert board, command
        if "blip" in command:
            assert board["schema"] == 1
            assert set(board) >= {
                "schema", "scope", "filters", "count", "counts", "worst",
                "provenance", "rows", "unreadable", "unanswered", "next_command",
                "next_reason",
            }, command  # fmt: skip


def test_the_rows_and_the_scope_grammar(estate) -> None:
    """`acme` links two workspaces; `beta` links none. A report is not a row."""
    board = payload("blip")
    assert {row["workspace"] for row in board["rows"]} == {"dev", "prod"}
    assert {row["model"] for row in board["rows"]} == {"Sales"}

    assert {row["profile"] for row in payload("acme")["rows"]} == {"acme"}
    # The scope grammar and a hoisted mode flag work in the same line.
    scoped = json.loads(run("acme/Sales", "--json").stdout)
    assert (scoped["scope"]["model"], scoped["count"]) == ("Sales", 2)
    hoisted = json.loads(run("blip", "--profile", "acme", "--json").stdout)
    assert {row["profile"] for row in hoisted["rows"]} == {"acme"}

    empty = payload("blip", "--drift")
    assert empty["count"] == 0
    assert empty["next_command"] == "fs blip"
    assert "drop the filters" in empty["next_reason"]


def test_the_exit_codes_of_a_scope(estate) -> None:
    #: args → exit code, the `unanswered` of `--json`, a word the print holds.
    table = [
        (("acme/Nope",), 2, ["model"], ""),
        (("acme/Nope",), 2, None, "no model and no run item named Nope in scope."),
        (("blip", "nosuch"), 2, None, ""),
        (("blip", "acme/"), 2, None, ""),
        (("blip", "--profile", "nosuch"), 2, None, ""),
        # An estate that answered nothing exits 2, in the print and in `--json`.
        (("--profile", "beta", "blip"), 2, None, ""),
        (("--profile", "beta", "blip"), 2, ["estate"], ""),
        # The scope fallback must not swallow a mistyped subcommand.
        (("porfile",), 2, None, "porfile"),
        (("blip", "--help"), 0, None, "--failed"),
    ]
    for args, code, unanswered, word in table:
        result = run(*(["--json"] if unanswered else []), *args)
        assert result.exit_code == code, args
        assert word in result.output, args
        if unanswered:
            assert json.loads(result.stdout)["unanswered"] == unanswered, args


def test_a_machine_with_no_profile_says_what_to_run(config_home: Path) -> None:
    result = run("blip")
    assert result.exit_code == 2
    assert "fs connect" in result.output


# -- refresh, anomaly, and the exit codes -------------------------------


def test_each_history_reads_as_its_own_state(solo) -> None:
    _, board = ask(solo, "blip")
    assert board["rows"][0]["refresh"]["state"] == "ok"
    assert board["rows"][0]["refresh"]["duration_seconds"] == 391.0

    # Trim the successful run off the recording and the newest one failed.
    _, board = ask(solo, "blip", refreshes=(recorded("refresh_history")[1:],))
    assert board["rows"][0]["health"] == board["worst"] == "fail"
    assert "refresh_failed" in board["rows"][0]["findings"]

    result, board = ask(solo, "blip", refreshes=("refresh_history_anomaly",))
    row = board["rows"][0]
    assert row["refresh"]["anomaly"] is True and "anomaly" in row["findings"]
    assert (board["worst"], result.exit_code) == ("warn", 1)

    # A status the board cannot map never renders healthy.
    result, board = ask(solo, "blip", refreshes=("refresh_history_unknown_status",))
    row = board["rows"][0]
    assert (row["refresh"]["status"], row["refresh"]["answered"]) == ("read", False)
    assert "refresh" in row["unknown"] and row["health"] != "ok"
    assert row["refresh"]["undated_failures"] == 1
    assert "undated_failure" in row["findings"]
    assert "cannot be ordered" in result.stderr
    assert result.exit_code == 1

    # Live probe 2026-09-07: a schedule somebody switched off is answered.
    _, board = ask(solo, "blip", refreshes=("refresh_history_disabled",))
    row = board["rows"][0]
    assert (row["refresh"]["state"], row["refresh"]["answered"]) == ("disabled", True)
    assert "refresh" not in row["unknown"] and row["findings"] == []

    # A 401 on the refresh endpoint is unknown, not a failure.
    _, board = ask(solo, "blip", refreshes=(401,))
    row = board["rows"][0]
    assert row["refresh"]["status"] == "unavailable" and "refresh" in row["unknown"]
    assert (row["findings"], row["health"]) == ([], "unknown")

    _, board = ask(solo, "blip", owners=403)
    row = board["rows"][0]
    assert row["owner"] is None and row["owner_drift"] is None
    assert "owner" in row["unknown"]


def test_the_exit_codes_of_a_filter(solo) -> None:
    two = [
        {"id": "aaaa1111-1111-2222-3333-444444444444", "displayName": "Alpha",
         "type": "SemanticModel"},
        *recorded("items"),
    ]  # fmt: skip
    split = {"items": two, "refreshes": ("refresh_history", 401)}
    reports = [row for row in recorded("items") if row["type"] == "Report"]
    #: args, the reads → exit code, the `unanswered` of `--json`.
    table = [
        (("blip", "--failed"), {"refreshes": (401,)}, 2, ["failed"]),
        # Alpha reads fine and Sales does not: a scoped model is not rescued
        # by another model's answer, and the readable one answers normally.
        (("solo/Sales", "--failed"), split, 2, ["failed"]),
        (("solo/Alpha", "--failed"), split, 0, []),
        # "Nothing to board" is not "nothing could be read".
        (("blip",), {"items": reports, "owners": [], "refreshes": ()}, 0, []),
    ]
    for args, reads, code, unanswered in table:
        result, board = ask(solo, *args, **reads)
        assert result.exit_code == code, (args, reads)
        assert board["unanswered"] == unanswered, (args, reads)
        if args[0] == "solo/Alpha":
            assert board["scope"]["in_scope"] == 1
        if not reads["refreshes"]:
            assert board["rows"] == []
            assert any("nothing to board" in note for note in board["notes"])

    # Without `--json`: a filter that matched exits 1, one that did not exits 0.
    script(solo, refreshes=("refresh_history_anomaly",))
    matched = run("blip", "--anomaly")
    assert matched.exit_code == 1 and "avg" in matched.stdout, matched.output
    script(solo, refreshes=("refresh_history_anomaly",))
    missed = run("blip", "--failed")
    assert missed.exit_code == 0 and "no item matched" in missed.stdout
    script(solo, refreshes=("refresh_history_anomaly",))
    receipt = run("blip")
    assert receipt.exit_code == 1 and "not on this receipt" in receipt.stdout
    script(solo, refreshes=("refresh_history_failed",))
    receipt = run("blip")
    assert receipt.exit_code == 1, receipt.output
    assert "✗ 1 failed" in receipt.stdout
    assert "The credentials provided" in receipt.stdout
    script(solo, refreshes=("refresh_history_failed",))
    board = run("blip", "--failed")
    assert board.exit_code == 1, board.output
    assert "LAST RUN" in board.stdout and "Sales" in board.stdout
    script(solo, refreshes=("refresh_history_disabled",))
    assert "○ schedule off" in run(*BOARD).stdout


def test_the_disabled_cells_name_the_state_and_measure_nothing() -> None:
    """The tenant stamps a disabled row's start and end identically, so `0s`
    would be a lie: DURATION is the empty-but-known em dash."""
    off = fleet.BoardRow(
        profile="solo",
        workspace="prod",
        workspace_id=PROD_WS,
        model="Sales",
        refresh=refresh.summarize(
            refresh.parse_refresh_history(recorded("refresh_history_disabled"))
        ),
        refresh_status=fleet.SOURCE_READ,
    )
    assert status_cmd.refresh_cell(off) == "○ schedule off"
    assert status_cmd.duration_cell(off) == "—"


# -- call notes: short form, no URL -------------------------------------

#: The three calls Blip makes for one workspace, in the order it makes them,
#: and the note that names each when it fails.
BLIP_CALLS = {
    "items": (0, "solo/prod: could not be read — GET items, status {status}"),
    "datasets": (
        1,
        "solo/prod: owners unavailable (GET datasets, status {status}) — "
        "the OWNER column is unknown, not empty.",
    ),
    "refreshes": (
        2,
        "solo/prod: refresh history unavailable for 1 of 1 model(s) — "
        "GET refreshes, status {status}",
    ),
}


def script_refusal(estate, call: str, status: int) -> str:
    """One call answers `status`, the others answer as recorded."""
    place, note = BLIP_CALLS[call]
    answers = [recorded("items"), recorded("datasets"), recorded("refresh_history")]
    for index, rows in enumerate(answers):
        if index == place:
            # A request id is a diagnostic the short form drops with the URL.
            estate.queue(status, headers={"RequestId": "abc-123"}, body={})
            if call == "items":
                break
        else:
            estate.queue(200, body=body(*rows))
    return note.format(status=status)


def test_a_blip_note_names_the_call_and_holds_no_url(solo) -> None:
    for case in [(call, status) for call in BLIP_CALLS for status in (403, 404)]:
        note = script_refusal(solo, *case)
        printed = run("blip")
        assert "B L I P" in printed.stdout, case
        assert note in " ".join(printed.stderr.split()), case
        for text in (printed.stdout, printed.stderr):
            for part in ("https://", PROD_WS, "abc-123"):
                assert part not in text, case

        script_refusal(solo, *case)
        result = run("--json", "blip")
        board = json.loads(result.stdout)
        said = board["notes"] + [
            f"{row['scope']}: could not be read — {row['detail']}"
            for row in board["unreadable"]
        ]
        assert note in said, case
        assert "https://" not in result.stdout + result.stderr, case
        assert not any(PROD_WS in line or "abc-123" in line for line in said), case
        assert solo.scripted == [], case


def test_a_row_whose_history_did_not_read_is_in_unreadable(solo) -> None:
    """Dogfood (#87): every row was `unknown` and `unreadable` was empty. A
    row whose history the tenant refused is one entry now, by its place."""
    script_refusal(solo, "refreshes", 403)
    board = json.loads(run("--json", "blip").stdout)
    assert board["rows"][0]["refresh"]["status"] == "unavailable"
    assert board["unreadable"] == [
        {"scope": "solo/prod/Sales", "detail": "GET refreshes, status 403"}
    ]
    assert solo.scripted == []
    # A history that read is no entry.
    assert json.loads(run("--json", "blip").stdout)["unreadable"] == []


def test_a_throttled_owner_read_keeps_its_wait(solo) -> None:
    """The real client's own 429 message, through the real note.

    The throttle stops the model reads of the client that are left: the
    history is not asked for, and its note says why."""
    solo.queue(200, body=body(*recorded("items")))
    solo.queue(429, headers={"Retry-After": "86400"}, body={})
    solo.queue(200, body=body(*recorded("refresh_history")))
    assert payload("blip")["notes"] == [
        "solo/prod: owners unavailable (GET datasets, status 429, wait 86400s) — "
        "the OWNER column is unknown, not empty.",
        "solo/prod: refresh history unavailable for 1 of 1 model(s) — "
        "GET refreshes, throttled",
    ]
    assert len(solo.requests) == 2 and len(solo.scripted) == 1, "no call after it"


def test_a_busy_call_ledger_ends_blip_with_exit_2_and_no_traceback(
    solo, monkeypatch
) -> None:
    """Another `fs` holds the ledger file. No call is made, the workspace is
    not read, and the command says so: exit 2, never a traceback and exit 1."""

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(budget_ledger, "state", locked)
    for args in (("--json", "blip"), ("blip",)):
        solo.requests.clear()
        result = run(*args)
        assert result.exit_code == 2, result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output, args
        assert "the call ledger is busy" in " ".join(result.output.split()), args
        assert "database is locked" not in result.output, args
        assert solo.requests == [], args


HOST = "api.example.invalid"
GROUP =f"https://{HOST}/v1.0/myorg/groups/{PROD_WS}"
MODEL_ID = "dddddddd-1111-2222-3333-444444444444"
LONG = f"GET {GROUP}/datasets/{MODEL_ID}/refreshes"
ITEMS = f"{GROUP}/items"

#: message → its short form. Each message shape `fabric/client.py` raises, one
#: it does not, and every shape a URL was seen in.
SHORT = [
    (f"{LONG} failed, status 403, requestid=abc", "GET refreshes, status 403"),
    (
        f"acme: refresh_history: {LONG} failed, status 500",
        "acme: refresh_history: GET refreshes, status 500",
    ),
    # A path that ends on an id never prints the id.
    (f"GET {GROUP} failed, status 404", "GET call, status 404"),
    ("datasets: no snapshot yet", "datasets: no snapshot yet"),
    (f"{LONG} failed after 3 attempts, status 503", "GET refreshes, status 503"),
    (
        f"{LONG} failed, status 429, retry-after=120 — it asked for 120s, "
        "longer than this client waits",
        "GET refreshes, status 429, wait 120s",
    ),
    (f"{LONG} failed, status 429", "GET refreshes, status 429"),
    (f"{LONG} stayed throttled after 3 attempts", "GET refreshes, throttled"),
    (f"{LONG} returned a body that is not JSON", "GET refreshes, not JSON"),
    (f"{LONG} failed (ConnectTimeout)", "GET refreshes, timeout"),
    (f"{LONG} failed (ReadTimeout)", "GET refreshes, timeout"),
    (f"{LONG} failed (ConnectError)", "GET refreshes, no connection"),
    (f"{LONG} failed (NetworkError)", "GET refreshes, no connection"),
    (f"{LONG} failed (RemoteProtocolError)", "GET refreshes, failed"),
    (f"{LONG} said [red]free text[/] 12345 in no list", "GET refreshes, failed"),
    # The cause comes from the same call as the name.
    (
        f"GET {ITEMS} failed (ConnectError); then GET {GROUP}/datasets failed, "
        "status 500",
        "GET items, no connection",
    ),
    (f"get {ITEMS} failed, status 403", "GET items, status 403"),
    (f"GET  {ITEMS} failed, status 403", "GET items, status 403"),
    (f"GET\t{ITEMS} failed, status 403", "GET items, status 403"),
    (
        f"see {ITEMS} first: GET {GROUP}/datasets failed, status 403",
        "see [url] first: GET datasets, status 403",
    ),
    (f"look at {ITEMS}?sig=SECRET&x=1 now", "look at [url] now"),
    (f"a {ITEMS} b HTTP://{HOST}/y?sig=SECRET", "a [url] b [url]"),
    (f"budget {ITEMS}", "budget [url]"),
    (f"({ITEMS})", "([url]"),
    (f"GET {ITEMS}?sig=SECRET failed, status 403", "GET items, status 403"),
]

#: Texts of 5 MB that a slow pattern would hang on.
VERY_LONG = [
    "x" * 5_000_000,
    " " * 5_000_000,
    "GET " * 1_250_000,
    f"https://{HOST}/a?sig=SECRET " * 150_000,
    f"GET https://{HOST}/" + "a" * 5_000_000,
    "GET" + " " * 5_000_000 + f"https://{HOST}/items",
    f"GET https://{HOST}/items " + "(" * 5_000_000,
]


def test_a_short_call_keeps_one_cause_and_no_url() -> None:
    for message, short in SHORT:
        assert short_call(message) == short, message
        # No scheme, host, id or query string is left.
        for part in ("://", HOST, PROD_WS, MODEL_ID, "SECRET", "?"):
            assert part not in short, message
    assert call_of("datasets: no snapshot yet") == ""
    assert call_of(f"owners unavailable for x: {LONG} failed, status 401") == (
        "GET refreshes, status 401"
    )
    assert call_of(SHORT[15][0]) == "GET items, no connection"

    for number, text in enumerate(VERY_LONG):
        start = time.perf_counter()
        out = short_call(text)
        assert time.perf_counter() - start < 2, number
        assert "://" not in out and HOST not in out, number


def test_the_owners_note_names_the_owner_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another read's note in the same listing never names the owners call."""
    listing = estate_mod.ItemListing(
        workspace_id=PROD_WS,
        owner_status=estate_mod.OWNERS_UNAVAILABLE,
        owner_detail="datasets: no snapshot yet",
        notes=(
            f"owners unavailable for {PROD_WS}: datasets: no snapshot yet",
            f"items: GET {GROUP}/items failed, status 500",
        ),
    )
    monkeypatch.setattr(estate_mod, "list_items", lambda *a, **k: listing)
    collection = status_cmd.Collection()
    status_cmd._collect_workspace(
        collection,
        profile=SimpleNamespace(name="acme"),
        workspace="prod",
        workspace_id=PROD_WS,
        client=object(),
        index={},
        journal_status=fleet.SOURCE_READ,
    )
    assert collection.notes == [
        "acme/prod: owners unavailable — the OWNER column is unknown, not empty."
    ]


# -- the journal columns ------------------------------------------------


def test_the_journal_feeds_the_publish_and_activity_columns(
    estate, seeded_journal
) -> None:
    rows = {row["workspace"]: row for row in payload("blip")["rows"]}
    assert rows["prod"]["last_publish"]["action"] == "publish"
    assert rows["prod"]["last_activity"]["action"] == "views"
    assert rows["prod"]["changed"] is True
    # A workspace with no journal rows reads unknown.
    assert rows["dev"]["last_publish"] is None
    assert "drift" in rows["dev"]["unknown"]
    changed = payload("blip", "--changed")
    assert {row["workspace"] for row in changed["rows"]} == {"prod"}


def test_collect_leaves_its_clients_open_for_the_caller_to_join(estate) -> None:
    """Cache-first: the paint comes before the join. `close()` joins the
    background revalidation, so `collect()` must not close its own clients."""
    from fabricsensei.cli.context import AppContext
    from fabricsensei.core.profiles import ProfileStore

    store = ProfileStore.load()
    context = AppContext(store=store, profile=None, origin="none", json_mode=False)
    collection = status_cmd.collect(context, [store.get("acme")], fresh=False)
    try:
        assert collection.clients, "collect() must hand its clients back open"
        assert collection.rows
    finally:
        collection.close()
    assert collection.clients == []
    # Idempotent: a `finally` may call it after the normal path already did.
    collection.close()


# -- root options, typed after the subcommand ---------------------------


def test_the_hoist_moves_root_options_and_nothing_else() -> None:
    """Past `--` a token is data. A workspace named `--json` is a bad name."""
    literal = ["ws", "items", "--", "--json", "--profile", "acme"]
    for argv, want in [
        (["ws", "items", "prod", "--json"], ["--json", "ws", "items", "prod"]),
        (["blip", "-p", "acme"], ["-p", "acme", "blip"]),
        (["blip", "-pacme"], ["-pacme", "blip"]),
        (["blip", "--profile=acme"], ["--profile=acme", "blip"]),
        (["blip", "--failed"], ["blip", "--failed"]),
        (literal, literal),
    ]:
        assert hoist_root_options(argv) == want, argv
