"""Live `fs ws` gate — the maintainer's own tenant only (ADR §13).

Opt-in three times over: `pytest -m live` is excluded by the default addopts,
`FS_LIVE_PROFILE` must name a real profile, and `FS_LIVE_TENANT` must be that
profile's tenant id, typed out. A profile bound to any other tenant fails the
gate rather than running against it. Never runs in CI.

These are GETs. Nothing here mutates a tenant, so the writes gate (ADR §7) is
not in play and a `read_only` profile is a legitimate target. A client tenant
is never a target of any kind.

Run:

    FS_LIVE_PROFILE=<own-profile> FS_LIVE_TENANT=<own-tenant> \
        uv run pytest -m live
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import require_own_tenant_profile
from fabricsensei.core import inventory
from fabricsensei.core.pbip import LocalItem
from fabricsensei.fabric import estate

pytestmark = pytest.mark.live

#: How many workspaces one pass inventories. Bounded so the gate cannot become
#: a full-estate crawl on a large tenant.
WORKSPACE_SAMPLE = 3


@pytest.fixture
def live_profile():
    """The maintainer's own profile, or a skip. Never another tenant."""
    return require_own_tenant_profile()


def test_workspaces_parse_into_named_rows(live_profile) -> None:
    listing = estate.list_workspaces(live_profile, fresh=True)
    assert listing.workspaces, "the account can see no workspace at all"
    assert all(workspace.id for workspace in listing.workspaces)
    assert listing.provenance.from_cache is False


def test_items_read_with_owners_or_degrade(live_profile) -> None:
    """A tenant that will not answer the datasets API must still inventory."""
    listing = estate.list_workspaces(live_profile, fresh=True)
    for workspace in listing.workspaces[:WORKSPACE_SAMPLE]:
        items = estate.list_items(live_profile, workspace.id, fresh=True)
        assert items.owner_status in (
            estate.OWNERS_AVAILABLE,
            estate.OWNERS_UNAVAILABLE,
        )
        # An empty workspace is legitimate; a malformed row is not.
        assert all(item.id and item.type for item in items.items)


def test_an_audit_against_an_empty_repo_reports_only_extras(live_profile) -> None:
    """The reconcile runs end to end against real rows, and claims nothing else.

    With no local project every publishable item is `extra` and nothing is
    `missing`. That is the shape the audit must hold on real data.
    """
    listing = estate.list_workspaces(live_profile, fresh=True)
    workspace = listing.workspaces[0]
    items = estate.list_items(live_profile, workspace.id, fresh=True)
    result = inventory.audit(
        workspace=workspace.name,
        workspace_id=workspace.id,
        local=(),
        cloud=items.items,
        expected_owner=live_profile.microsoft_account,
    )
    assert result.counts[inventory.FINDING_MISSING] == 0
    publishable = [
        item for item in items.items if item.type in inventory.PUBLISHABLE_TYPES
    ]
    assert result.counts[inventory.FINDING_EXTRA] == len(publishable)


def test_a_local_name_that_matches_reconciles_clean(live_profile) -> None:
    """One real item, mirrored as a local project, must produce no finding."""
    listing = estate.list_workspaces(live_profile, fresh=True)
    for workspace in listing.workspaces[:WORKSPACE_SAMPLE]:
        items = estate.list_items(live_profile, workspace.id, fresh=True, owners=False)
        publishable = [
            item for item in items.items if item.type in inventory.PUBLISHABLE_TYPES
        ]
        if not publishable:
            continue
        target = publishable[0]
        local = [
            LocalItem(
                name=item.name, type=item.type, path=Path(f"{item.name}.{item.type}")
            )
            for item in publishable
        ]
        result = inventory.audit(
            workspace=workspace.name, local=local, cloud=[target] + publishable[1:]
        )
        assert result.counts[inventory.FINDING_MISSING] == 0
        assert result.counts[inventory.FINDING_EXTRA] == 0
        return
    pytest.skip("no publishable item in the sampled workspaces")
