"""`fs connect` — the add-a-client wizard (ADR 0004 §8), on fakes only.

The sign-in is a fixture auth provider, the tenant lookup is a synthetic OpenID
document on `httpx.MockTransport`, and the Blip it ends with reads the recorded
transport.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
import typer
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli import status as status_cmd
from fabricsensei.core import secrets
from fabricsensei.core.auth import SignInError, Workspace
from fabricsensei.core.config import state_path
from fabricsensei.core.profiles import (
    DEFAULT_ACCENT,
    ProfileError,
    ProfileStore,
    derive_token_cache_name,
)

runner = CliRunner()

#: The tenant the fake sign-in reports, and the one `--tenant-id` names.
TENANT = "11111111-2222-3333-4444-555555555555"
#: The tenant the synthetic OpenID document names in `issuer`.
FOUND = "22222222-3333-4444-5555-666666666666"
#: A tenant id typed by hand after a failed lookup.
TYPED = "33333333-4444-5555-6666-777777777777"
NIL = "00000000-0000-0000-0000-000000000000"
EMAIL = "operator@home.example"
WIDE = {"COLUMNS": "200"}
WHERE = "Find the tenant id at"
BOTH = {"Prod": "ws-1", "Dev": "ws-2"}
SIGN_IN = {
    "tenant_id": TENANT,
    "client_id": "1950a258-227b-4e31-a9cf-717495945fc2",
    "auth_flow": "device-code",
}
BY_FLAG = ("--name", "acme", "--tenant-id", TENANT)
BY_EMAIL = ("--name", "acme", "--email", EMAIL)

#: A lookup that finds nothing: a 404, a 200 with no GUID, a timeout.
FAILED_LOOKUPS = [
    {"status": 404, "body": {"error": "invalid_tenant"}},
    {"body": load_rest_fixture("openid_configuration_no_guid")},
    {"error": httpx.ReadTimeout("synthetic timeout")},
]


@pytest.fixture(autouse=True)
def offline(estate_client, openid_lookup):
    """Every run here ends with Blip, and most of them look a tenant up."""
    return openid_lookup


@pytest.fixture
def two_workspaces(auth_provider):
    auth_provider.workspaces = [
        Workspace(id="ws-1", name="Prod"),
        Workspace(id="ws-2", name="Dev"),
    ]
    return auth_provider


@pytest.fixture
def no_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(text: str, **_: object) -> str:
        raise AssertionError(f"the wizard asked: {text!r}")

    monkeypatch.setattr(typer, "prompt", refuse)


def connect(*args: str, answers: list[str] | None = None):
    """Run the wizard. `answers` are typed in order, one per prompt."""
    typed = None if answers is None else "\n".join(answers) + "\n"
    return runner.invoke(app, ["connect", *args], input=typed, env=WIDE)


def play(lookup, change: dict) -> None:
    """Set the fake lookup to one failed answer, from a clean state."""
    lookup.status, lookup.error = 200, None
    lookup.requests.clear()
    for name, value in change.items():
        setattr(lookup, name, value)


def saved(name: str = "acme"):
    return ProfileStore.load().get(name)


def paths(lookup) -> list[str]:
    return [request.url.path for request in lookup.requests]


# -- what it asks ---------------------------------------------------------


def test_the_wizard_asks_four_things_and_nothing_else(
    two_workspaces, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Name, work email, client domain, workspace pick. In that order. Then
    the one question after each client: another one? (#304)"""
    answers = iter(["acme", EMAIL, "home.example", "", ""])
    asked: list[str] = []

    def prompt(text: str, **_: object) -> str:
        asked.append(text.strip())
        return next(answers)

    monkeypatch.setattr(typer, "prompt", prompt)
    result = connect("--no-screen")
    assert result.exit_code == 0, result.output
    assert asked == [
        "client name",
        "work email",
        "client domain",
        "workspaces (numbers, comma-separated; ⏎ for all)",
        "Add another client? (y/N)",
    ]


def test_enter_accepts_the_email_domain_and_every_workspace(
    two_workspaces, offline, fake_keyring
) -> None:
    result = connect(answers=["acme", EMAIL, "", ""])
    assert result.exit_code == 0, result.output
    for step in ("[1/4]", "[2/4]", "[3/4]", "[4/4]"):
        assert step in result.output
    for never_asked in ("accent", "auth flow", "repo path", "tenant id:"):
        assert never_asked not in result.output
    # The domain prompt offers the email's domain as its default.
    assert "client domain [home.example]" in result.output
    assert paths(offline) == ["/home.example/v2.0/.well-known/openid-configuration"]
    # The lookup, not a prompt, supplied the tenant the sign-in went to.
    assert two_workspaces.calls == [{**SIGN_IN, "tenant_id": FOUND}]
    # The device-code prompt is shown. It is not token material.
    assert "devicelogin" in result.output

    store = ProfileStore.load()
    profile = store.get("acme")
    assert store.active == "acme"
    assert profile.read_only is True
    assert profile.microsoft_account == two_workspaces.account
    assert profile.accent_color == DEFAULT_ACCENT
    assert profile.auth_flow == "device-code"
    assert profile.workspace_map == profile.watch == BOTH
    assert store.repo_map == {}
    assert profile.token_cache_name == derive_token_cache_name(
        two_workspaces.account, two_workspaces.tenant_id
    )
    assert fake_keyring.store[("fabricsensei", profile.token_cache_name)]
    assert state_path().exists()


def test_name_and_email_run_with_no_prompt_and_end_with_blip(
    two_workspaces, offline, estate_client, no_prompt
) -> None:
    result = connect(*BY_EMAIL)
    assert result.exit_code == 0, result.output
    # The lookup is a public GET with no token, and it supplies the tenant id.
    (request,) = offline.requests
    assert request.method == "GET"
    assert request.url.scheme == "https"
    assert request.url.host == "login.microsoftonline.com"
    assert request.url.path == "/home.example/v2.0/.well-known/openid-configuration"
    assert request.url.query == b""
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers
    assert request.content == b""
    assert two_workspaces.calls[0]["tenant_id"] == FOUND
    # The found tenant id is shown whole before the sign-in.
    assert f"✓ tenant {FOUND} for home.example" in result.output.split("[3/4]")[0]
    # All linked, all watched.
    assert saved().workspace_map == saved().watch == BOTH
    # The saved line comes before the Blip, and the Blip is for that client.
    assert result.stdout.index("✓ client acme saved") < result.stdout.index("B L I P")
    ending = result.output.split("[4/4]")[1]
    for words in ("B L I P", "fs · blip", "more in radar"):
        assert words in ending
    # One fresh read, of the new client only.
    assert estate_client.opened
    assert {call["profile"] for call in estate_client.opened} == {"acme"}
    assert all(call["fresh"] for call in estate_client.opened)


def test_the_ending_never_undoes_a_saved_client(
    two_workspaces, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blip exits 1 on a finding and 2 on a read it could not make, or it
    breaks. The client is saved either way, so connect exits 0."""
    rows = [
        (typer.Exit(1), ""),
        (typer.Exit(2), ""),
        (RuntimeError("REMOTE-TEXT-MUST-NOT-PRINT"), "did not finish (RuntimeError)"),
        (KeyboardInterrupt(), "the first read was stopped"),
    ]
    for n, (raised, note) in enumerate(rows):
        seen: list[tuple[object, bool]] = []

        def blip(ctx, scope, filters, *, receipt: bool, raised=raised, seen=seen):
            seen.append((scope, receipt))
            raise raised

        monkeypatch.setattr(status_cmd, "run", blip)
        result = connect("--name", f"c{n}", "--email", EMAIL)
        assert result.exit_code == 0, (raised, result.output)
        assert seen == [(f"c{n}", True)], raised
        assert f"✓ client c{n} saved" in result.stdout, raised
        assert f"c{n}" in ProfileStore.load().profiles, raised
        if note:
            (line,) = [row for row in result.stderr.splitlines() if row.strip()]
            assert note in line and f"fs blip c{n}" in line, raised
            assert "Traceback" not in result.output, raised
            assert "REMOTE-TEXT-MUST-NOT-PRINT" not in result.output, raised


# -- the guest path, and a flag for every step ----------------------------


def test_the_domain_answer_or_flag_is_the_domain_looked_up(
    two_workspaces, offline
) -> None:
    rows = [
        # (flags, typed answers, texts never printed)
        ((), ["c0", EMAIL, "client.example", ""], ()),
        (("--domain", "client.example"), ["c1", ""], ("client domain", "work email")),
        (("--name", "c2", "--email", EMAIL, "--domain", "Client.Example"), None, ()),
        # The flag is the answer, whatever the email is.
        (("--name", "c3", "--email", "nope", "--domain", "client.example"), None, ()),
    ]  # fmt: skip
    for flags, answers, never in rows:
        offline.requests.clear()
        result = connect(*flags, answers=answers)
        assert result.exit_code == 0, (flags, result.output)
        assert paths(offline) == [
            "/client.example/v2.0/.well-known/openid-configuration"
        ], flags
        for text in never:
            assert text not in result.output, (flags, text)


def test_every_step_has_a_flag(
    two_workspaces, offline, tmp_path: Path, no_prompt
) -> None:
    # No repo is the default, and still a flag. Neither run reaches MSAL.
    for name, flags in (("acme", ()), ("beta", ("--no-repo",))):
        result = connect("--name", name, "--tenant-id", TENANT, *flags)
        assert result.exit_code == 0, result.output
    assert ProfileStore.load().repo_map == {}
    assert two_workspaces.calls == [SIGN_IN, SIGN_IN]

    repo = tmp_path / "acme"
    repo.mkdir()
    result = connect(
        "--name", "flags", "--email", EMAIL, "--domain", "client.example",
        "--tenant-id", TENANT, "--watch-all", "--accent", "#117865",
        "--auth-flow", "browser", "--repo", str(repo),
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    # `--tenant-id` is the answer, so nothing is looked up.
    assert offline.requests == []
    assert two_workspaces.calls[-1] == {**SIGN_IN, "auth_flow": "browser"}
    store = ProfileStore.load()
    profile = store.get("flags")
    assert profile.watch == BOTH
    assert (profile.accent_color, profile.auth_flow) == ("#117865", "browser")
    assert str(repo.resolve()) in store.repo_map


def test_a_bad_value_or_two_flags_that_disagree_exit_2_before_any_request(
    auth_provider, offline, tmp_path: Path, no_prompt
) -> None:
    tenant_id = "is not a tenant id"
    domain = "is not a domain name"
    together = "cannot be used together"
    name = [("--name", bad, "--email", EMAIL) for bad in
            ("", "Acme Corp", "acme/prod", "-acme", "radar")]  # fmt: skip
    rows = [
        # (flags, words in the output, stderr is one line)
        (("--name", "acme"), "--email or --tenant-id", False),
        *[(("--name", "acme", "--tenant-id", bad), tenant_id, True) for bad in
          ("common", "organizations", "consumers", "", "home.example", NIL)],
        *[(flags, "", True) for flags in name],
        *[(("--name", "acme", "--email", bad), "", False) for bad in
          ("operator", "@home.example", "operator@", "operator@localhost")],
        *[((*BY_EMAIL, "--domain", bad), domain, False) for bad in
          ("common", "home.example/../common", "home.example?x=1", "a b.example")],
        ((*BY_FLAG, "--auth-flow", "magic-link"), "", False),
        ((*BY_FLAG, "--repo", str(tmp_path), "--no-repo"), together, False),
        ((*BY_FLAG, "--watch-all", "--watch", "prod=ws-1"), together, False),
    ]  # fmt: skip
    assert len(rows) == 23, "the control: every row is here"
    for flags, words, one_line in rows:
        result = connect(*flags)
        assert result.exit_code == 2, (flags, result.output)
        assert words in result.output, flags
        if one_line:
            (line,) = result.stderr.splitlines()
            assert words in line, flags
        assert offline.requests == [], flags
        assert auth_provider.calls == [], flags
    # `--json` refuses the prompt-driven form. Stdout is the envelope alone.
    result = runner.invoke(app, ["--json", "connect"])
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert set(body) == {"error", "unanswered", "schema_version"}
    assert "`--json` needs the flag-driven form" in body["error"]


# -- a lookup that finds nothing ------------------------------------------


def test_a_failed_lookup_asks_for_the_tenant_id(two_workspaces, offline) -> None:
    for n, change in enumerate(FAILED_LOOKUPS):
        play(offline, change)
        result = connect(answers=[f"c{n}", EMAIL, "", TYPED, ""])
        assert result.exit_code == 0, (change, result.output)
        assert len(offline.requests) == 1, change
        # One line says where to find it, then the prompt.
        assert result.output.count(WHERE) == 1, change
        (line,) = [row for row in result.output.splitlines() if WHERE in row]
        assert "no tenant id for home.example" in line, change
        assert "Tenant ID" in line, change
        assert "tenant id:" in result.output, change
        assert two_workspaces.calls[-1]["tenant_id"] == TYPED, change


def test_a_scripted_failed_lookup_exits_2_with_that_line(
    two_workspaces, offline, fake_keyring, no_prompt
) -> None:
    for change in FAILED_LOOKUPS:
        play(offline, change)
        result = connect(*BY_EMAIL)
        assert result.exit_code == 2, change
        # stderr is the one diagnostic line. The step headers are on stdout.
        (line,) = result.stderr.splitlines()
        assert line.startswith("✗ no tenant id for home.example ("), change
        assert line.count(WHERE) == 1, change
        assert line.endswith("Pass it with --tenant-id."), change
        assert WHERE not in result.stdout, change
        assert "tenant id:" not in result.output, change
        assert two_workspaces.calls == [], change
        assert ProfileStore.load().profiles == {}, change
        assert fake_keyring.store == {}, change
    # And under `--json` stdout is the envelope, with that line as `error`.
    play(offline, FAILED_LOOKUPS[0])
    result = runner.invoke(app, ["--json", "connect", *BY_EMAIL], env=WIDE)
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert set(body) == {"error", "unanswered", "schema_version"}
    (line,) = result.stderr.splitlines()
    assert WHERE in line
    assert line == f"✗ {body['error']}"


# -- answers that are asked again -----------------------------------------


def test_a_mistyped_name_email_or_domain_is_asked_again(
    two_workspaces, offline
) -> None:
    result = connect(
        answers=["Acme Corp", "acme", "operator", "operator@home", EMAIL, "client",
                 "", ""]
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert result.output.count("is not a client name") == 1
    assert result.output.count("is not an email address") == 1
    assert result.output.count("is not a domain name") == 2
    assert result.output.count("work email:") == 3
    assert paths(offline) == ["/home.example/v2.0/.well-known/openid-configuration"]
    assert "acme" in ProfileStore.load().profiles


def test_a_typed_tenant_id_that_is_no_guid_is_asked_again(
    two_workspaces, offline
) -> None:
    play(offline, FAILED_LOOKUPS[0])
    typed = ["common", "organizations", "consumers", "home.example", "1234", NIL]
    for n, bad in enumerate(typed):
        result = connect(answers=[f"c{n}", EMAIL, "", bad, f" {TYPED.upper()} ", ""])
        assert result.exit_code == 0, (bad, result.output)
        assert result.output.count("is not a tenant id") == 1, bad
        assert two_workspaces.calls[-1]["tenant_id"] == TYPED, bad


# -- the workspace pick ---------------------------------------------------


def test_the_pick_is_numbers_and_only_a_blank_answer_links_all(
    two_workspaces,
) -> None:
    """A typo never links all: it is asked again, and `2` is the answer then."""
    prod, dev = {"Prod": "ws-1"}, {"Dev": "ws-2"}
    rows = [
        *[(bad, dev) for bad in ("1 9", "9", "0", "evrything", ",,", "1,x", "-1", "²")],
        # Commas or spaces separate the numbers. A number picked twice is one.
        *[(good, BOTH) for good in ("1 2", "1, 2", " 2,1 ", "1,,2")],
        ("1", prod),
        ("1,1", prod),
    ]
    for n, (answer, linked) in enumerate(rows):
        again = linked is dev
        result = connect(answers=[f"c{n}", EMAIL, "", answer, "2"])
        assert result.exit_code == 0, (answer, result.output)
        assert result.output.count("not on the list") == again, answer
        assert result.output.count("workspaces (numbers") == 1 + again, answer
        profile = saved(f"c{n}")
        assert profile.workspace_map == profile.watch == linked, answer
    # `--watch-all` answers the workspace question.
    result = connect("--watch-all", answers=["asked", EMAIL, ""])
    assert result.exit_code == 0, result.output
    assert "workspaces (numbers" not in result.output
    assert saved("asked").workspace_map == saved("asked").watch == BOTH


def test_duplicate_workspace_names_both_survive_and_a_name_is_text(
    auth_provider,
) -> None:
    """Two workspaces called `Sales` are two workspaces, not one."""
    auth_provider.workspaces = [
        Workspace(id="aaaaaaaa-1111", name="Sales"),
        Workspace(id="bbbbbbbb-2222", name="Sales"),
        Workspace(id="cccccccc-3333", name="Finance"),
        Workspace(id="ws-1", name="[red]Prod[/red]"),
    ]
    result = connect(answers=["acme", EMAIL, "", ""])
    assert result.exit_code == 0, result.output
    assert "[red]Prod[/red]" in result.output, "printed as text, not as markup"
    # The colliding pair is disambiguated by id; a unique name is left alone.
    assert saved().workspace_map == {
        "Finance": "cccccccc-3333",
        "Sales (aaaaaaaa)": "aaaaaaaa-1111",
        "Sales (bbbbbbbb)": "bbbbbbbb-2222",
        "[red]Prod[/red]": "ws-1",
    }


def test_workspaces_by_hand_and_by_flag(auth_provider) -> None:
    # The list is empty, so the workspaces are typed by hand.
    result = connect(answers=["typed", EMAIL, "", "prod=ws-1", ""])
    assert result.exit_code == 0, result.output
    assert saved("typed").workspace_map == saved("typed").watch == {"prod": "ws-1"}
    prod, dev = ("--workspace", "prod=ws-1"), ("--workspace", "dev=ws-2")
    rows = [
        # `--watch` mirrors `--workspace`: the answer has the same shape.
        ((*prod, *dev, "--watch", "prod=ws-1"), 2, {"prod": "ws-1"}),
        # `--watch-all` must not quietly mean "watch nothing".
        ((*prod, "--watch-all"), 1, {"prod": "ws-1"}),
        # Empty is "nobody chose", which the board reads as every linked one.
        (prod, 1, {}),
    ]
    for n, (flags, linked, watch) in enumerate(rows):
        result = connect("--name", f"c{n}", "--tenant-id", TENANT, *flags)
        assert result.exit_code == 0, (flags, result.output)
        assert len(saved(f"c{n}").workspace_map) == linked, flags
        assert saved(f"c{n}").watch == watch, flags
    assert saved("c0").workspace_map == {"prod": "ws-1", "dev": "ws-2"}


def test_a_workspace_listing_failure_keeps_the_sign_in_and_exits_1(
    auth_provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sign-in is saved, so the person does not sign in again. A failed
    list is no "the account sees no workspace": it exits 1 and says so."""

    def explode(_: object) -> list[Workspace]:
        raise RuntimeError("admin API unavailable")

    monkeypatch.setattr(auth_provider, "list_workspaces", explode)
    hint = "fs clients link <workspace> --profile acme"
    # What stderr held when the client was saved: the hint is not there yet.
    before_save: list[str] = []
    add = ProfileStore.add

    def spy(self, *args, **kwargs):
        sys.stderr.flush()
        before_save.append(sys.stderr.buffer.getvalue().decode())
        return add(self, *args, **kwargs)

    monkeypatch.setattr(ProfileStore, "add", spy)
    result = connect(*BY_FLAG)
    assert result.exit_code == 1, result.output
    assert "no workspace linked" in result.output
    assert "workspaces could not be listed (RuntimeError)" in result.stderr
    assert hint in result.stderr
    assert "admin API unavailable" not in result.output
    assert saved().workspace_map == {}
    (seen,) = before_save
    assert "workspaces could not be listed" in seen and hint not in seen


def test_a_failed_save_after_a_failed_list_prints_no_hint(
    auth_provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hint says the sign-in is saved: with no save, it is not printed."""

    def explode(_: object) -> list[Workspace]:
        raise RuntimeError("admin API unavailable")

    def refuse(self, *args, **kwargs):
        raise ProfileError("profiles.yml could not be written")

    monkeypatch.setattr(auth_provider, "list_workspaces", explode)
    monkeypatch.setattr(ProfileStore, "add", refuse)
    result = connect(*BY_FLAG)
    assert result.exit_code == 2, result.output
    assert "could not be written" in result.stderr
    assert "fs clients link" not in result.stderr


def test_a_failed_list_with_workspaces_typed_by_hand_exits_0(
    auth_provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person typed a workspace after the list failed: it is linked, so
    the client is whole and the command exits 0."""

    def explode(_: object) -> list[Workspace]:
        raise RuntimeError("admin API unavailable")

    monkeypatch.setattr(auth_provider, "list_workspaces", explode)
    result = connect(answers=["typed", EMAIL, "", "prod=ws-1", ""])
    assert result.exit_code == 0, result.output
    assert "workspaces could not be listed" in result.stderr
    assert saved("typed").workspace_map == {"prod": "ws-1"}


@pytest.mark.parametrize(
    ("fails", "flags", "code", "listed"),
    [
        (False, (), 0, True),
        (True, (), 1, False),
        (False, ("--workspace", "prod=ws-1"), 0, None),
    ],
    ids=["listed", "list failed", "named by flag"],
)
def test_json_connect_says_whether_the_workspaces_were_listed(
    two_workspaces, monkeypatch: pytest.MonkeyPatch, fails, flags, code, listed
) -> None:
    if fails:

        def explode(_: object) -> list[Workspace]:
            raise RuntimeError("admin API unavailable")

        monkeypatch.setattr(two_workspaces, "list_workspaces", explode)
    result = runner.invoke(app, ["--json", "connect", *BY_FLAG, "--watch-all", *flags])
    assert result.exit_code == code, result.output
    payload = json.loads(result.stdout)
    assert payload["workspaces_listed"] is listed
    assert bool(payload["workspace_map"]) is (not fails)


# -- json, an existing profile --------------------------------------------


def test_json_mode_prints_the_contract_and_no_blip(
    two_workspaces, forced_tty, estate_client
) -> None:
    result = runner.invoke(app, ["--json", "connect", *BY_EMAIL])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["name"] == "acme"
    assert payload["read_only"] is True
    assert payload["watch"] == BOTH
    assert "token" not in json.dumps(payload).lower().replace("token_cache_name", "")
    assert estate_client.opened == []


def test_connect_names_the_new_active_client_and_the_one_before(
    two_workspaces,
) -> None:
    """The new client is the active one: the line says so and names the client
    that was active before. Under `--json` it is on stderr, not in the object."""
    first = connect(*BY_FLAG)
    assert first.exit_code == 0, first.output
    assert "acme is now the active client\n" in first.stdout
    assert "(was" not in first.output
    second = runner.invoke(
        app, ["--json", "connect", "--name", "beta", "--tenant-id", TENANT]
    )
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["name"] == "beta"
    assert "beta is now the active client (was acme)" in second.stderr
    assert ProfileStore.load().active == "beta"
    third = connect("--name", "gamma", "--tenant-id", TENANT)
    assert third.exit_code == 0, third.output
    assert third.stdout.index("✓ client gamma saved") < third.stdout.index(
        "gamma is now the active client (was beta)"
    )


def test_existing_profile_is_not_clobbered(auth_provider, fake_keyring) -> None:
    assert connect(*BY_FLAG).exit_code == 0
    cache_name = saved().token_cache_name
    again = connect(*BY_FLAG)
    assert again.exit_code == 2
    assert "already exists" in again.output

    forced = connect(*BY_FLAG, "--overwrite", "--accent", "#117865")
    assert forced.exit_code == 0, forced.output
    assert saved().accent_color == "#117865"
    # Same account, same tenant, same cache name: nothing is stranded.
    assert ("fabricsensei", cache_name) in fake_keyring.store


def test_an_overwrite_that_drops_the_write_opt_in_is_journalled(
    auth_provider, fake_keyring
) -> None:
    """`fs connect --overwrite` saves a client with no write opt-in (#145):
    the opt-in it drops is a `done` row of the write journal, with the old
    value. A new client is no change: no row."""
    from fabricsensei.core import state

    def rows() -> list[tuple[str, str, str]]:
        with state.state() as db:
            found = db.execute(
                "SELECT operation, old_value, status FROM write_journal "
                "ORDER BY id"
            ).fetchall()
        return [tuple(row) for row in found]

    assert connect(*BY_FLAG).exit_code == 0
    assert rows() == []
    edited = runner.invoke(app, ["clients", "edit", "acme", "--allow-writes", TENANT])
    assert edited.exit_code == 0, edited.output
    assert len(rows()) == 1
    forced = connect(*BY_FLAG, "--overwrite")
    assert forced.exit_code == 0, forced.output
    assert saved().writes_allowed_tenant == ""
    assert rows()[1:] == [
        ("client.writes-allowed", json.dumps({"writes_allowed_tenant": TENANT}),
         "done"),
    ]  # fmt: skip


# -- credentials ----------------------------------------------------------


def test_failed_sign_in_writes_nothing(
    auth_provider, fake_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(**_: object) -> None:
        raise SignInError("AADSTS70016: authorization declined")

    monkeypatch.setattr(auth_provider, "sign_in", explode)
    assert connect(*BY_FLAG).exit_code == 2
    assert ProfileStore.load().profiles == {}
    assert fake_keyring.store == {}


def test_an_abort_after_sign_in_removes_only_what_the_run_created(
    auth_provider, fake_keyring
) -> None:
    """A failure between the token store and the profile save cleans up."""
    result = connect(*BY_FLAG, "--workspace", "missing-the-equals-sign")
    assert result.exit_code == 2
    assert ProfileStore.load().profiles == {}
    # No profile names this credential, so nothing could ever reach it again.
    assert fake_keyring.store == {}

    # An overwrite that aborts keeps the credential that was there before it.
    assert connect(*BY_FLAG).exit_code == 0
    again = connect(*BY_FLAG, "--overwrite", "--workspace", "broken")
    assert again.exit_code == 2
    assert fake_keyring.store[("fabricsensei", saved().token_cache_name)]


def test_a_ctrl_c_at_the_workspace_prompt_leaves_no_orphaned_credential(
    two_workspaces, fake_keyring
) -> None:
    # Input runs out at the workspace prompt, which Click reports as an abort.
    result = runner.invoke(app, ["connect"], input=f"acme\n{EMAIL}\n\n")
    assert result.exit_code == 2
    assert "nothing was saved" in result.output
    assert two_workspaces.calls != []
    assert fake_keyring.store == {}
    assert ProfileStore.load().profiles == {}


def test_a_keychain_failure_is_a_clean_exit_two(auth_provider, fake_keyring) -> None:
    fake_keyring.fail_on = {"set"}
    result = connect(*BY_FLAG)
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    assert "keychain" in result.output
    assert ProfileStore.load().profiles == {}


def test_a_half_written_credential_pair_is_cleaned_up(
    auth_provider, fake_keyring
) -> None:
    """Token written, cache refused: the abort must not strand the token, so
    the cleanup flag has to be armed before the first write."""
    fake_keyring.fail_after = {"set": 1}
    result = connect(*BY_FLAG)
    assert result.exit_code == 2
    assert "keychain" in result.output
    assert ProfileStore.load().profiles == {}
    # Both writes were attempted, so an empty store is cleanup, not a sign-in
    # that never wrote anything.
    assert fake_keyring.calls["set"] == 2
    assert fake_keyring.store == {}


def test_overwriting_with_a_new_account_removes_only_the_orphaned_credentials(
    auth_provider, fake_keyring
) -> None:
    """A changed account changes the derived cache name. The old pair goes,
    unless another profile still uses it (ADR §8: shared on purpose)."""
    assert connect(*BY_FLAG).exit_code == 0
    old = saved().token_cache_name

    auth_provider.account = "someone.else@example.invalid"
    forced = connect(*BY_FLAG, "--overwrite")
    assert forced.exit_code == 0, forced.output
    new = saved().token_cache_name
    assert new != old
    entries = {username for _, username in fake_keyring.store}
    assert old not in entries
    assert secrets.cache_key(old) not in entries
    assert new in entries

    # `beta` shares the new account with `acme`, and stays signed in with it.
    assert connect("--name", "beta", "--tenant-id", TENANT).exit_code == 0
    auth_provider.account = "a.third@example.invalid"
    forced = connect(*BY_FLAG, "--overwrite")
    assert forced.exit_code == 0, forced.output
    assert saved("beta").token_cache_name == new != saved().token_cache_name
    assert ("fabricsensei", new) in fake_keyring.store
    assert ("fabricsensei", secrets.cache_key(new)) in fake_keyring.store
