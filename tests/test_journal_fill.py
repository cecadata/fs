"""The journal fills: refresh history becomes activity rows.

Every read here goes through the recorded transport (`httpx.MockTransport`) and
a throwaway state database. No tenant is asked anything.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli.render import source_label
from fabricsensei.cli.tokens import GLYPH_FAIL, GLYPH_PASS, GLYPH_WARN
from fabricsensei.core import activity, checks
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core.config import state_path
from fabricsensei.core.profiles import ProfileStore
from fabricsensei.core.refresh import parse_refresh_history
from fabricsensei.fabric import estate as estate_reads
from fabricsensei.fabric.client import DEFAULT_CALL_LIMIT

runner = CliRunner()
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

PROD_WS = "00000000-0000-0000-0000-0000000000p0"
MODEL_ID = "dddddddd-1111-2222-3333-444444444444"
ITEMS = load_rest_fixture("items")
#: The workspace list a client reads once after a Power BI 401: is the
#: workspace a personal one? Here it is not, so the 401 stays the 401.
SHARED = {"value": [{"id": PROD_WS, "type": "Workspace"}]}
SWEEP = ("logs", "--sweep")
JSON_SWEEP = ("--json", "logs", "--sweep")
#: The calls a sweep may send from a full budget: the rest is Radar's reserve.
SWEEP_ROOM = DEFAULT_CALL_LIMIT - checks.FLOOR
#: A synthetic model name the secret guard reads as a token: 40 or more
#: letters, digits and underscores, in mixed case.
LONG_NAME = "Finance_Monthly_Reporting_Semantic_Model_v2_PROD"


@pytest.fixture
def estate(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    """The fixture profiles in a throwaway home, reading recorded responses."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    return estate_client


@pytest.fixture
def acme(estate):
    return ProfileStore.load().profiles["acme"]


def items_body(*names: str) -> dict:
    """A List Items body with one semantic model per name. Synthetic ids."""
    return {
        "value": [
            {
                "id": f"dddddddd-1111-2222-3333-44444444444{index}",
                "displayName": name,
                "description": "",
                "type": "SemanticModel",
            }
            for index, name in enumerate(names)
        ]
    }


def run(*args: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "200"})


def rows() -> list[activity.Event]:
    return activity.query(limit=None)


def read(estate, acme, fixture: str) -> estate_reads.RefreshListing:
    """One refresh-history read that the transport answers with `fixture`."""
    estate.queue(200, body=load_rest_fixture(fixture))
    return estate_reads.list_refreshes(
        acme, PROD_WS, MODEL_ID, fresh=True, model="Sales"
    )


def swept(estate, *answers: object, args=SWEEP, spent: int = 0, prod_only=False):
    """One sweep from a clean state: (result, its stderr notes).

    `answers` come before the recordings: a status code, or a 200 body.
    `spent` is the calls already in the budget. `prod_only` cuts acme to one
    linked workspace.
    """
    for leftover in state_path().parent.glob(state_path().name + "*"):
        leftover.unlink()
    estate.requests.clear()
    estate.scripted.clear()
    shutil.copy(FIXTURE_CONFIG, state_path().parent / "profiles.yml")
    if prod_only:
        store = ProfileStore.load()
        del store.profiles["acme"].workspace_map["dev"]
        store.save()
    for answer in answers:
        if isinstance(answer, int):
            estate.queue(answer, headers={"Retry-After": "600"})
        else:
            estate.queue(200, body=answer)
    for _ in range(spent):
        budget_ledger.record("acme", datetime.now(UTC))
    result = run(*args)
    return result, [note for note in result.stderr.splitlines() if note.strip()]


def swept_json(estate, *answers: object, **options):
    """`swept` with `--json`: (result, the body, its stderr notes)."""
    result, notes = swept(estate, *answers, args=JSON_SWEEP, **options)
    return result, json.loads(result.stdout), notes


# -- refresh history becomes rows ---------------------------------------


def test_refresh_history_becomes_external_rows_once(estate, acme) -> None:
    read(estate, acme, "refresh_history_types")
    first = rows()
    assert {e.detail["refresh_type"] for e in first} == {
        "Scheduled", "ViaApi", "OnDemand",
    }
    for event in first:
        assert event.action == activity.ACTION_REFRESH
        assert event.source == activity.SOURCE_EXTERNAL and event.inferred
        assert source_label(event.source) == "⚠ inferred"
        assert event.detail["basis"] == activity.BASIS_REFRESH_HISTORY == (
            "refresh history"
        )
    assert [e.detail["refresh_type"] for e in first if e.failed] == ["ViaApi"]
    read(estate, acme, "refresh_history_types")
    assert len(rows()) == len(first) == 3, "a second read adds no row"

    result = run("logs", "--action", "refresh")
    assert result.exit_code == 0, result.output
    assert "⚠ inferred" in result.stdout
    body = json.loads(run("--json", "logs", "--action", "refresh").stdout)
    assert {e["source"] for e in body["events"]} == {"external"}
    assert all(e["inferred"] for e in body["events"])

    # The query can leave the refresh-history rows out.
    publish = {
        "profile": "acme",
        "tenant_id": acme.tenant_id,
        "workspace_id": PROD_WS,
        "action": activity.ACTION_PUBLISH,
        "item_id": MODEL_ID,
    }
    activity.record(activity.Event(**publish, model="Sales"))
    activity.ingest_external(
        [
            activity.Event(
                **publish,
                source=activity.SOURCE_EXTERNAL,
                when=datetime(2026, 8, 1, tzinfo=UTC),
                detail={"basis": "modifiedDate"},
            )
        ]
    )
    assert len(rows()) == 5
    left = activity.query(limit=None, exclude_basis=activity.BASIS_REFRESH_HISTORY)
    assert len(left) == 2
    assert {e.action for e in left} == {activity.ACTION_PUBLISH}


def test_who_is_schedule_only_for_a_scheduled_run_and_disabled_is_no_run() -> None:
    identity = dict(profile="acme", tenant_id="t", workspace_id="w", item_id="i")
    runs = parse_refresh_history(load_rest_fixture("refresh_history_types")["value"])
    who = {
        e.detail["refresh_type"]: e.who
        for e in activity.refresh_events(runs, **identity, model="Sales")
    }
    assert who == {"Scheduled": "schedule", "ViaApi": None, "OnDemand": None}
    runs = parse_refresh_history(
        load_rest_fixture("refresh_history_disabled")["value"]
    )
    events = activity.refresh_events(runs, **identity)
    assert len(events) == 2
    assert {e.detail["result"] for e in events} == {"ok"}


def test_a_run_with_no_end_time_writes_no_row_until_it_ended(estate, acme) -> None:
    """Two reads of one history: the run is going, then it ended."""
    read(estate, acme, "refresh_history_running")
    going = "dddd0003-0000-0000-0000-000000000000"
    assert len(rows()) == 2
    assert going not in {e.detail["request_id"] for e in rows()}
    for _ in range(2):  # the second read of the ended run adds no row
        read(estate, acme, "refresh_history_ended")
        ended = [e for e in rows() if e.detail["request_id"] == going]
        assert len(rows()) == 3
        assert len(ended) == 1
        assert ended[0].detail["result"] == "ok"
        assert ended[0].when == datetime(2026, 8, 28, 9, 21, 30, tzinfo=UTC)


# -- every read writes --------------------------------------------------


def test_a_blip_read_writes_the_ended_runs_once_and_the_board_stays(estate) -> None:
    """The read that draws the board writes the rows. The board stays the same."""
    assert rows() == []
    before = json.loads(run("--json", "blip").stdout)  # drawn before the write
    first = rows()
    assert first
    assert {e.model for e in first} == {"Sales"}
    assert all(e.action == activity.ACTION_REFRESH for e in first)
    after = json.loads(run("--json", "blip").stdout)  # drawn with the rows stored
    assert run("blip").exit_code in (0, 1)
    assert len(rows()) == len(first)
    assert before["rows"] == after["rows"]
    for row in after["rows"]:
        assert row["last_activity"] is None
        assert row["changed"] is False


def test_a_radar_read_writes_the_ended_runs_once(estate, acme) -> None:
    from fabricsensei.cli.watch import load_history, load_workspace

    assert load_workspace(acme, "prod", PROD_WS, fresh=True).error == ""
    first = rows()
    assert len(first) == 2
    assert {e.model for e in first} == {"Sales"}
    assert load_workspace(acme, "prod", PROD_WS, fresh=True).error == ""
    assert load_history(acme, PROD_WS, MODEL_ID, model="Sales").read
    assert len(rows()) == 2


def test_a_journal_that_will_not_write_never_fails_the_read_and_blip_says_so(
    estate, acme, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise activity.ActivityError("no")

    monkeypatch.setattr(activity, "journal_refreshes", boom)
    listing = read(estate, acme, "refresh_history")
    assert listing.status == estate_reads.REFRESH_READ
    assert len(listing.runs) == 2
    assert listing.journal_gap == "ActivityError"
    # One note per workspace, in the notes Blip already prints.
    result = run("blip")
    notes = [n for n in result.stderr.splitlines() if "activity journal" in n]
    assert len(notes) == 2
    assert "not written for 1 of 1 model(s) — ActivityError" in notes[0]


def test_a_name_the_guard_refuses_costs_its_rows_only(estate) -> None:
    """A long model name trips the secret guard. The other rows are written."""
    estate.queue(200, body=items_body(LONG_NAME))
    result = run("blip")
    notes = [n for n in result.stderr.splitlines() if "activity journal" in n]
    assert len(notes) == 1
    assert "1 of 1 model(s) — a row looks like credential material" in notes[0]
    assert {e.model for e in rows()} == {"Sales"}

    result, _ = swept(estate, items_body(LONG_NAME))
    assert result.exit_code == 0, result.output
    assert "4 inferred row(s) read, 2 new, 2 refused." in result.stdout
    assert "2 row(s) not stored" in result.stderr
    assert {e.model for e in rows()} == {"Sales"}
    assert len(rows()) == 2


# -- the sweep ----------------------------------------------------------


def test_a_clean_sweep_writes_once_reads_with_get_and_counts_its_calls(
    estate,
) -> None:
    start = datetime(2000, 1, 1, tzinfo=UTC)
    result, notes = swept(estate)
    assert result.exit_code == 0, result.output
    assert "swept 2 workspace(s); 4 inferred row(s) read, 4 new." in result.stdout
    assert result.stderr == "", "no usage note on a plain sweep"
    assert {e.model for e in rows()} == {"Sales"} and len(rows()) == 4
    assert {request.method for request in estate.requests} == {"GET"}
    history = [r for r in estate.requests if r.url.path.endswith("/refreshes")]
    assert history
    for request in history:
        assert request.url.params["$top"] == str(estate_reads.SWEEP_HISTORY_TOP)
    assert not [r for r in estate.requests if "datasets" == r.url.path.split("/")[-1]]
    assert budget_ledger.spent_since("acme", start) == len(estate.requests) == 4
    second = json.loads(run(*JSON_SWEEP).stdout)
    assert second["sweep"]["written"] == 0
    assert len(rows()) == 4

    result, body, _ = swept_json(estate)
    assert result.exit_code == 0, result.output
    assert body["sweep"]["written"] == 4
    assert body["sweep"]["budget_spent"] is False
    assert len(body["sweep"]["workspaces"]) == 2

    # Zero runs is an answer. Zero models is an answer too.
    empty = {"value": []}
    result, notes = swept(estate, items_body("Sales"), empty, empty)
    assert result.exit_code == 0, result.output
    assert (
        f"{GLYPH_PASS} swept 2 workspace(s); 0 inferred row(s) read, 0 new."
        in result.stdout
    )
    assert notes == []


def test_a_bad_filter_is_refused_before_the_sweep_sends_a_request(estate) -> None:
    """Every filter is checked first. A typo costs no call and no budget."""
    start = datetime(2000, 1, 1, tzinfo=UTC)
    for flags in [
        ("--action", "refesh"),
        ("--source", "tenant"),
        ("--limit", "0"),
        ("--since", "-1"),
        ("--since", "nan"),
        ("--since", "inf"),
        ("--since", "1e12"),
    ]:
        result, notes = swept(estate, args=("logs", "acme", "--sweep", *flags))
        assert result.exit_code == 2, flags
        assert estate.requests == [] and estate.opened == [], flags
        assert budget_ledger.spent_since("acme", start) == 0, flags
        assert rows() == [], flags
        assert len(notes) == 1 and notes[0].startswith(GLYPH_FAIL), flags
        assert result.stdout == "", flags
    result, _ = swept(estate, args=(*JSON_SWEEP, "--limit", "0"))
    assert result.exit_code == 2
    assert set(json.loads(result.stdout)) == {"error", "unanswered", "schema_version"}
    assert estate.requests == []


def test_all_with_sweep_is_refused_with_one_line_and_no_request(estate) -> None:
    """A sweep reads one client. With `--all` it read the resolved client and
    printed every client's rows."""
    for args in [("logs", "--all", "--sweep"), ("logs", "--sweep", "--all")]:
        result, notes = swept(estate, args=args)
        assert result.exit_code == 2, args
        assert estate.requests == [] and estate.opened == [], args
        assert len(notes) == 1, args
        assert notes[0].startswith(f"{GLYPH_FAIL} `--all` and `--sweep`"), args
        assert result.stdout == "", args
    result, _ = swept(estate, args=(*JSON_SWEEP, "--all"))
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["unanswered"] == ["command"]
    assert set(body) == {"error", "unanswered", "schema_version"}
    assert "`--all` and `--sweep`" in body["error"]
    # Each half alone still answers.
    assert swept(estate, args=("logs", "--all"))[0].exit_code == 0
    assert swept(estate)[0].exit_code == 0


def test_a_workspace_linked_under_two_names_is_swept_once(estate) -> None:
    """An id is one id in any letter case."""
    for second in (PROD_WS, PROD_WS.upper()):
        swept(estate, args=("version",))  # a clean state, and no sweep yet
        store = ProfileStore.load()
        store.profiles["acme"].workspace_map["live"] = second
        store.save()
        result = run(*JSON_SWEEP)
        assert result.exit_code == 0, second
        sweep = json.loads(result.stdout)["sweep"]
        assert sweep["asked"] == 2, second
        folded = [workspace.casefold() for workspace in sweep["workspaces"]]
        assert folded.count(PROD_WS) == 1 and len(folded) == 2, second
        # One list and one history for each workspace, not for each name.
        assert len(estate.requests) == 4, second
        assert (sweep["added"], sweep["written"]) == (4, 4), second


def test_a_bad_export_target_is_refused_before_the_sweep(estate, tmp_path) -> None:
    """A folder, a path under a file, or a file that is there can hold no
    export. No call is spent."""
    held = tmp_path / "held.json"
    held.write_text("{}", encoding="utf-8")
    for target, code in [
        (tmp_path, 2),
        (held / "rows.json", 2),
        # A file that is there is never replaced.
        (held, 2),
        # A folder that is not there yet is made.
        (tmp_path / "new" / "rows.json", 0),
    ]:
        args = ("logs", "acme", "--sweep", "--export", str(target))
        result, notes = swept(estate, args=args)
        assert result.exit_code == code, target
        assert len(estate.requests) == (0 if code else 4), target
        if code:
            assert len(notes) == 1, target
            assert notes[0].startswith(f"{GLYPH_FAIL} export failed: "), target


def test_a_spent_budget_stops_the_sweep_and_keeps_the_rows_already_read(
    estate,
) -> None:
    result, notes = swept(estate, spent=DEFAULT_CALL_LIMIT)
    assert result.exit_code == 2
    assert estate.requests == [] and rows() == []
    assert len(notes) == 1
    assert "call budget spent" in notes[0] and "stopped after 0 of 2" in notes[0]
    assert notes[0].startswith(GLYPH_FAIL)
    assert GLYPH_PASS not in result.output

    # Spent between the two workspaces.
    result, body, notes = swept_json(estate, spent=SWEEP_ROOM - 2)
    assert result.exit_code == 0, result.output
    assert body["sweep"]["budget_spent"] is True
    assert body["sweep"]["written"] == 2
    assert len(estate.requests) == 2
    assert len(notes) == 1 and "stopped after 1 of 2" in notes[0]

    # Spent inside a workspace of two models, after the first history.
    result, body, notes = swept_json(
        estate, items_body("Sales", "Stock"), spent=SWEEP_ROOM - 2
    )
    assert result.exit_code == 0, result.output
    assert len(estate.requests) == 2
    assert body["sweep"]["budget_spent"] is True
    assert body["sweep"]["workspaces"] == []
    assert body["sweep"]["written"] == 2
    assert {e.model for e in rows()} == {"Sales"} and len(rows()) == 2
    assert len(notes) == 1 and "stopped after 0 of 2" in notes[0]


DEV_WS = "00000000-0000-0000-0000-0000000000d0"


def sweep_again(estate, *, spent: int = 0):
    """One more sweep on the state of the last one: the journal and the
    resume point stay, the budget starts from `spent`."""
    from fabricsensei.core.state import state

    estate.requests.clear()
    estate.scripted.clear()
    with state() as connection:
        connection.execute("DELETE FROM rate_spend")
        connection.commit()
    for _ in range(spent):
        budget_ledger.record("acme", datetime.now(UTC))
    result = run(*JSON_SWEEP)
    notes = [note for note in result.stderr.splitlines() if note.strip()]
    return result, json.loads(result.stdout), notes


def read_spaces(estate) -> list[str]:
    """The workspaces the sweep asked, in order, once each."""
    seen: list[str] = []
    for request in estate.requests:
        for workspace in (DEV_WS, PROD_WS):
            if workspace in request.url.path and workspace not in seen:
                seen.append(workspace)
    return seen


def resume_row() -> dict | None:
    from fabricsensei.core.state import state

    with state() as connection:
        row = connection.execute("SELECT * FROM sweep_resume").fetchone()
    return dict(row) if row else None


def test_a_sweep_the_budget_stopped_resumes_where_it_stopped(estate) -> None:
    """#184: a client that needs more than one hour's budget is swept over
    several runs, and not from the first workspace each time."""
    # Spent between the two workspaces: dev is read, prod is not.
    result, body, notes = swept_json(estate, spent=SWEEP_ROOM - 2)
    assert body["sweep"]["budget_spent"] is True
    assert body["sweep"]["workspaces"] == [DEV_WS]
    assert read_spaces(estate) == [DEV_WS]
    kept = resume_row()
    assert kept is not None and kept["profile"] == "acme"
    assert kept["next_workspace"] == PROD_WS

    # The next run starts at prod, reads it to the end, and the point goes.
    result, body, notes = sweep_again(estate)
    assert result.exit_code == 0, result.output
    assert read_spaces(estate) == [PROD_WS], "it did not start at the first"
    assert body["sweep"]["asked"] == 1
    assert body["sweep"]["workspaces"] == [PROD_WS]
    assert body["sweep"]["budget_spent"] is False
    assert any("resumed at acme/prod" in note for note in notes), notes
    assert any("1 of 2 workspace(s) left" in note for note in body["sweep"]["notes"])
    assert PROD_WS not in " ".join(notes), "a note names the workspace, not its id"
    assert resume_row() is None, "a full pass resets the point"

    # A full pass done: the run after it starts at the first workspace.
    result, body, notes = sweep_again(estate)
    assert read_spaces(estate) == [DEV_WS, PROD_WS]
    assert body["sweep"]["asked"] == 2
    assert not any("resumed" in note for note in notes)
    assert resume_row() is None


def test_a_stop_in_the_first_workspace_keeps_the_point_and_a_new_set_resets_it(
    estate,
) -> None:
    # Stopped before any call: the point is the first workspace, so the next
    # run reads every workspace and says nothing of a resume.
    result, body, notes = swept_json(estate, spent=SWEEP_ROOM)
    assert resume_row()["next_workspace"] == DEV_WS
    result, body, notes = sweep_again(estate)
    assert read_spaces(estate) == [DEV_WS, PROD_WS]
    assert not any("resumed" in note for note in notes)
    assert resume_row() is None

    # Stopped at prod, then the watch set changes: a third workspace is
    # linked. The kept point was for the old set, so the sweep starts at the
    # first workspace of the new one.
    swept_json(estate, spent=SWEEP_ROOM - 2)
    assert resume_row()["next_workspace"] == PROD_WS
    store = ProfileStore.load()
    store.profiles["acme"].workspace_map["test"] = (
        "00000000-0000-0000-0000-0000000000t0"
    )
    store.save()
    result, body, notes = sweep_again(estate)
    assert read_spaces(estate)[0] == DEV_WS
    assert body["sweep"]["asked"] == 3
    assert not any("resumed" in note for note in notes)


def test_the_point_is_the_first_workspace_the_sweep_did_not_reach(estate) -> None:
    """A stop in the run item pass holds its workspace and each after it: the
    next sweep starts at the first held one. A failed workspace was reached."""
    from fabricsensei.core import sweep as sweep_port

    ids = ["w-a", "w-b", "w-c", "w-d"]
    stopped = sweep_port.SweepResult(
        workspaces=("w-a",), failed_workspaces=("w-b",), stopped="budget"
    )
    sweep_port.keep_resume("acme", ids, ids, stopped)
    assert resume_row()["next_workspace"] == "w-c"
    assert sweep_port.resume_order("acme", ids) == ["w-c", "w-d"]
    # The same set in another order and letter case is the same set.
    assert sweep_port.resume_order("acme", ["W-D", "W-C", "w-b", "w-a"]) == [
        "W-C", "w-b", "w-a",
    ]
    assert sweep_port.resume_order("beta", ids) == ids, "one point per client"
    # A throttle keeps the point as the budget does.
    throttled = sweep_port.SweepResult(workspaces=("w-c",), stopped="throttled")
    sweep_port.keep_resume("acme", ids, ["w-c", "w-d"], throttled)
    assert sweep_port.resume_order("acme", ids) == ["w-d"]
    # A run that did not stop reached the last workspace.
    sweep_port.keep_resume("acme", ids, ["w-d"], sweep_port.SweepResult())
    assert resume_row() is None
    assert sweep_port.resume_order("acme", ids) == ids


def test_the_sweep_keeps_the_reserve_of_the_call_budget_that_radar_keeps(
    estate,
) -> None:
    """A full sweep of the recorded estate is 4 calls. It sends no call that
    takes the budget below the floor of Radar's checks, and a stop at the
    floor reads as a spent budget: the same line, the same `--json` key."""
    assert 0 < checks.FLOOR < DEFAULT_CALL_LIMIT
    start = datetime(2000, 1, 1, tzinfo=UTC)
    #: calls spent before the sweep → calls the sweep sends, it stopped.
    for spent, sent, stopped in [
        (0, 4, False),
        (SWEEP_ROOM - 5, 4, False),
        # The sweep ends on the floor exactly: it finished, so no stop.
        (SWEEP_ROOM - 4, 4, False),
        (SWEEP_ROOM - 3, 3, True),
        (SWEEP_ROOM - 1, 1, True),
        (SWEEP_ROOM, 0, True),
        # The last calls of the hour are Radar's.
        (DEFAULT_CALL_LIMIT - 1, 0, True),
        (DEFAULT_CALL_LIMIT, 0, True),
    ]:
        result, body, notes = swept_json(estate, spent=spent)
        row = (spent, sent, stopped)
        assert len(estate.requests) == sent, row
        assert body["sweep"]["budget_spent"] is stopped, row
        left = DEFAULT_CALL_LIMIT - budget_ledger.spent_since("acme", start)
        assert left == DEFAULT_CALL_LIMIT - spent - sent, row
        assert left >= min(checks.FLOOR, DEFAULT_CALL_LIMIT - spent), row
        assert [("call budget spent" in note) for note in notes] == (
            [True] if stopped else []
        ), row
        assert result.exit_code == (2 if stopped and sent < 2 else 0), row


def test_the_sweep_writes_the_runs_of_a_run_item_as_refresh_rows(estate) -> None:
    """A run of a notebook or a pipeline is a row in the shape of a refresh
    row: the same action, the same key, the same dedupe and the same reserve.
    The sweep reads one job history for each run item, after the models."""
    notebook, pipeline = "aaaaaaaa-aaaa-aaaa-aaaa-000000000001", (
        "aaaaaaaa-aaaa-aaaa-aaaa-000000000002"
    )
    listed = {
        "value": [
            *ITEMS["value"],
            {"id": notebook, "displayName": "Nightly Load", "type": "Notebook"},
            {"id": pipeline, "displayName": "Orders Ingest", "type": "DataPipeline"},
        ]
    }
    model_runs = load_rest_fixture("refresh_history")
    # The inventory sorts by type: the pipeline is read before the notebook.
    kinds = ("pipeline", "notebook")
    jobs = [load_rest_fixture(f"job_instances_{name}") for name in kinds]
    result, body, notes = swept_json(
        estate, listed, model_runs, *jobs, prod_only=True
    )
    assert result.exit_code == 0 and notes == [], result.output
    paths = [request.url.path.rsplit("/", 1)[-1] for request in estate.requests]
    assert paths == ["items", "refreshes", "instances", "instances"]
    assert {request.method for request in estate.requests} == {"GET"}
    # 2 refreshes of the model, 4 runs of the notebook, 2 of the pipeline.
    sweep = body["sweep"]
    assert (sweep["added"], sweep["written"], sweep["refused"]) == (8, 8, 0)
    assert sweep["workspaces"] == [PROD_WS] and sweep["failed_workspaces"] == []
    stored = {item: [e for e in rows() if e.item_id == item] for item in (
        MODEL_ID, notebook, pipeline)}  # fmt: skip
    assert [len(found) for found in stored.values()] == [2, 4, 2]
    for item, kind, name in ((notebook, "Notebook", "Nightly Load"),
                             (pipeline, "DataPipeline", "Orders Ingest")):  # fmt: skip
        for event in stored[item]:
            assert event.action == activity.ACTION_REFRESH == "refresh", name
            assert event.source == activity.SOURCE_EXTERNAL and event.inferred
            assert event.detail["basis"] == activity.BASIS_JOB_HISTORY == "job history"
            assert (event.detail["item_type"], event.model) == (kind, name)
            # `schedule` or nothing: the job history names no person.
            scheduled = event.detail["refresh_type"] == "Scheduled"
            assert event.who == ("schedule" if scheduled else None), name
            assert sorted(event.detail) == sorted(
                ["basis", "item_type", "result", "refresh_type", "request_id",
                 "started", "duration_s"]
            ), "the keys of a refresh row, and the type"  # fmt: skip
    assert "item_type" not in stored[MODEL_ID][0].detail
    assert [e.detail["result"] for e in stored[pipeline]] == ["failed", "ok"]
    assert [e.failed for e in stored[pipeline]] == [True, False]
    # The failure text of the tenant is not stored, as for a refresh.
    assert "source table" not in json.dumps([e.to_dict() for e in rows()])

    # A second sweep reads the same rows and writes none of them again.
    for answer in (listed, model_runs, *jobs):
        estate.queue(200, body=answer)
    again = json.loads(run(*JSON_SWEEP).stdout)["sweep"]
    assert (again["added"], again["written"]) == (8, 0) and len(rows()) == 8

    # The print and the filters draw a run in the columns a refresh has.
    printed = run("logs", "acme", "--failed")
    assert printed.exit_code == 1
    head = next(line for line in printed.stdout.splitlines() if "WHEN" in line)
    assert head.split() == [
        "WHEN", "PROFILE", "MODEL", "ACTION", "SOURCE", "WHO", "DETAIL",
    ]  # fmt: skip
    (line,) = [text for text in printed.stdout.splitlines() if "Orders Ingest" in text]
    assert line.split()[2:] == [
        "acme", "Orders", "Ingest", "refresh", "⚠", "inferred", "schedule", "40s",
        "·", "✗", "failed",
    ]  # fmt: skip
    named = json.loads(run("--json", "logs", "acme/Nightly Load").stdout)
    assert named["count"] == 4
    assert {event["action"] for event in named["events"]} == {"refresh"}

    # A job history that does not read is a note. The workspace still counts
    # as read while one history in it answered, and as failed when none did.
    table = [
        # (the answers after the item list, exit code, the notes of the sweep)
        ((model_runs, 403, jobs[1]), 0,
         ["acme/prod: run history unavailable for 1 of 2 run item(s) — "
          "GET instances, status 403"]),
        ((401, SHARED, jobs[0], 403), 0,
         ["acme/prod: refresh history unavailable for 1 of 1 model(s) — "
          "GET refreshes, status 401",
          "acme/prod: run history unavailable for 1 of 2 run item(s) — "
          "GET instances, status 403"]),
        ((401, SHARED, 403, 403), 2,
         ["acme/prod: refresh history unavailable for 1 of 1 model(s) — "
          "GET refreshes, status 401",
          "acme/prod: run history unavailable for 2 of 2 run item(s) — "
          "GET instances, status 403"]),
        # 429 on a job history: the sweep stops, and the model's rows stay.
        ((model_runs, 429), 0, None),
    ]  # fmt: skip
    for answers, code, want in table:
        result, body, _ = swept_json(estate, listed, *answers, prod_only=True)
        assert result.exit_code == code, answers
        if want is None:
            assert body["sweep"]["throttled"] is True and len(rows()) == 2
            assert len(estate.requests) == 3, "no call after the throttle"
            continue
        assert body["sweep"]["notes"] == want, answers
        assert body["sweep"]["read_nothing"] is (code == 2), answers
        assert body["sweep"]["failed_workspaces"] == ([PROD_WS] if code else [])


def test_no_model_loses_a_call_of_the_sweep_to_a_run_item(estate) -> None:
    """Two passes: the models of every workspace, then the run items. The run
    item pass stops where Blip stops: the reserve, and one more read of the
    models (2 workspaces and 2 models: 10 + 2 x 2 + 2 = 16 calls)."""
    keep = checks.keep(2, 2)
    assert keep == checks.FLOOR + 2 * 2 + 2 == 16
    start = datetime(2000, 1, 1, tzinfo=UTC)

    def listed(kind: str, name: str) -> dict:
        item = {"id": "aaaaaaaa-aaaa-aaaa-aaaa-000000000001", "displayName": name,
                "type": kind}  # fmt: skip
        return {"value": [*ITEMS["value"], item]}

    model_runs = load_rest_fixture("refresh_history")
    answers = (
        # The first pass, `dev` then `prod`. Then the run items, in that order.
        listed("DataPipeline", "Orders Ingest"), model_runs,
        listed("Notebook", "Nightly Load"), model_runs,
        load_rest_fixture("job_instances_pipeline"),
        load_rest_fixture("job_instances_notebook"),
    )  # fmt: skip
    order = ["items", "refreshes", "items", "refreshes", "instances", "instances"]
    room = DEFAULT_CALL_LIMIT - keep
    table = [
        # (calls spent before, calls sent, rows written, run item pass stopped)
        (0, 6, 4 + 2 + 4, False),
        (room - 6, 6, 4 + 2 + 4, False),
        # One job history fits above the 16 calls, then the pass stops.
        (room - 5, 5, 4 + 2, True),
        (room - 4, 4, 4, True),
        # Room for 4 calls above the reserve of Radar: every model of both
        # workspaces is read, and no run item takes one of the 4.
        (SWEEP_ROOM - 4, 4, 4, True),
    ]
    for spent, sent, written, stopped in table:
        result, body, notes = swept_json(estate, *answers, spent=spent)
        row = (spent, sent)
        paths = [r.url.path.rsplit("/", 1)[-1] for r in estate.requests]
        assert paths == order[:sent], row
        assert result.exit_code == 0, row
        sweep = body["sweep"]
        assert (sweep["written"], sweep["budget_spent"]) == (written, stopped), row
        # A workspace whose run items were not read is not swept: the one the
        # pass stopped in, and each one after it. It did not fail either.
        whole = sent - 4 if stopped else 2
        assert len(sweep["workspaces"]) == whole, row
        assert sweep["failed_workspaces"] == [], row
        models = {e.workspace_id for e in rows() if "item_type" not in e.detail}
        assert len(models) == 2, "the models of both workspaces are in the journal"
        left = DEFAULT_CALL_LIMIT - budget_ledger.spent_since("acme", start)
        if not stopped:
            assert notes == [], row
            continue
        # A run item never takes the budget under the 16 calls.
        assert left == DEFAULT_CALL_LIMIT - spent - sent, row
        assert left >= min(keep, DEFAULT_CALL_LIMIT - spent - 4), row
        assert notes == [
            f"{GLYPH_WARN} run items not read in {6 - sent or 2} of 2 workspace(s) "
            f"— the budget keeps {keep} calls: the reserve, and one more read of "
            "the models. Run it again later."
        ], row


def test_a_sweep_that_read_nothing_is_exit_two(estate) -> None:
    """Rule: the sweep exit codes. Nothing answered, or a named column."""
    # The backend has no usage source, and the caller named that column.
    views = (*SWEEP, "--action", "views")
    result, _ = swept(estate, args=views)
    assert result.exit_code == 2
    assert "usage views unavailable" in result.stderr
    assert estate.requests == [] and rows() == []
    result, _ = swept(estate, args=("--json", *views))
    assert json.loads(result.stdout)["unanswered"] == ["views"]
    assert estate.requests == []

    # Every history call answers 403, in both workspaces.
    result, notes = swept(estate, ITEMS, 403, ITEMS, 403)
    assert result.exit_code == 2
    unread = [n for n in notes if "refresh history" in n]
    assert len(unread) == 2
    for note in unread:
        assert "unavailable for 1 of 1 model(s) — GET refreshes, status 403" in note
    assert f"{GLYPH_FAIL} sweep read nothing" in result.stderr
    assert GLYPH_PASS not in result.output
    assert "https://" not in result.stderr
    assert rows() == []

    # One linked workspace, nine models, each history call answers 401.
    nine = items_body(*(f"Model {n}" for n in range(9)))
    acme_sweep = ("logs", "acme", "--sweep")
    result, _ = swept(
        estate, nine, 401, SHARED, *[401] * 8, args=acme_sweep, prod_only=True
    )
    assert result.exit_code == 2, result.output
    assert f"{GLYPH_PASS} swept" not in result.output
    assert (
        f"{GLYPH_FAIL} sweep read nothing — none of the 1 workspace(s) gave a "
        "readable history (GET refreshes, status 401)."
    ) in result.stderr
    assert (
        f"{GLYPH_WARN} acme/prod: refresh history unavailable for 9 of 9 "
        "model(s) — GET refreshes, status 401"
    ) in result.stderr
    assert PROD_WS not in result.output
    assert rows() == []

    result, _ = swept(
        estate, items_body("Sales", "Stock"), 401, SHARED, 401,
        args=("--json", *acme_sweep), prod_only=True,
    )
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["unanswered"] == ["sweep"]
    assert body["sweep"]["workspaces"] == []
    assert body["sweep"]["failed_workspaces"] == [PROD_WS]
    assert body["sweep"]["read_nothing"] is True
    assert body["sweep"]["notes"] == [
        "acme/prod: refresh history unavailable for 2 of 2 model(s) — "
        "GET refreshes, status 401"
    ]

    # A `200` item list with no row array is not "zero models": the workspace
    # was not read. `{"value": []}` is a real empty list (the clean sweep).
    result, body, notes = swept_json(estate, {"items": []}, {"value": "none"})
    assert result.exit_code == 2
    assert len(estate.requests) == 2
    assert body["unanswered"] == ["sweep"]
    assert body["sweep"]["workspaces"] == []
    assert len(body["sweep"]["failed_workspaces"]) == 2
    assert body["sweep"]["notes"] == [
        "acme/dev: metadata unreadable (RestError)",
        "acme/prod: metadata unreadable (RestError)",
    ]
    assert "status 200" not in result.stderr
    assert f"{GLYPH_FAIL} sweep read nothing" in notes[0]
    # The same for a history: unread, never "no run".
    result, body, _ = swept_json(estate, ITEMS, {"runs": []}, prod_only=True)
    assert result.exit_code == 2
    assert body["sweep"]["notes"] == [
        "acme/prod: refresh history unavailable for 1 of 1 model(s) — "
        "GET refreshes, no row list"
    ]
    assert rows() == []

    # 429 on the first model: no call to another model or workspace.
    result, body, notes = swept_json(estate, items_body("Sales", "Stock"), 429)
    assert result.exit_code == 2
    assert len(estate.requests) == 2
    assert body["sweep"]["throttled"] is True
    assert body["unanswered"] == ["sweep"]
    assert len(notes) == 1
    assert "throttled the sweep" in notes[0] and "600s" in notes[0]
    assert rows() == []


def test_a_part_blind_sweep_is_exit_zero_and_says_what_is_missing(estate) -> None:
    """Rule: the sweep exit codes. A partial answer is a clean run with a note."""
    result, notes = swept(estate, ITEMS, 401, args=("logs", "acme", "--sweep"))
    assert result.exit_code == 0, result.output
    assert (
        f"{GLYPH_PASS} swept 1 of 2 workspace(s); 2 inferred row(s) read, 2 new."
        in result.stdout
    )
    assert notes == [
        f"{GLYPH_WARN} acme/dev: refresh history unavailable for 1 of 1 "
        "model(s) — GET refreshes, status 401"
    ]

    result, body, notes = swept_json(estate, ITEMS, 403)
    assert result.exit_code == 0, result.output
    assert len(body["sweep"]["failed_workspaces"]) == 1
    assert len(body["sweep"]["workspaces"]) == 1
    assert body["sweep"]["written"] == 2
    assert "unavailable for 1 of 1 model(s)" in result.stderr

    # One model of two is blind: the workspace still counts as read.
    result, body, notes = swept_json(estate, items_body("Sales", "Stock"), 403)
    assert result.exit_code == 0, result.output
    assert len(body["sweep"]["workspaces"]) == 2
    assert body["sweep"]["failed_workspaces"] == []
    assert body["sweep"]["written"] == 4
    assert {e.model for e in rows()} == {"Stock", "Sales"}
    assert len(notes) == 1
    assert "unavailable for 1 of 2 model(s) — GET refreshes, status 403" in notes[0]

    # Names from `workspace_map`, never a raw workspace id, in every note.
    result, _ = swept(estate, ITEMS, 403, 404, args=("logs", "acme", "--sweep"))
    assert "acme/dev: refresh history unavailable" in result.stderr
    assert "acme/prod: metadata unreadable" in result.stderr
    for workspace_id in ProfileStore.load().profiles["acme"].workspace_map.values():
        assert workspace_id not in result.stdout
        assert workspace_id not in result.stderr
