"""`fs connect` offers the next client in the same run (#304).

After each client a person adds, the wizard asks "Add another client?". The
default is no. A script (`--name`) and `--json` never get the question. Each
client signs in on its own: two clients, two profiles, two keychain entries.
A stop or a failure on client two leaves client one as it was.
"""

from __future__ import annotations

import json

import pytest
import typer
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli.init import ANOTHER, ANOTHER_NOTE
from fabricsensei.core.auth import SignInError, Workspace
from fabricsensei.core.profiles import ProfileStore

runner = CliRunner()

EMAIL = "operator@home.example"
TENANT_ONE = "11111111-2222-3333-4444-555555555555"
TENANT_TWO = "99999999-8888-7777-6666-555555555555"


@pytest.fixture(autouse=True)
def offline(estate_client, openid_lookup):
    return openid_lookup


@pytest.fixture
def provider(auth_provider):
    """The fake sign-in: one workspace, and the tenant of each sign-in in turn."""
    auth_provider.workspaces = [Workspace(id="ws-1", name="Prod")]
    tenants = iter([TENANT_ONE, TENANT_TWO, TENANT_TWO])
    real = auth_provider.sign_in

    def sign_in(**kwargs):
        auth_provider.tenant_id = next(tenants)
        return real(**kwargs)

    auth_provider.sign_in = sign_in
    return auth_provider


def connect(*answers: str, flags: tuple[str, ...] = ()):
    typed = "\n".join(answers) + "\n" if answers else None
    return runner.invoke(
        app, ["connect", "--no-screen", *flags], input=typed, env={"COLUMNS": "200"}
    )


ONE = ("acme", EMAIL, "", "")
TWO = ("beta", EMAIL, "", "")


def names() -> list[str]:
    return sorted(ProfileStore.load().profiles)


def test_two_clients_in_one_run_sign_in_apart(provider, fake_keyring) -> None:
    result = connect(*ONE, "y", *TWO, "n")
    assert result.exit_code == 0, result.output
    assert result.output.count(ANOTHER) == 2
    assert " ".join(ANOTHER_NOTE.split()) in " ".join(result.output.split())
    store = ProfileStore.load()
    assert names() == ["acme", "beta"]
    one, two = store.get("acme"), store.get("beta")
    # The same email in two tenants: two profiles, two keychain entries.
    assert (one.tenant_id, two.tenant_id) == (TENANT_ONE, TENANT_TWO)
    assert one.microsoft_account == two.microsoft_account
    assert one.token_cache_name != two.token_cache_name
    for profile in (one, two):
        assert ("fabricsensei", profile.token_cache_name) in fake_keyring.store
        assert profile.read_only is True and not profile.writes_allowed


@pytest.mark.parametrize("after", [("n",), ("",), ()])
def test_no_enter_or_the_end_of_input_adds_no_other_client(provider, after) -> None:
    result = connect(*ONE, *after)
    assert result.exit_code == 0, result.output
    assert names() == ["acme"]


def test_a_script_and_json_never_get_the_question(provider, monkeypatch) -> None:
    def refuse(text: str, **_: object) -> str:
        raise AssertionError(f"asked: {text!r}")

    monkeypatch.setattr(typer, "prompt", refuse)
    flags = ("--name", "acme", "--email", EMAIL, "--watch-all")
    result = runner.invoke(app, ["connect", *flags])
    assert result.exit_code == 0, result.output
    assert ANOTHER not in result.output
    other = runner.invoke(app, ["--json", "connect", "--name", "beta", "--email",
                                EMAIL, "--watch-all"])  # fmt: skip
    assert other.exit_code == 0, other.output
    assert len([json.loads(other.stdout)]) == 1
    assert names() == ["acme", "beta"]


def test_a_name_that_is_there_asks_before_it_replaces(provider) -> None:
    # Client two typed as `acme`: a no asks for another name.
    result = connect(*ONE, "y", "acme", "n", *TWO, "n")
    assert result.exit_code == 0, result.output
    assert "is a client already. Replace it?" in result.output
    assert names() == ["acme", "beta"]
    assert ProfileStore.load().get("acme").tenant_id == TENANT_ONE


def test_a_failed_sign_in_on_client_two_keeps_client_one(
    provider, fake_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    real = provider.sign_in

    def second_fails(**kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise SignInError("authorization declined")
        return real(**kwargs)

    provider.sign_in = second_fails
    result = connect(*ONE, "y", *TWO)
    assert result.exit_code == 2
    assert names() == ["acme"]
    one = ProfileStore.load().get("acme")
    assert ("fabricsensei", one.token_cache_name) in fake_keyring.store
