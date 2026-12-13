"""Live fleet-board gate — the maintainer's own tenant only (ADR §13).

Opt-in three times over: `pytest -m live` is excluded by the default addopts,
`FS_LIVE_PROFILE` must name a real profile, and `FS_LIVE_TENANT` must be that
profile's tenant id, typed out. A profile bound to any other tenant fails the
gate rather than running against it. Never runs in CI.

Every call here is a GET, refresh history included: reading a history is not
triggering a refresh, and nothing in the board can mutate a tenant (ADR §7). A
client tenant is never a target of any kind.

Run:

    FS_LIVE_PROFILE=<own-profile> FS_LIVE_TENANT=<own-tenant> \
        uv run pytest -m live
"""

from __future__ import annotations

import pytest

from conftest import require_own_tenant_profile
from fabricsensei.core import fleet, refresh
from fabricsensei.fabric import estate

pytestmark = pytest.mark.live

#: How many workspaces one pass reads. Bounded so the gate cannot become a
#: full-estate crawl, and cannot spend a profile's whole rate budget.
WORKSPACE_SAMPLE = 2

#: How many models per workspace get a refresh-history read.
MODEL_SAMPLE = 3


@pytest.fixture
def live_profile():
    """The maintainer's own profile, or a skip. Never another tenant."""
    return require_own_tenant_profile()


def test_refresh_history_reads_or_degrades(live_profile) -> None:
    """A history the principal cannot read is `unavailable`, never empty."""
    listing = estate.list_workspaces(live_profile, fresh=True)
    assert listing.workspaces, "the account can see no workspace at all"
    seen = 0
    for workspace in listing.workspaces[:WORKSPACE_SAMPLE]:
        items = estate.list_items(live_profile, workspace.id, fresh=True)
        for item in fleet.publishable_models(items.items)[:MODEL_SAMPLE]:
            history = estate.list_refreshes(
                live_profile, workspace.id, item.id, fresh=True
            )
            assert history.status in (
                estate.REFRESH_READ,
                estate.REFRESH_UNAVAILABLE,
            )
            if history.status == estate.REFRESH_UNAVAILABLE:
                assert history.runs == ()
                assert history.notes
                continue
            assert all(
                run.state
                in (
                    refresh.STATE_OK,
                    refresh.STATE_FAILED,
                    refresh.STATE_RUNNING,
                    refresh.STATE_UNKNOWN,
                )
                for run in history.runs
            )
            seen += 1
    if not seen:
        pytest.skip("no semantic model with a readable history was sampled")


def test_a_board_row_never_claims_more_than_it_read(live_profile) -> None:
    """The honesty rule, on real data: an unknown column is never a finding."""
    if not live_profile.workspace_map:
        pytest.skip("the live profile links no workspace")
    name, workspace_id = sorted(live_profile.workspace_map.items())[0]
    items = estate.list_items(live_profile, workspace_id, fresh=True)
    rows = []
    for item in fleet.publishable_models(items.items)[:MODEL_SAMPLE]:
        history = estate.list_refreshes(
            live_profile, workspace_id, item.id, fresh=True
        )
        rows.append(
            fleet.BoardRow(
                profile=live_profile.name,
                workspace=name,
                workspace_id=workspace_id,
                model=item.name,
                item_id=item.id,
                refresh=(
                    refresh.summarize(history.runs)
                    if history.status == estate.REFRESH_READ
                    else None
                ),
                refresh_status=(
                    fleet.SOURCE_READ
                    if history.status == estate.REFRESH_READ
                    else fleet.SOURCE_UNAVAILABLE
                ),
                owner=item.owner,
                expected_owner=live_profile.microsoft_account or "",
                modified_utc=item.modified_utc,
            )
        )
    if not rows:
        pytest.skip("the linked workspace holds no semantic model")
    for row in rows:
        if "refresh" in row.unknowns:
            assert "refresh_failed" not in row.findings
            assert row.anomaly is False
        if "owner" in row.unknowns:
            assert "owner_drift" not in row.findings
        # A row with no finding and no unknown is the only row that may be OK.
        if row.health == fleet.HEALTH_OK:
            assert row.findings == ()
            assert row.unknowns == ()

    # The worst health is a health some row on this board actually has — not
    # merely one of the four legal words.
    worst = fleet.worst_health(rows)
    assert worst in {row.health for row in rows}
    if any(row.refresh_failed for row in rows):
        assert worst == fleet.HEALTH_FAIL
    elif all(row.health == fleet.HEALTH_OK for row in rows):
        assert worst == fleet.HEALTH_OK
