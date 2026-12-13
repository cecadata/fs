"""Inventory parsing and the reconcile audit — one test per finding kind."""

from __future__ import annotations

import unicodedata
from pathlib import Path

from conftest import load_rest_fixture
from fabricsensei.core import inventory
from fabricsensei.core.pbip import LocalItem

OPERATOR = "operator@example.invalid"
MISSING, EXTRA = inventory.FINDING_MISSING, inventory.FINDING_EXTRA
DUPLICATE = inventory.FINDING_DUPLICATE


def local(name: str, item_type: str = "Report", *, inferred: bool = False) -> LocalItem:
    path = Path("/repo") / name
    return LocalItem(name=name, type=item_type, path=path, inferred=inferred)


def cloud(name: str, item_type: str = "Report", *, item_id: str = "", owner=None):
    item_id = item_id or f"id-{name}-{item_type}"
    return inventory.ItemInfo(
        id=item_id, name=name, type=item_type, workspace_id="ws-1", owner=owner
    )


def reconcile(local=(), cloud=(), **kwargs) -> inventory.AuditResult:
    return inventory.audit(workspace="prod", local=local, cloud=cloud, **kwargs)


def test_recorded_rows_parse_to_named_rows() -> None:
    parsed = inventory.parse_workspaces(load_rest_fixture("workspaces")["value"])
    assert [w.name for w in parsed] == ["Operations", "Sales"]
    assert all(w.id and w.capacity_id for w in parsed)
    assert inventory.parse_workspaces([{"displayName": "Nameless"}]) == ()
    items = load_rest_fixture("items")["value"]
    assert inventory.type_counts(inventory.parse_items(items)) == {
        "Report": 1,
        "SemanticModel": 1,
    }
    spaced = [{"id": "x", "displayName": " Sales ", "type": "Report"}]
    assert inventory.parse_items(spaced)[0].name == "Sales"


def test_owners_are_merged_onto_semantic_models_by_id() -> None:
    owners = inventory.parse_owners(load_rest_fixture("datasets")["value"])
    parsed = inventory.parse_items(
        load_rest_fixture("items")["value"], workspace_id="ws-1", owners=owners
    )
    by_type = {item.type: item for item in parsed}
    assert by_type["SemanticModel"].owner == OPERATOR
    # The items API does not carry `configuredBy`, and the datasets API does
    # not list reports — so a report's owner is unknown, not empty.
    assert by_type["Report"].owner is None
    # An id that matches on any other type is a collision: an owner attached
    # there would invent drift on an item whose owner was never read.
    collision = [{"id": "shared-id", "displayName": "Sales", "type": "Report"}]
    parsed = inventory.parse_items(collision, owners={"shared-id": OPERATOR})
    assert parsed[0].owner is None


def test_a_matching_estate_reconciles_clean() -> None:
    result = reconcile([local("Sales")], [cloud("Sales")])
    assert result.findings == ()
    assert result.counts == dict.fromkeys(inventory.FINDINGS, 0)
    # The JSON shape carries every kind even at zero.
    payload = reconcile().to_dict()
    assert set(payload["counts"]) == set(inventory.FINDINGS)
    assert payload["findings"] == []
    # macOS hands back decomposed names; a tenant hands back composed ones.
    # Derived rather than typed, so the two forms are provably different.
    composed = unicodedata.normalize("NFC", "Café Sales")
    decomposed = unicodedata.normalize("NFD", composed)
    assert decomposed != composed
    assert inventory.normalize_name(decomposed) == composed
    model, shouted = [local("Sales", "SemanticModel")], "OPERATOR@example.invalid"
    clean = {  # what the audit deliberately does not claim
        "matching is case-insensitive": ([local("sales")], cloud("Sales"), None),
        "a lakehouse is no forgotten project": ((), cloud("Bronze", "Lakehouse"), None),
        "NFC: not missing and extra": ([local(decomposed)], cloud(composed), None),
        # `None` means the tenant did not say. Absence is not a mismatch (ADR §6).
        "an unknown owner": (model, cloud("Sales", "SemanticModel"), OPERATOR),
        "owner case": (model, cloud("Sales", "SemanticModel", owner=shouted), OPERATOR),
    }
    for label, (here, there, owner) in clean.items():
        assert reconcile(here, [there], expected_owner=owner).findings == (), label


def test_a_mismatch_is_one_missing_and_one_extra() -> None:
    """The rename case: local says `Sales`, the tenant still holds `Sale`."""
    renamed = reconcile([local("Sales")], [cloud("Sale")])
    assert (renamed.counts[MISSING], renamed.counts[EXTRA]) == (1, 1)
    assert renamed.of_kind(MISSING)[0].name == "Sales"
    assert renamed.of_kind(EXTRA)[0].name == "Sale"
    retyped = reconcile([local("Sales")], [cloud("Sales", "SemanticModel")])
    assert (retyped.counts[MISSING], retyped.counts[EXTRA]) == (1, 1)
    inferred = reconcile([local("Sales", inferred=True)])
    assert ".platform" in inferred.of_kind(MISSING)[0].detail
    # A tenant that spells the type differently must not silently drop `extra`.
    assert reconcile(cloud=[cloud("Sales", "semanticmodel")]).counts[EXTRA] == 1
    assert inventory.is_publishable("REPORT") is True
    assert inventory.is_publishable("Lakehouse") is False


def test_a_duplicate_is_reported_once_and_folds_case() -> None:
    """`Sales` and `SALES` publish to one item; a case-sensitive check misses it."""
    for twin in ("Sales", "SALES"):
        there = [cloud("Sales", item_id="id-1"), cloud(twin, item_id="id-2")]
        duplicate = reconcile([local("Sales")], there).of_kind(DUPLICATE)
        assert len(duplicate) == 1, twin
        assert duplicate[0].item_id == "id-1, id-2", twin
    # The same collision one step earlier — found before a deploy finds it.
    here = [local("Sales"), local("Sales")]
    duplicate = reconcile(here, [cloud("Sales")]).of_kind(DUPLICATE)
    assert len(duplicate) == 1
    assert "local projects" in duplicate[0].detail
    assert duplicate[0].local_path
    folded = reconcile([local("Sales"), local("SALES")])
    assert len(folded.of_kind(DUPLICATE)) == 1


def test_owner_drift_names_both_owners() -> None:
    result = reconcile(
        [local("Sales", "SemanticModel")],
        [cloud("Sales", "SemanticModel", owner="someone.else@example.invalid")],
        expected_owner=OPERATOR,
    )
    drift = result.of_kind(inventory.FINDING_OWNER_DRIFT)
    assert len(drift) == 1
    assert "someone.else@example.invalid" in drift[0].detail
    assert OPERATOR in drift[0].detail
    assert result.owner_checked is True
