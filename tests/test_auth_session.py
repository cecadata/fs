"""`fs auth` — silent renewal, graceful expiry, and sign-out. Always offline."""

from __future__ import annotations

import json
import threading

import pytest
from typer.testing import CliRunner

from conftest import FIXTURE_CACHE, FIXTURE_TOKEN
from fabricsensei.cli import app
from fabricsensei.core import auth as auth_port
from fabricsensei.core import secrets
from fabricsensei.core.auth import AuthUnavailableError, SignInError
from fabricsensei.core.config import profiles_path, state_path
from fabricsensei.core.contract import SCHEMA_VERSION
from fabricsensei.core.profiles import Profile, ProfileStore

runner = CliRunner()

ACCOUNT = "operator@example.invalid"
TENANT = "11111111-2222-3333-4444-555555555555"
HINT = "→ fs auth login acme"
SIGNED_IN, SIGNED_OUT = auth_port.STATE_SIGNED_IN, auth_port.STATE_SIGNED_OUT
EXPIRED, UNAVAILABLE = auth_port.STATE_EXPIRED, auth_port.STATE_UNAVAILABLE


def make_profile(name: str = "acme", account: str = ACCOUNT) -> Profile:
    """A saved profile, exactly as `fs clients add` would write it."""
    profile = Profile(
        name=name, tenant_id=TENANT, client_id="client-1", microsoft_account=account
    )
    store = ProfileStore.load()
    store.add(profile, overwrite=True)
    store.use(name)
    store.save()
    return profile


@pytest.fixture
def profile() -> Profile:
    return make_profile()


def login(profile, provider, **kwargs):
    return auth_port.login(profile, prompt=lambda _: None, provider=provider, **kwargs)


def fs(*argv: str):
    return runner.invoke(app, list(argv))


def fs_json(*argv: str) -> dict:
    return json.loads(fs("--json", *argv).stdout)


def test_login_stores_the_cache_and_later_runs_never_prompt(profile, auth_provider):
    """The ~90-day window: run two, three and four ask no one for anything."""
    status = login(profile, auth_provider)
    assert status.state == SIGNED_IN
    assert status.expires_at is not None
    assert secrets.load_token(profile.token_cache_name) == FIXTURE_TOKEN
    assert secrets.load_cache(profile.token_cache_name) == FIXTURE_CACHE
    for _ in range(3):
        assert auth_port.status(profile, provider=auth_provider).state == SIGNED_IN
    # A second `login` rides the cache too — no new interactive sign-in.
    login(profile, auth_provider)
    assert len(auth_provider.calls) == 1
    assert auth_provider.silent_calls
    login(profile, auth_provider, force=True)
    assert len(auth_provider.calls) == 2


def test_a_failed_renewal_is_expired_only_when_the_tenant_says_so(
    profile, auth_provider
) -> None:
    """A network failure says nothing about the credential — it is not expiry.
    "Expired" would tell an operator on a dropped VPN to sign in again, and
    exit 1 would call an infrastructure outage a finding.
    """
    unreachable = AuthUnavailableError("sign-in failed (ConnectionError)")
    refused = [
        SignInError(f"error={code}", error_code=code)
        for code in ("invalid_grant", "interaction_required")
    ]
    cases = [  # provider attribute, its value, state, exit code, in the detail
        ("renews", False, EXPIRED, 1, ""),
        ("silent_error", unreachable, UNAVAILABLE, 2, "ConnectionError"),
        # Only the tenant saying "a human must sign in" is exit 1 with a hint.
        ("silent_error", refused[0], EXPIRED, 1, ""),
        ("silent_error", refused[1], EXPIRED, 1, ""),
        # Unclassified: guessing "expired" invents a diagnosis.
        ("silent_error", SignInError("service_unavailable"), UNAVAILABLE, 2, ""),
        # A non-positive lifetime is not a session, whatever the backend says.
        ("expires_in", 0, EXPIRED, 1, ""),
        ("expires_in", -30, EXPIRED, 1, ""),
    ]
    for attribute, value, state, exit_code, detail in cases:
        row = (attribute, value)
        with pytest.MonkeyPatch.context() as patch:
            login(profile, auth_provider, force=True)
            patch.setattr(auth_provider, attribute, value)
            status = auth_port.status(profile, provider=auth_provider)
            assert status.state == state, row
            assert status.hint == (HINT if state == EXPIRED else ""), row
            assert status.determined is (state == EXPIRED), row
            assert detail in status.detail, row
            # A blown-up renewal is still never a traceback (ADR §8).
            assert fs("auth", "status").exit_code == exit_code, row


def test_a_profile_with_nothing_to_renew_never_asks_the_backend(
    profile, auth_provider, fake_keyring
) -> None:
    status = auth_port.status(profile, provider=auth_provider)
    assert status.state == SIGNED_OUT
    assert status.hint
    # A sign-in from before cache persistence reports as expired, not signed in.
    secrets.store_token(profile.token_cache_name, FIXTURE_TOKEN)
    assert auth_port.status(profile, provider=auth_provider).state == EXPIRED
    assert auth_provider.silent_calls == []
    fake_keyring.fail_on.add("get")
    status = auth_port.status(profile, provider=auth_provider)
    assert (status.state, status.determined, status.hint) == (UNAVAILABLE, False, "")
    result = fs("auth", "status")
    assert result.exit_code == 2, result.output


def test_a_session_belongs_to_the_account_and_not_to_one_profile(auth_provider) -> None:
    """ADR §8: one sign-in, many client profiles in the same tenant."""
    first, second = make_profile("acme"), make_profile("beta")
    assert first.token_cache_name == second.token_cache_name
    # `read_only` gates tenant writes, not the operator's own identity.
    assert first.read_only is True
    # A mismatch would file one account's tokens under another's cache name.
    auth_provider.account = "someone.else@example.invalid"
    with pytest.raises(SignInError, match="bound to"):
        login(first, auth_provider)
    assert secrets.has_cache(first.token_cache_name) is False
    auth_provider.account = ACCOUNT
    assert login(first, auth_provider).state == SIGNED_IN
    assert auth_port.status(second, provider=auth_provider).state == SIGNED_IN


def test_logout_removes_both_entries(profile, auth_provider) -> None:
    login(profile, auth_provider)
    result = auth_port.logout(profile, provider=auth_provider)
    assert (result.removed, result.complete) == (True, True)
    assert secrets.has_token(profile.token_cache_name) is False
    assert secrets.has_cache(profile.token_cache_name) is False
    assert auth_provider.forgotten == [ACCOUNT]
    # A second sign-out has nothing to do and says so.
    assert auth_port.logout(profile, provider=auth_provider).removed is False
    fs("auth", "login")
    first = fs("--json", "auth", "logout")
    assert first.exit_code == 0, first.output
    done = {"profile": "acme", "signed_out": True, "complete": True, "surviving": [],
            "schema_version": SCHEMA_VERSION}  # fmt: skip
    assert json.loads(first.stdout) == done
    second = fs("--json", "auth", "logout")
    assert second.exit_code == 0
    assert json.loads(second.stdout) == {**done, "signed_out": False}


def test_a_read_in_flight_never_undoes_a_sign_out(
    profile, auth_provider, fake_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each REST call renews the session and writes it back. A sign-out that
    lands between that load and that write must stay a sign-out."""
    name = profile.token_cache_name
    renew = auth_provider.acquire_silent

    def sign_out() -> None:
        assert auth_port.logout(profile, provider=auth_provider).complete

    def sign_out_and_in_again() -> None:
        sign_out()
        auth_provider.token, auth_provider.cache_blob = "newer-token", "newer-cache"
        login(profile, auth_provider, force=True)

    def sign_out_half_way() -> None:
        assert not secrets.delete_cache(name).survived

    cases = [  # while the renewal is held open, the state, the token and cache kept
        (sign_out, SIGNED_OUT, None, None),
        # The renewal started from the old session: the newer one stands.
        (sign_out_and_in_again, SIGNED_IN, "newer-token", "newer-cache"),
        # A token with no cache is expired today, with or without a renewal.
        (sign_out_half_way, EXPIRED, FIXTURE_TOKEN, None),
    ]
    for meanwhile, state, token, cache in cases:
        row = meanwhile.__name__
        auth_provider.token, auth_provider.cache_blob = FIXTURE_TOKEN, FIXTURE_CACHE
        login(profile, auth_provider, force=True)

        def renew_then(*, _meanwhile=meanwhile, **kwargs):
            result = renew(**kwargs)
            _meanwhile()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(auth_provider, "acquire_silent", renew_then)
            assert auth_port.status(profile, provider=auth_provider).state == state, row
        assert secrets.load_token(name) == token, row
        assert secrets.load_cache(name) == cache, row
        assert auth_port.status(profile, provider=auth_provider).state == state, row
        assert auth_port.logout(profile, provider=auth_provider).complete, row
    assert fake_keyring.store == {}
    auth_provider.token, auth_provider.cache_blob = FIXTURE_TOKEN, FIXTURE_CACHE

    # The sign-out starts while the write is held open: it waits for the write
    # to end, then removes both entries. It never lands between the two.
    login(profile, auth_provider)
    store, writing, release = secrets.store_token, threading.Event(), threading.Event()

    def held_store(name: str, value: str) -> None:
        if not writing.is_set():
            writing.set()
            assert release.wait(5)
        store(name, value)

    monkeypatch.setattr(secrets, "store_token", held_store)
    read = threading.Thread(target=auth_port.status, args=(profile,))
    sign_out = threading.Thread(target=auth_port.logout, args=(profile,))
    read.start()
    assert writing.wait(5)
    sign_out.start()
    sign_out.join(0.3)
    assert sign_out.is_alive(), "a sign-out waits for the write in flight"
    release.set()
    read.join(5)
    sign_out.join(5)
    assert fake_keyring.store == {}
    assert auth_port.status(profile, provider=auth_provider).state == SIGNED_OUT


def test_logout_is_not_a_success_while_the_cache_survives(
    profile, auth_provider, fake_keyring
) -> None:
    """The reported bug: token gone, refresh cache live, exit 0."""
    login(profile, auth_provider)
    cache_entry = secrets.cache_key(profile.token_cache_name)
    fake_keyring.fail_entries["delete"] = {cache_entry}
    result = auth_port.logout(profile, provider=auth_provider)
    assert result.complete is False
    assert result.surviving == (secrets.CACHE_LABEL,)
    assert secrets.has_cache(profile.token_cache_name) is True
    failed = fs("auth", "logout")
    assert failed.exit_code == 2, failed.output
    assert secrets.CACHE_LABEL in failed.output
    assert FIXTURE_CACHE not in failed.output
    payload = fs_json("auth", "logout")
    assert (payload["complete"], payload["signed_out"]) == (False, False)
    assert payload["surviving"] == [secrets.CACHE_LABEL]


def test_status_exit_codes_follow_the_grammar(profile, auth_provider) -> None:
    signed_out = fs("auth", "status")
    assert signed_out.exit_code == 1, signed_out.output
    assert HINT in signed_out.output
    assert fs("auth", "login").exit_code == 0
    signed_in = fs("auth", "status")
    assert signed_in.exit_code == 0, signed_in.output
    assert "signed-in" in signed_in.output
    assert ACCOUNT in signed_in.output
    # The JSON contract has no credential material.
    result = fs("--json", "auth", "status")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["state"] == SIGNED_IN
    assert payload["profile"] == "acme"
    assert payload["microsoft_account"] == ACCOUNT
    assert payload["expires_at"]
    assert payload["hint"] is None
    assert FIXTURE_TOKEN not in result.stdout
    assert FIXTURE_CACHE not in result.stdout
    unknown = fs("auth", "status", "nope")
    assert unknown.exit_code == 2
    assert "no profile named" in unknown.output
    # A client is named positionally: the other one is signed in, this one is not.
    fs("auth", "logout")
    make_profile("beta", account="other@example.invalid")
    auth_provider.account = "other@example.invalid"
    fs("auth", "login", "beta")
    named = fs("--json", "auth", "status", "beta")
    assert named.exit_code == 0, named.output
    assert json.loads(named.stdout)["profile"] == "beta"
    stale = fs("--json", "auth", "status", "acme")
    assert stale.exit_code == 1
    assert json.loads(stale.stdout)["hint"] == HINT


def test_a_failed_sign_in_is_reported_without_a_traceback(
    profile, auth_provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(**_: object) -> None:
        raise SignInError("sign-in failed (ConnectionError)")
    monkeypatch.setattr(auth_provider, "sign_in", explode)
    result = fs("auth", "login")
    assert result.exit_code == 2
    assert "sign-in failed" in result.output
    assert "Traceback" not in result.output


def test_profile_show_agrees_with_auth_status(profile, auth_provider, fake_keyring):
    """A held-but-unrenewable token must not read as a healthy sign-in."""
    fs("auth", "login")
    healthy = fs_json("clients", "show", "acme")
    assert healthy["renewable"] is True
    fs("auth", "logout")
    secrets.store_token(profile.token_cache_name, FIXTURE_TOKEN)
    stale = fs("clients", "show", "acme")
    assert "not renewable" in stale.output
    assert HINT in stale.output
    not_renewable = {"renewable": False, "credential_state": "not-renewable"}
    want = {**healthy, "signed_in": True, **not_renewable}
    assert fs_json("clients", "show", "acme") == want
    # A locked keychain is an unknown answer, not "this profile has nothing".
    fs("auth", "login")
    fake_keyring.fail_on.add("get")
    human = fs("clients", "show", "acme")
    assert "unavailable" in human.output
    # Signing in again does not fix a keychain that cannot be read.
    assert HINT not in human.output
    payload = fs_json("clients", "show", "acme")
    assert payload["credential_state"] == "unavailable"
    assert payload["signed_in"] is False


def test_the_cache_blob_never_reaches_disk(profile, auth_provider, fake_keyring):
    """The MSAL cache carries refresh material: keychain only (ADR §9/§14)."""
    signed_in = fs("auth", "login")
    assert signed_in.exit_code == 0, signed_in.output
    assert FIXTURE_CACHE not in signed_in.output
    assert FIXTURE_CACHE.encode() not in profiles_path().read_bytes()
    if state_path().exists():
        assert FIXTURE_CACHE.encode() not in state_path().read_bytes()
    for argv in (["auth", "status"], ["clients", "show", "acme"]):
        for prefix in ([], ["--json"]):
            result = fs(*prefix, *argv)
            assert FIXTURE_CACHE not in result.output, argv
            assert FIXTURE_TOKEN not in result.output, argv
    key = (secrets.SERVICE, secrets.cache_key(profile.token_cache_name))
    assert fake_keyring.store[key] == FIXTURE_CACHE
    # The cache name is a digest of account + tenant, so neither appears raw.
    assert ACCOUNT not in key[1]
    assert TENANT not in key[1]
