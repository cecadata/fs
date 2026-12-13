"""Profile schema, cache-name derivation, and directory-aware resolution."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.core.config import ensure_config_dir, profiles_path
from fabricsensei.core.profiles import (
    DEFAULT_ACCENT,
    Profile,
    ProfileError,
    ProfileStore,
    derive_token_cache_name,
)

TENANT_A = "11111111-2222-3333-4444-555555555555"
TENANT_B = "99999999-8888-7777-6666-555555555555"


def make_profile(name: str = "acme", **overrides: object) -> Profile:
    fields: dict[str, object] = {
        "name": name,
        "tenant_id": TENANT_A,
        "client_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "microsoft_account": "operator@example.invalid",
    }
    return Profile(**{**fields, **overrides})  # type: ignore[arg-type]


def two_profiles() -> ProfileStore:
    store = ProfileStore()
    store.add(make_profile("acme"))
    store.add(make_profile("beta", tenant_id=TENANT_B))
    return store


def test_defaults_match_the_locked_schema() -> None:
    profile = make_profile()
    assert profile.read_only is True
    assert profile.accent_color == DEFAULT_ACCENT
    assert profile.auth_flow == "device-code"
    # `watch` is the one addition to ADR 0001 §8, mandated by ADR 0002 §4. Additive
    # and optional, which is why `SCHEMA_VERSION` did not move.
    assert set(profile.to_dict()) == {
        *("name", "tenant_id", "client_id", "auth_flow", "token_cache_name"),
        *("microsoft_account", "workspace_map", "watch", "param_profiles"),
        *("read_only", "accent_color", "writes", "stage"),
        # The deploy envs (#81): `env -> linked workspace name`.
        "deploy",
        # The write opt-in (#145): the tenant id writes are allowed for.
        "writes_allowed_tenant",
    }
    # The write switch (#145): every workspace starts read-only, and `prod`.
    assert (profile.writes, profile.stage) == ({}, {})
    # The write opt-in starts off: no tenant, so writes are not allowed.
    assert (profile.writes_allowed_tenant, profile.writes_allowed) == ("", False)


def test_the_cache_name_is_derived_from_account_and_tenant() -> None:
    base = make_profile()
    assert base.token_cache_name == make_profile("acme-bi").token_cache_name
    assert base.token_cache_name != make_profile(tenant_id=TENANT_B).token_cache_name
    other_account = make_profile(microsoft_account="someone.else@example.invalid")
    assert base.token_cache_name != other_account.token_cache_name
    assert base.microsoft_account not in base.token_cache_name
    assert base.name not in base.token_cache_name
    derive = derive_token_cache_name
    assert derive(" Operator@Example.Invalid ", TENANT_A.upper()) == derive(
        "operator@example.invalid", TENANT_A
    )
    # Without a separator these two would hash the same string.
    assert derive("ab", "cd") != derive("a", "bcd")


def test_a_hand_edited_field_is_corrupt_and_never_coerced() -> None:
    """Presence alone is not enough: the cache name must be the derived string
    (YAML turns `00000000…` into the integer 0), and the write gate never opens
    by coercion — `bool(None)` is not consent."""
    cache_names = ["hand-edited", None, "", "   ", 0, 12345, ["x"], {"a": 1}]
    read_onlys = [None, 0, 1, [], {}, "false", "no", "true"]
    cases = [("token_cache_name", value, "corrupt") for value in cache_names]
    cases += [("read_only", value, "read_only") for value in read_onlys]
    # A stage is dev, test or prod (#145). Anything else is a hand edit.
    cases += [("stage", value, "stage") for value in ({"dev": "staging"}, ["dev"])]
    # The write opt-in is a tenant id or nothing (#145): never a coerced value.
    cases += [
        ("writes_allowed_tenant", value, "writes_allowed_tenant")
        for value in (True, 0, 12345, ["x"], {"a": 1})
    ]
    for field, value, message in cases:
        data = make_profile().to_dict()
        data[field] = value
        if field == "token_cache_name" and value is None:
            del data[field]
        with pytest.raises(ProfileError, match=message):
            Profile.from_dict(data)
            pytest.fail(f"{field}={value!r} was accepted")
    for value in (True, False):
        data = {**make_profile().to_dict(), "read_only": value}
        assert Profile.from_dict(data).read_only is value
    # Absent and `null` are no opt-in; a tenant id loads as written.
    data = make_profile().to_dict()
    for value, loaded in ((None, ""), ("", ""), (TENANT_A, TENANT_A)):
        data["writes_allowed_tenant"] = value
        assert Profile.from_dict(data).writes_allowed_tenant == loaded, value
    del data["writes_allowed_tenant"]
    assert Profile.from_dict(data).writes_allowed is False
    bad = {"name": "Not Valid", "auth_flow": "magic-link", "accent_color": "blue"}
    for field, value in bad.items():
        profile = make_profile()
        setattr(profile, field, value)
        with pytest.raises(ProfileError):
            profile.validate()
            pytest.fail(f"{field}={value!r} was accepted")


def test_a_malformed_file_is_a_profile_error(config_home: Path) -> None:
    """A hand-edited file is an operator error, not a crash."""
    documents = {
        "version: 1\nprofiles: [unclosed\n": "not valid YAML",
        "version: 1\nprofiles: [a, b]\n": None,  # a list where a mapping belongs
        "version: 1\nprofiles:\n  acme: not-a-mapping\n": None,
        "version: 1\nprofiles: {}\nrepo_map: [nope]\n": None,
    }
    for version in ("abc", "1.5", "v1", [1], {"a": 1}):
        documents[f"version: {version!r}\nprofiles: {{}}\n"] = "schema version"
    ensure_config_dir()
    for document, message in documents.items():
        profiles_path().write_text(document, encoding="utf-8")
        with pytest.raises(ProfileError, match=message):
            ProfileStore.load()
            pytest.fail(f"loaded: {document!r}")
    profiles_path().write_text("version: abc\n", encoding="utf-8")
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    assert "schema version" in (result.stderr or result.output)


def test_a_stale_store_never_writes_a_revoked_opt_in_back(config_home: Path) -> None:
    """Codex round 2, F2: two commands read the file, the first revokes the
    write opt-in and saves, the second saves from its stale copy. A change
    to the same client is refused, nothing saved; a change to another client
    lands on the file as it is now. Either way the revocation survives."""
    from fabricsensei.core.profiles import ProfileConflict

    store = two_profiles()
    store.profiles["acme"].writes_allowed_tenant = TENANT_A
    store.save()
    first, second, third = (ProfileStore.load() for _ in range(3))
    first.profiles["acme"].writes_allowed_tenant = ""
    first.save()
    second.profiles["acme"].stage = {"ws-1": "dev"}
    with pytest.raises(ProfileConflict, match="acme changed in profiles.yml"):
        second.save()
    assert ProfileStore.load().profiles["acme"].writes_allowed_tenant == ""
    assert ProfileStore.load().profiles["acme"].stage == {}
    third.profiles["beta"].accent_color = "#117865"
    third.active = "beta"
    third.save()
    fresh = ProfileStore.load()
    assert fresh.profiles["acme"].writes_allowed_tenant == ""
    assert (fresh.profiles["beta"].accent_color, fresh.active) == ("#117865", "beta")
    # The store that saved holds the file now: a second save is no conflict.
    third.profiles["beta"].accent_color = "#249D87"
    third.save()
    assert ProfileStore.load().profiles["acme"].writes_allowed_tenant == ""


def test_a_held_lock_times_out_with_one_line(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One save at a time, across processes: a lock held by another command
    makes a save wait, then refuse with one line after the timeout. Nothing
    is saved. The lock file is mode 0600."""
    from fabricsensei.core import profiles as profiles_mod

    store = two_profiles()
    store.save()
    monkeypatch.setattr(profiles_mod, "LOCK_TIMEOUT", 0.2)
    later = ProfileStore.load()
    later.profiles["acme"].read_only = False
    with profiles_mod.profiles_lock():
        with pytest.raises(ProfileError) as refused:
            later.save()
    assert str(refused.value) == profiles_mod.LOCKED
    assert ProfileStore.load().profiles["acme"].read_only is True
    if os.name != "nt":  # Windows keeps no POSIX mode bits.
        assert profiles_mod.lock_path().stat().st_mode & 0o777 == 0o600
    later.save()
    assert ProfileStore.load().profiles["acme"].read_only is False


def test_the_mode_is_set_before_the_replace(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 2, F3: nothing that can fail comes after the atomic
    replace. A chmod that fails leaves the file as it was."""
    store = two_profiles()
    store.save()
    if os.name != "nt":  # Windows keeps no POSIX mode bits.
        assert profiles_path().stat().st_mode & 0o777 == 0o600
    later = ProfileStore.load()
    later.profiles["acme"].read_only = False

    import fabricsensei.core.profiles as profiles_module

    real = profiles_module.owner_only

    def refuse(path: Path, mode: int) -> None:
        raise PermissionError("chmod refused")

    monkeypatch.setattr(profiles_module, "owner_only", refuse)
    with pytest.raises(PermissionError):
        later.save()
    monkeypatch.setattr(profiles_module, "owner_only", real)
    assert ProfileStore.load().profiles["acme"].read_only is True


def test_round_trip_through_yaml(config_home: Path) -> None:
    store = ProfileStore()
    store.add(make_profile(workspace_map={"prod": "ws-1"}))
    store.save()
    reloaded = ProfileStore.load()
    assert reloaded.active == "acme"
    assert reloaded.get("acme").workspace_map == {"prod": "ws-1"}
    assert reloaded.get("acme").to_dict() == store.get("acme").to_dict()
    if os.name != "nt":  # Windows keeps no POSIX mode bits.
        assert profiles_path().stat().st_mode & 0o777 == 0o600
    with pytest.raises(ProfileError, match="already exists"):
        store.add(make_profile())
    store.add(make_profile(accent_color="#117865"), overwrite=True)
    assert store.get("acme").accent_color == "#117865"


def test_repo_directory_activates_its_profile(tmp_path: Path) -> None:
    repo = tmp_path / "work" / "acme"
    nested = repo / "src" / "model"
    nested.mkdir(parents=True)
    store = two_profiles()
    store.use("beta")
    store.link_repo(repo, "acme")
    store.save()
    reloaded = ProfileStore.load()
    resolved, origin = reloaded.resolve(cwd=nested)
    assert (resolved.name, origin) == ("acme", "repo")
    outside, origin = reloaded.resolve(cwd=tmp_path)
    assert (outside.name, origin) == ("beta", "active")


def test_the_most_specific_answer_wins(tmp_path: Path, monkeypatch) -> None:
    """The longest mapped ancestor, then the env, then the explicit flag."""
    outer = tmp_path / "clients"
    inner = outer / "acme"
    inner.mkdir(parents=True)
    store = two_profiles()
    store.link_repo(outer, "beta")
    store.link_repo(inner, "acme")
    assert store.resolve(cwd=inner)[0].name == "acme"
    monkeypatch.setenv("FS_PROFILE", "beta")
    by_env, origin = store.resolve(cwd=inner)
    assert (by_env.name, origin) == ("beta", "env")
    by_flag, origin = store.resolve(explicit="acme", cwd=inner)
    assert (by_flag.name, origin) == ("acme", "flag")
