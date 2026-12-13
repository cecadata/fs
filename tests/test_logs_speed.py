"""The Logs screen at 20,000 journal rows (#184).

100 models with 8 refreshes a day make 24,000 rows in the 30-day window. A
sort, a filter and the first fill must each feel instant there: under 0.3 s on
a laptop. The cost rules hold that, and they do not depend on the machine: a
fill makes the words of the rows on screen only, measures no cell, and adds
the rows in one pass. A wall-clock bound is a fact of the machine, so no test
holds one.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from textual.widgets import DataTable

from conftest import settle
from fabricsensei.cli.screens import host, logs
from fabricsensei.core import activity
from fabricsensei.core.profiles import ProfileStore

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
SIZE = (160, 44)
NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
TENANT = "11111111-2222-3333-4444-555555555555"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"
ROWS = 20_000
MODELS = 100


def many_events(n: int = ROWS) -> list[activity.Event]:
    """`n` refreshes of `MODELS` models over the window, some failed."""
    step = timedelta(days=29) / n
    out = []
    for i in range(n):
        m = i % MODELS
        out.append(
            activity.Event(
                profile="acme",
                tenant_id=TENANT,
                workspace_id=PROD_WS,
                action=activity.ACTION_REFRESH,
                source=activity.SOURCE_EXTERNAL,
                when=NOW - step * (i + 1),
                model=f"Model {m:03d}",
                item_id=f"dddddddd-0000-0000-0000-{m:012d}",
                who="schedule" if i % 3 else None,
                detail={
                    "basis": activity.BASIS_REFRESH_HISTORY,
                    "result": "failed" if i % 17 == 0 else "ok",
                    "duration_s": 60 + i % 300,
                },
            )
        )
    return out


@pytest.fixture(scope="module")
def journal_rows() -> list[activity.Event]:
    return many_events()


@pytest.fixture
def big_journal(
    config_home: Path, monkeypatch: pytest.MonkeyPatch, journal_rows
) -> Path:
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    activity.ingest_external(journal_rows)
    return config_home


def app() -> host.ScreenApp:
    profiles = list(ProfileStore.load().profiles.values())
    return host.ScreenApp(lambda: logs.LogsScreen(profiles, clock=lambda: NOW))


async def test_a_fill_draws_measures_and_adds_only_what_it_must(
    big_journal: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[str] = []
    measured: list[int] = []
    added: list[int] = []
    words = logs.cell_text
    measure = logs.Cell.__rich_measure__
    add_row = DataTable.add_row

    def counted_words(kind, row, width, now):
        made.append(kind)
        return words(kind, row, width, now)

    def counted_measure(self, console, options):
        measured.append(1)
        return measure(self, console, options)

    def counted_add(self, *cells, **kw):
        added.append(1)
        return add_row(self, *cells, **kw)

    monkeypatch.setattr(logs, "cell_text", counted_words)
    monkeypatch.setattr(logs.Cell, "__rich_measure__", counted_measure)
    monkeypatch.setattr(DataTable, "add_row", counted_add)
    async with app().run_test(size=SIZE) as pilot:
        await settle(pilot)
        screen = pilot.app.screen
        table = screen.query_one(logs.EventTable)
        assert table.row_count == ROWS
        on_screen = len(logs.KINDS) * table.size.height
        model = screen.all_rows[0].model_key

        def a_filter() -> None:
            screen.set_filter("model", model, "Model 000")

        steps = (screen.refill, screen.action_next_sort, screen.action_reverse)
        for step in (*steps, a_filter):
            screen._read_journal()  # new rows: no cell of a past fill is kept
            made.clear()
            step()
            await settle(pilot)
            # The rows on screen, and a few the table renders around them.
            assert 0 < len(made) <= on_screen * 2, step
            made.clear()
            step()
            await settle(pilot)
            # The same rows again: the words of the cells drawn before are kept.
            assert len(made) <= on_screen * 2, step
        assert measured == [], "a fixed-width column needs no measure"
        assert added == [], "the rows go in one pass, not one add_row each"
        # What is drawn is what the old cells drew.
        first = [cell.plain.strip() for cell in table.get_row_at(0)]
        assert first[2] == "refresh" and first[3].startswith("Model ")
