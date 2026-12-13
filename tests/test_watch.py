"""The reads Radar runs on a worker thread (`cli/watch.py`), with no screen.

Every read goes through the recorded transport, so no socket is opened and no
tenant is reached (ADR 0001 §11, §13). The old tree screen is gone.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from conftest import load_rest_fixture
from fabricsensei.core import board
from fabricsensei.core.profiles import ProfileStore

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"
REPORTS = (200, load_rest_fixture("reports"))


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


def load(estate, acme, *answers: tuple[int, dict]):
    """One workspace load: the three lists as recorded, then `answers`."""
    from fabricsensei.cli.watch import load_workspace

    lists = [(200, load_rest_fixture(name)) for name in ("items", "datasets")]
    for status, body in [*lists, *answers]:
        estate.queue(status, body=body)
    result = load_workspace(acme, "prod", PROD_WS)
    assert not estate.scripted, "every scripted answer was asked for"
    return result


def test_load_workspace_degrades_a_blind_history_to_a_warning(estate, acme) -> None:
    """A `401` on the refresh endpoint is one unreadable row, not a failure.
    The row says `⚠`, which is never `✓` (ADR 0001 §6)."""
    result = load(estate, acme, REPORTS, (401, {}))
    assert result.error == ""
    model = next(row for row in result.rows if row.is_model)
    assert model.unread
    assert board.state_glyph(model) == "⚠"
    # No health for a history that would not read — absent, never an empty one.
    assert model.item_id not in result.health


def test_load_workspace_reports_a_model_that_never_refreshed(estate, acme) -> None:
    result = load(estate, acme, REPORTS, (200, {"value": []}))
    model = next(row for row in result.rows if row.is_model)
    assert model.state is None
    assert board.state_glyph(model) == "⚠"


@pytest.mark.parametrize("mine", [False, True])
def test_a_load_asks_whether_the_workspace_is_personal_once(
    estate, acme, monkeypatch: pytest.MonkeyPatch, mine: bool
) -> None:
    """Once per load, not once per row: each ask opened the snapshot store
    (#273). Every row of the load carries the one answer."""
    from fabricsensei.cli.watch import load_workspace
    from fabricsensei.fabric.client import FabricClient

    asked: list[str] = []

    def is_personal(self, workspace_id: str) -> bool:
        asked.append(workspace_id)
        return mine

    monkeypatch.setattr(FabricClient, "is_personal", is_personal)
    result = load_workspace(acme, "prod", PROD_WS)
    assert len(result.rows) >= 2
    assert asked == [PROD_WS]
    assert {row.personal for row in result.rows} == {mine}


def test_load_workspace_stamps_each_report_with_the_model_it_reads(
    estate, acme
) -> None:
    """One reports call per workspace is the whole report → model join."""
    from fabricsensei.cli.watch import load_workspace

    result = load_workspace(acme, "prod", PROD_WS)
    assert result.reports_read is True
    model = next(row for row in result.rows if row.is_model)
    report = next(row for row in result.rows if row.is_report)
    assert report.dataset_id == model.item_id
    names = [row.name for row in board.reports_on(result.rows, model.item_id)]
    assert names == ["Sales Overview"]
    assert board.parent_model(result.rows, report) is model


def test_a_reports_call_that_fails_degrades_one_line_not_the_tree(
    estate, acme
) -> None:
    """A principal who can list items and not reports still gets every row."""
    result = load(estate, acme, (403, {}))
    assert result.error == ""
    assert result.reports_read is False
    assert len(result.rows) == 2
    assert all(row.dataset_id == "" for row in result.rows)
