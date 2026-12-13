"""Live read gate — the maintainer's own tenant only (ADR §13).

Opt-in three times over: `pytest -m live` is excluded by the default addopts,
`FS_LIVE_PROFILE` must name a real profile, and `FS_LIVE_TENANT` must be
that profile's tenant id, typed out. A profile bound to any other tenant fails
the gate rather than running against it. Never runs in CI.

These reads are GETs. They perform no remote mutation, so the writes gate
(ADR §7) is not in play, and a `read_only` profile is a legitimate target.

Run:

    FS_LIVE_PROFILE=<own-profile> FS_LIVE_TENANT=<own-tenant> \
        uv run pytest -m live
"""

from __future__ import annotations

import pytest

from conftest import require_own_tenant_profile
from fabricsensei.core import budget as budget_ledger
from fabricsensei.fabric.client import FabricClient, RateBudget

pytestmark = pytest.mark.live

#: What one inventory pull is allowed to spend. The point of the gate is that a
#: whole-estate read stays comfortably inside a per-principal hourly allowance.
INVENTORY_BUDGET = 30

#: How many workspaces one pass walks. Bounded so the gate cannot turn into a
#: full-estate crawl on a large tenant.
WORKSPACE_SAMPLE = 5


@pytest.fixture
def live_profile():
    """The maintainer's own profile, or a skip. Never another tenant."""
    return require_own_tenant_profile()


def test_an_inventory_pull_stays_under_budget(live_profile) -> None:
    """One authenticated pass over the estate: workspaces, then their items."""
    budget_ledger.clear(live_profile.name)
    budget = RateBudget(profile=live_profile.name, limit=INVENTORY_BUDGET)

    walked = 0
    with FabricClient(live_profile, fresh=True, budget=budget) as client:
        workspaces = client.workspaces()
        assert workspaces.rows, "the account can see no workspace at all"
        assert workspaces.from_cache is False
        assert all(row.get("id") for row in workspaces.rows)

        for row in workspaces.rows[:WORKSPACE_SAMPLE]:
            items = client.items(row["id"])
            assert items.from_cache is False
            # An empty workspace is legitimate; a malformed row is not.
            assert all(item.get("id") and item.get("type") for item in items.rows)
            walked += 1

    spent = budget.spent()
    # One call per workspace list, plus one per workspace walked. More than
    # that means a read went out that this test did not ask for.
    assert spent == walked + 1
    assert budget.remaining() == INVENTORY_BUDGET - spent
    assert budget.remaining() > 0


def test_a_second_pass_is_served_from_cache(live_profile) -> None:
    """The cache is what keeps a repeated board render off the tenant."""
    with FabricClient(live_profile, fresh=True) as client:
        first = client.workspaces()

    before = RateBudget(profile=live_profile.name).spent()
    with FabricClient(live_profile) as client:
        cached = client.workspaces()
    after = RateBudget(profile=live_profile.name).spent()

    assert cached.from_cache is True
    assert cached.stale is False
    assert [row["id"] for row in cached.rows] == [row["id"] for row in first.rows]
    # A cache hit is a read that never reached the tenant, so it spent nothing.
    assert after == before
