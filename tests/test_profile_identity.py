"""One client name, one identity: tenant ids, overwrites and repo links.

A tenant id is a GUID on add and on load. An overwrite that moves a client
name to another tenant or account takes the old folder links off, and the old
sign-in goes once the new profile is saved. On a Mac a link typed in other
letter case is the same folder.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.core import secrets
from fabricsensei.core.config import ensure_config_dir, profiles_path
from fabricsensei.core.profiles import (
    Profile,
    ProfileError,
    ProfileStore,
    derive_token_cache_name,
    is_tenant_id,
)
from fabricsensei.fabric import tenant as tenant_lookup

runner = CliRunner()

TENANT_A = "11111111-2222-3333-4444-555555555555"
TENANT_B = "99999999-8888-7777-6666-555555555555"
ACCOUNT = "operator@example.invalid"
OTHER = "someone@example.invalid"


def make(name: str = "acme", **overrides: object) -> Profile:
    fields: dict[str, object] = {
        "name": name,
        "tenant_id": TENANT_A,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": ACCOUNT,
    }
    return Profile(**{**fields, **overrides})  # type: ignore[arg-type]


def add(*args: str):
    return runner.invoke(app, ["clients", "add", *args], catch_exceptions=False)


# -- the tenant id is a GUID -------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["common", "organizations", "../x", "a|b", "", " ",
     "00000000-0000-0000-0000-000000000000",
     "11111111-2222-3333-4444-55555555555", "1111-2222-3333"],
)  # fmt: skip
def test_a_tenant_that_is_not_a_guid_is_refused(value: str) -> None:
    assert not is_tenant_id(value)
    with pytest.raises(ProfileError, match="not a GUID"):
        make(tenant_id=value.strip() or "x").validate()


def test_the_rule_is_the_same_as_the_typed_tenant_check() -> None:
    for value in ("common", "../x", TENANT_A, TENANT_A.upper(), f" {TENANT_B} "):
        try:
            tenant_lookup.clean_tenant_id(value)
            typed = True
        except ValueError:
            typed = False
        assert is_tenant_id(value) is typed, value


def test_clients_add_refuses_a_tenant_that_is_not_a_guid() -> None:
    result = add("acme", "--tenant-id", "common", "--account", ACCOUNT)
    assert result.exit_code == 2
    assert "not a GUID" in result.output
    assert not profiles_path().exists()


def write_legacy(tenant: str) -> None:
    ensure_config_dir()
    entry = {
        "tenant_id": tenant,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "auth_flow": "device-code",
        "microsoft_account": ACCOUNT,
        "token_cache_name": derive_token_cache_name(ACCOUNT, tenant),
    }
    profiles_path().write_text(
        yaml.safe_dump({"version": 1, "profiles": {"old": entry}}), encoding="utf-8"
    )


def test_a_saved_profile_with_no_guid_gives_a_recovery_step_not_a_crash() -> None:
    write_legacy("common")
    with pytest.raises(ProfileError) as caught:
        ProfileStore.load()
    assert "fs connect" in caught.value.safe_detail
    assert "common" not in caught.value.safe_detail
    for args in (["clients", "list"], ["--json", "clients", "list"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        assert "Traceback" not in result.output
        assert "remove the profile from profiles.yml" in result.output


# -- an overwrite to another identity --------------------------------------


def test_an_overwrite_to_another_tenant_drops_the_old_folder_links(
    tmp_path: Path,
) -> None:
    old_repo, other_repo = tmp_path / "old", tmp_path / "beta"
    old_repo.mkdir()
    other_repo.mkdir()
    store = ProfileStore()
    store.add(make())
    store.add(make("beta", tenant_id=TENANT_B))
    store.link_repo(old_repo, "acme")
    store.link_repo(other_repo, "beta")

    # The same identity keeps its links.
    store.add(make(accent_color="#117865"), overwrite=True)
    assert store.profile_for_path(old_repo).name == "acme"

    store.add(make(tenant_id=TENANT_B), overwrite=True)
    assert store.profile_for_path(old_repo) is None
    assert store.profile_for_path(other_repo).name == "beta"

    store.link_repo(old_repo, "acme")
    store.add(make(tenant_id=TENANT_B, microsoft_account=OTHER), overwrite=True)
    assert store.profile_for_path(old_repo) is None


def test_clients_add_overwrite_keeps_the_repo_named_on_the_same_command(
    tmp_path: Path,
) -> None:
    old_repo, new_repo = tmp_path / "old", tmp_path / "new"
    old_repo.mkdir()
    new_repo.mkdir()
    base = ["acme", "--account", ACCOUNT]
    assert add(*base, "--tenant-id", TENANT_A, "--repo", str(old_repo)).exit_code == 0
    moved = add(*base, "--tenant-id", TENANT_B, "--repo", str(new_repo), "--overwrite")
    assert moved.exit_code == 0, moved.output
    store = ProfileStore.load()
    assert store.profile_for_path(old_repo) is None
    assert store.profile_for_path(new_repo).name == "acme"


def seed_sign_in(name: str) -> None:
    secrets.store_token(name, "FAKE-TOKEN-NOT-REAL")
    secrets.store_cache(name, '{"fake": "cache"}')


def test_clients_add_overwrite_removes_the_old_sign_in_after_the_save() -> None:
    assert add("acme", "--tenant-id", TENANT_A, "--account", ACCOUNT).exit_code == 0
    old = derive_token_cache_name(ACCOUNT, TENANT_A)
    seed_sign_in(old)
    moved = add("acme", "--tenant-id", TENANT_B, "--account", ACCOUNT, "--overwrite")
    assert moved.exit_code == 0, moved.output
    assert not secrets.has_token(old)
    assert not secrets.has_cache(old)


def test_a_sign_in_another_client_shares_is_kept() -> None:
    assert add("acme", "--tenant-id", TENANT_A, "--account", ACCOUNT).exit_code == 0
    assert add("twin", "--tenant-id", TENANT_A, "--account", ACCOUNT).exit_code == 0
    shared = derive_token_cache_name(ACCOUNT, TENANT_A)
    seed_sign_in(shared)
    moved = add("acme", "--tenant-id", TENANT_B, "--account", ACCOUNT, "--overwrite")
    assert moved.exit_code == 0, moved.output
    assert secrets.has_token(shared)


def test_a_failed_save_keeps_the_old_client_and_its_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fabricsensei.core import gate

    assert add("acme", "--tenant-id", TENANT_A, "--account", ACCOUNT).exit_code == 0
    old = derive_token_cache_name(ACCOUNT, TENANT_A)
    seed_sign_in(old)

    def refuse(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(gate, "save_config", refuse)
    moved = add("acme", "--tenant-id", TENANT_B, "--account", ACCOUNT, "--overwrite")
    assert moved.exit_code == 2
    assert secrets.has_token(old) and secrets.has_cache(old)
    assert ProfileStore.load().get("acme").tenant_id == TENANT_A


# -- a link in other letter case on a Mac -----------------------------------


def case_insensitive(tmp_path: Path) -> bool:
    probe = tmp_path / "CaseProbe"
    probe.mkdir()
    return (tmp_path / "caseprobe").exists()


def test_a_mac_link_in_other_case_is_the_same_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive disk")
    repo = tmp_path / "Client" / "Repo"
    (repo / "src").mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "darwin")
    store = ProfileStore()
    store.add(make())
    store.add(make("beta", tenant_id=TENANT_B))
    store.link_repo(tmp_path / "client" / "repo", "acme")
    assert store.profile_for_path(repo / "src").name == "acme"
    # A link again in the other case replaces the key: one folder, one key.
    store.link_repo(repo, "beta")
    assert list(store.repo_map.values()) == ["beta"]
    assert store.profile_for_path(tmp_path / "CLIENT" / "repo").name == "beta"


def test_two_folders_that_differ_in_case_stay_two_on_a_case_sensitive_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if case_insensitive(tmp_path):
        pytest.skip("needs a case-sensitive disk")
    upper, lower = tmp_path / "Repo", tmp_path / "repo"
    upper.mkdir()
    lower.mkdir()
    monkeypatch.setattr(sys, "platform", "darwin")
    store = ProfileStore()
    store.add(make())
    store.link_repo(upper, "acme")
    assert store.profile_for_path(lower) is None
    assert store.profile_for_path(upper).name == "acme"


def test_security_md_names_each_place_a_full_tenant_id_shows() -> None:
    """The promise matches the code: `--json`, `fs clients show` and the
    sign-in step of `fs connect` show a full tenant id; the rest a short form."""
    root = Path(__file__).resolve().parent.parent
    text = " ".join((root / "SECURITY.md").read_text(encoding="utf-8").split())
    for place in ("`--json`", "`fs clients show`", "`fs connect`", "short form"):
        assert place in text, place
    assert "a tenant id is not a secret" in text
    assert "`--plan` hash can be redeemed by an agent" in text
    wizard = (root / "src/fabricsensei/cli/init.py").read_text(encoding="utf-8")
    assert "tenant {found} for {found_for}" in wizard


def test_a_name_moved_to_another_tenant_starts_with_no_local_state() -> None:
    """The call ledger, the cache and Radar's clocks of the old identity go;
    another client's stay."""
    from datetime import UTC, datetime

    from fabricsensei.core import budget, checks, snapshots, state

    now = datetime.now(UTC)
    assert add("acme", "--tenant-id", TENANT_A, "--account", ACCOUNT).exit_code == 0
    assert add("beta", "--tenant-id", TENANT_B, "--account", OTHER).exit_code == 0
    for name, tenant in (("acme", TENANT_A), ("beta", TENANT_B)):
        budget.record(name, now)
        snapshots.write(
            profile=name, tenant_id=tenant, endpoint="items", url="u", payload={}
        )
        checks.record(name, "check", now)
    moved = add("acme", "--tenant-id", TENANT_B, "--account", ACCOUNT, "--overwrite")
    assert moved.exit_code == 0, moved.output
    since = datetime(2000, 1, 1, tzinfo=UTC)
    assert budget.spent_since("acme", since) == 0
    assert budget.spent_since("beta", since) == 1
    assert checks.last("acme", "check") is None
    assert checks.last("beta", "check") is not None
    with state.state() as connection:
        left = {row[0] for row in connection.execute("SELECT profile FROM rest_cache")}
    assert left == {"beta"}
