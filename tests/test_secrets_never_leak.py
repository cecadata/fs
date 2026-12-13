"""The credential boundary: a token reaches the keychain and nothing else.

The ADR §14 channels this version has: config file, SQLite, stdout/stderr, JSON.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.core import secrets
from fabricsensei.core.config import profiles_path, state_path
from fabricsensei.core.redact import _AUTH_SCHEMES

runner = CliRunner()

TOKEN = "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"
CACHE = "FIXTURE-MSAL-CACHE-NOT-A-REAL-CREDENTIAL"


def _run_wizard(tmp_path: Path) -> str:
    repo = tmp_path / "repo"
    repo.mkdir()
    tenant = ["--tenant-id", "11111111-2222-3333-4444-555555555555"]
    flow = ["--auth-flow", "device-code", "--repo", str(repo)]
    result = runner.invoke(app, ["connect", "--name", "acme", *tenant, *flow])
    assert result.exit_code == 0, result.output
    return result.output


def test_token_goes_to_the_keychain_only(
    auth_provider, fake_keyring, tmp_path: Path
) -> None:
    _run_wizard(tmp_path)
    assert TOKEN in fake_keyring.store.values()


def test_token_is_absent_from_config_and_state(
    auth_provider, tmp_path: Path
) -> None:
    _run_wizard(tmp_path)

    config_bytes = profiles_path().read_bytes()
    assert TOKEN.encode() not in config_bytes

    if state_path().exists():
        assert TOKEN.encode() not in state_path().read_bytes()


def test_token_is_absent_from_command_output(auth_provider, tmp_path: Path) -> None:
    output = _run_wizard(tmp_path)
    assert TOKEN not in output

    for argv in (["clients", "show", "acme"], ["--json", "clients", "show", "acme"]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 0, result.output
        assert TOKEN not in result.output


def test_auth_result_repr_hides_the_token() -> None:
    from fabricsensei.core.auth import AuthResult

    result = AuthResult(
        microsoft_account="operator@example.invalid",
        tenant_id="tenant-1",
        token=TOKEN,
    )
    assert TOKEN not in repr(result)
    assert TOKEN not in str(result)


def test_the_token_and_the_msal_cache_round_trip_apart(fake_keyring) -> None:
    """Cache material is a credential: same store, its own key, never on disk."""
    secrets.store_token("cache-name", TOKEN)
    assert secrets.has_token("cache-name") is True
    assert secrets.load_token("cache-name") == TOKEN
    assert secrets.delete_token("cache-name") is secrets.DeleteOutcome.DELETED
    assert secrets.has_token("cache-name") is False
    assert secrets.delete_token("cache-name") is secrets.DeleteOutcome.ABSENT

    secrets.store_cache("cache-name", CACHE)
    assert secrets.cache_key("cache-name") != "cache-name"
    assert secrets.has_cache("cache-name") is True
    assert secrets.load_cache("cache-name") == CACHE
    # The token entry is untouched by a cache write, and the reverse.
    assert secrets.has_token("cache-name") is False
    # A blank name would file every profile's cache under one shared entry.
    with pytest.raises(ValueError):
        secrets.cache_key("")

    secrets.store_token("cache-name", TOKEN)
    first = secrets.purge("cache-name")
    assert (first.removed, first.complete) == (True, True)
    assert secrets.has_cache("cache-name") is False
    assert secrets.has_token("cache-name") is False
    # Nothing left to remove is still a complete sign-out.
    second = secrets.purge("cache-name")
    assert (second.removed, second.complete) == (False, True)


def test_a_refused_delete_is_not_reported_as_absence(fake_keyring) -> None:
    """The bug this guards: "nothing there" and "it would not go" as one answer."""
    secrets.store_token("cache-name", TOKEN)
    fake_keyring.fail_entries["delete"] = {"cache-name"}
    outcome = secrets.delete_token("cache-name")
    assert outcome is secrets.DeleteOutcome.FAILED
    assert outcome.survived is True
    # The material is demonstrably still there — which is the whole point.
    assert secrets.load_token("cache-name") == TOKEN


def test_a_purge_that_leaves_the_cache_behind_is_not_a_success(fake_keyring) -> None:
    """A surviving MSAL cache is a live refresh token, not a rounding error."""
    secrets.store_token("cache-name", TOKEN)
    secrets.store_cache("cache-name", CACHE)
    fake_keyring.fail_entries["delete"] = {secrets.cache_key("cache-name")}

    result = secrets.purge("cache-name")
    assert result.removed is True  # the token did go
    assert result.complete is False  # but the sign-out is not done
    assert result.surviving == (secrets.CACHE_LABEL,)
    assert secrets.has_cache("cache-name") is True
    # What survived is named by kind — never by value, never by cache name.
    assert TOKEN not in " ".join(result.surviving)
    assert "cache-name" not in " ".join(result.surviving)


# -- the shapes a secret takes in tenant text ----------------------------------

#: Made at run time, so no long run sits in the source for the leak scan.
SECRET = "FAKE" + "x" * 12 + "NOTREAL"
JWT = "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10
SHAPES = [
    (f"call failed: {JWT}", JWT),
    (f"Authorization: Bearer {SECRET}", SECRET),
    (f"Authorization: Token {SECRET}", SECRET),
    (f"Authorization: Negotiate {SECRET}", SECRET),
    (f"authorization: NTLM {SECRET}", SECRET),
    (f"Authorization: {SECRET}", SECRET),
    (f"Authorization: {SECRET} was refused", SECRET),
    (f"Authorization: {SECRET}\nnext line", SECRET),
    (f'{{"Proxy-Authorization": "{SECRET} x"}}', SECRET),
    (f"Authorization: Basic\r\n {SECRET}", SECRET),
    (f"Authorization: Bearer\n{SECRET}", SECRET),
    (f"Authorization: SSWS {SECRET}", SECRET),
    (f"Authorization: ApiKey {SECRET}", SECRET),
    (f'Authorization="ApiKey {SECRET}"', SECRET),
    (f"Authorization: 'SSWS {SECRET}'", SECRET),
    (f"{{'Authorization': 'SSWS {SECRET}'}}", SECRET),
    (f'{{"Authorization": " {SECRET}"}}', SECRET),
    (f'Authorization: " SSWS {SECRET}"', SECRET),
    (f'{{"Authorization": "SharedKey acct:{SECRET}"}}', SECRET),
    (f"Cookie: session={SECRET}; theme=dark", SECRET),
    (f"Set-Cookie: auth={SECRET}; Path=/; HttpOnly", SECRET),
    (f"see https://user:{SECRET}@files.example.invalid/x", SECRET),
    (f"mssql://sa:{SECRET}@db.example.invalid:1433/x", SECRET),
    (f"sftp://deploy:{SECRET}@host.example.invalid", SECRET),
    (f"ftp://{SECRET}@host.example.invalid", SECRET),
    # #313: shapes that `main` leaks too.
    (f"Authorization: SSWS\n{SECRET}", SECRET),
    (f'Authorization = "\tApiKey\n\t{SECRET}"', SECRET),
    (f'Authorization: Bearer "{SECRET}"', SECRET),
    (f"call failed: Bearer '{SECRET}'", SECRET),
    (f'{{\\"Authorization\\": \\"SSWS {SECRET}\\"}}', SECRET),
    (f'{{\\"Authorization\\": \\" {SECRET}\\"}}', SECRET),
    (f"{{'HTTP_AUTHORIZATION': 'SSWS {SECRET}'}}", SECRET),
    (f'Authorization: Digest username="bob", realm="r", nonce="{SECRET}"', SECRET),
    (f'WWW-Authenticate: Digest realm="r", nonce="{SECRET}"', SECRET),
    (f'Proxy-Authorization: Digest username="b", cnonce="{SECRET}"', SECRET),
    (f'{{\'HTTP_AUTHORIZATION\': \'Digest nc=1, response="{SECRET}"\'}}', SECRET),
    (f"Authorization: \" '{SECRET}'\"", SECRET),
    (f"Authorization: SSWS ab'{SECRET}", SECRET),
    (f"Password=ab'{SECRET};Server=x", SECRET),
    (f"{{'password': '{SECRET}'}}", SECRET),
    (f"{{'Cookie': 'session={SECRET}'}}", SECRET),
    (f'Authorization: ""{SECRET}""', SECRET),
    (f'{{"Authorization": " "{SECRET}""}}', SECRET),
    (f"{{'Authorization': ''{SECRET}''}}", SECRET),
    (f"Cookie=session={SECRET}; theme=dark", SECRET),
    (f"{{'HTTP_COOKIE'='session={SECRET}'}}", SECRET),
    (f'Authorization: Bearer ""{SECRET}""', SECRET),
    (f'Authorization: Token token="{SECRET}"', SECRET),
    (f"[('Authorization', 'SSWS {SECRET}')]", SECRET),
    (f"Authorization: SSWS {SECRET},more{SECRET}", SECRET),
    (f"Authorization: abc, {SECRET}", SECRET),
    (f"Cookie: x='{SECRET}'", SECRET),
    (f"Authorization: {SECRET}}}{SECRET}", SECRET),
    (f"Authorization: {SECRET}]{SECRET}", SECRET),
    (f"Authorization: none {SECRET}", SECRET),
    (f"Authorization: NULL {SECRET}", SECRET),
    (f"Authorization: null-{SECRET}", SECRET),
    (f"Cookie: None {SECRET}", SECRET),
    (f"cookie=null; sid={SECRET}", SECRET),
    (f"Cookie: ''{SECRET}", SECRET),
    (f'Cookie: ""{SECRET}', SECRET),
    (f"cookie=Bearer\n{SECRET}", SECRET),
    (f"Cookie: '' {SECRET}", SECRET),
    (f"Cookie: 'x'; sid={SECRET}", SECRET),
    (f'Cookie: "x"; sid={SECRET}', SECRET),
    (f'{{"Authorization": "SSWS token=\\"{SECRET}=\\""}}', SECRET),
    (f'Authorization: SSWS token="{SECRET}="', SECRET),
    (f"('Authorization', 'SSWS t='{SECRET}==')", SECRET),
]
#: A base64 credential ends in `=` or `==`. The pad must not read as the end
#: of a parameter name (`token=`), and the text after the credential (a
#: closing quote, a bracket, a sentence) must not join it.
_SCHEMES = _AUTH_SCHEMES.split("|")
_TRAILERS = ['"}', "'}", "", ")", ".", ">", "/>", "&", ",", ";", " ", "\n", "]"]
_PADDED_FORMS = (
    "{name}: {scheme} {secret}",
    '{name}: "{scheme} {secret}"',
    '{{"{name}": "{scheme} {secret}"',
    "{{'{name}': '{scheme} {secret}'",
)
PADDED = [
    (form.format(name=name, scheme=scheme, secret=SECRET + pad) + trailer, trailer)
    for name in ("Authorization", "Proxy-Authorization")
    for scheme in _SCHEMES
    for pad in ("=", "==")
    for form in _PADDED_FORMS
    for trailer in _TRAILERS
]


@pytest.mark.parametrize(("text", "secret"), SHAPES)
def test_each_secret_shape_is_cut_in_both_redactions(text: str, secret: str) -> None:
    from fabricsensei.core.redact import cut_secrets, redact_text

    for cut in (cut_secrets, redact_text):
        out = cut(text)
        assert secret not in out, (cut.__name__, out)
        assert "<redacted>" in out or "[url]" in out, (cut.__name__, out)


@pytest.mark.parametrize(("text", "trailer"), PADDED)
def test_a_padded_credential_is_cut_and_the_trailer_stays(
    text: str, trailer: str
) -> None:
    """#313: every scheme, `=` and `==` pads, quoted or not, in a header or
    a JSON body or a dict, before every trailer: the credential goes and
    the trailer after it stays."""
    from fabricsensei.core.redact import cut_secrets, redact_text

    for cut in (cut_secrets, redact_text):
        out = cut(text)
        assert SECRET not in out, (cut.__name__, out)
        assert "<redacted>" in out, (cut.__name__, out)
        assert out.endswith(trailer), (cut.__name__, out)


@pytest.mark.parametrize(
    ("text", "cut"),
    [
        (f'{{"Authorization": "Bearer {SECRET}="}}',
         '{"Authorization": "Bearer <redacted>"}'),
        (f"{{'Authorization': 'Basic {SECRET}=='}}",
         "{'Authorization': 'Basic <redacted>'}"),
        (f"Authorization: Bearer {SECRET}=", "Authorization: Bearer <redacted>"),
        (f'Authorization: "Basic {SECRET}=="', 'Authorization: "Basic <redacted>"'),
        (f'Authorization: Token token="{SECRET}="',
         'Authorization: Token token="<redacted>"'),
    ],
)  # fmt: skip
def test_a_padded_credential_is_cut_cleanly(text: str, cut: str) -> None:
    """#313: a `=` pad ends the credential, not a parameter name: the scheme
    and the quotes stay, and nothing of the credential is left."""
    from fabricsensei.core.redact import cut_secrets, redact_text

    assert cut_secrets(text) == cut
    assert redact_text(text) == cut


def test_the_text_after_a_cut_value_stays() -> None:
    """#313: a cut ends where the value ends, so the next key, the next
    header and a Digest `realm` stay for a person to read."""
    from fabricsensei.core.redact import cut_secrets, redact_text

    for text in (
        f'{{"Authorization": "SSWS {SECRET}", "next": "keep-me"}}',
        f'{{\\"Authorization\\": \\"SSWS {SECRET}\\", \\"next\\": \\"keep-me\\"}}',
        f"{{'Cookie': 'session={SECRET}', 'next': 'keep-me'}}",
        f"{{'password': '{SECRET}', 'next': 'keep-me'}}",
        f"Authorization: SSWS\n{SECRET}\nkeep-me: 1",
        f'Authorization: Digest username="b", realm="keep-me", response="{SECRET}"',
    ):
        for cut in (cut_secrets, redact_text):
            out = cut(text)
            assert SECRET not in out, (cut.__name__, out)
            assert "keep-me" in out, (cut.__name__, out)


def test_an_empty_value_and_prose_stay_whole() -> None:
    """#313: an empty value, `None` and `null` are no secret, and `digest`
    in prose is no Digest header: the text after them stays."""
    from fabricsensei.core.redact import cut_secrets, redact_text

    for text in (
        "{'Authorization': '', 'next': 'keep-me'}",
        "{'Authorization': None, 'next': 'keep-me'}",
        '{"Authorization": null, "next": "keep-me"}',
        "{'Cookie': None, 'next': 'keep-me'}",
        "{'Cookie': '', 'next': 'keep-me'}",
    ):
        for cut in (cut_secrets, redact_text):
            assert cut(text) == text, (cut.__name__, cut(text))
    # The word after `digest` goes, as on `main` (`_BEARER_RE`); the pair stays.
    for cut in (cut_secrets, redact_text):
        assert "response=keep-me" in cut("Content digest mismatch, response=keep-me")


#: A run of spaces long enough to show a regex that backtracks over it.
_RUN = " " * 32_000


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization:{_RUN}",
        f'{{"Authorization":{_RUN}""}}',
        f"Authorization: '{_RUN}'x",
        f'Authorization: "{_RUN}"x',
        f"Authorization: Bearer{_RUN}",
        f"Authorization: SSWS{_RUN}\n",
        f"Cookie:{_RUN}",
        f"WWW-Authenticate: Digest{_RUN}response={_RUN}",
        f"password{_RUN}={_RUN}x{_RUN}",
        f"Server ={_RUN}x{_RUN};",
        f"x{_RUN}y{_RUN}z",
    ],
    ids=lambda text: text[:16].strip() or "spaces",
)
def test_every_pattern_is_linear_on_a_run_of_spaces(text: str) -> None:
    """#313: no regex of `core.redact` backtracks over a long run of spaces
    (two quantifiers side by side). Each one, and both redactions, end fast."""
    import re

    from fabricsensei.core import redact

    patterns = [v for v in vars(redact).values() if isinstance(v, re.Pattern)]
    assert patterns
    for run in (*(p.findall for p in patterns), redact.cut_secrets, redact.redact_text):
        took = _fastest(run, text)
        assert took < _BOUND, (getattr(run, "__self__", run), round(took, 3))


@pytest.mark.parametrize("text", ["a-" * 16_000, "a" * 32_000, "a." * 16_000])
def test_a_key_and_an_email_start_once_per_run(text: str) -> None:
    """#313: `_PAIR_RE` and `_EMAIL_RE` try a run of word characters from
    its start only, not from every letter in it, so a long run ends fast."""
    from fabricsensei.core.redact import _EMAIL_RE, _PAIR_RE

    for pattern in (_PAIR_RE, _EMAIL_RE):
        took = _fastest(pattern.findall, text)
        assert took < _BOUND, (pattern.pattern[:24], round(took, 3))


#: Seconds a linear pattern takes at most on these inputs, with room for a
#: slow CI runner. A quadratic one takes many times that.
_BOUND = 1.0


def _fastest(run, text: str) -> float:
    """The best of 3 runs of `run(text)`, in seconds: one slow run (a busy
    runner) does not fail the test."""
    import timeit

    return min(timeit.repeat(lambda: run(text), number=1, repeat=3))


def test_the_json_error_text_cuts_the_secret_and_keeps_the_host() -> None:
    """D3: `--json` error text loses the secret, keeps the URL and host a
    person needs to find the failure."""
    from fabricsensei.core.refresh import STATE_FAILED, RefreshRun

    message = (
        f"GET https://api.example.invalid/v1/load failed. Authorization: "
        f"Bearer {SECRET}. Server=sql01.example.invalid;Password={SECRET};"
    )
    run = RefreshRun(id="1", state=STATE_FAILED, status="Failed", error=message)
    error = run.to_dict()["error"]
    assert SECRET not in error
    assert "https://api.example.invalid/v1/load" in error
    assert "sql01.example.invalid" in error


def test_a_storage_url_keeps_its_container_and_host() -> None:
    """`abfss://container@account...` names a container, not a person."""
    from fabricsensei.core.redact import cut_secrets

    at = "@"  # joined at run time: the leak scan reads `x@y.z` as an email
    for url in (
        f"abfss://ws{at}onelake.dfs.fabric.microsoft.com/LH.Lakehouse/Tables",
        f"wasbs://data{at}acct.blob.core.windows.net/x",
    ):
        assert cut_secrets(url) == url


def test_a_board_row_in_json_carries_no_token_from_a_failure() -> None:
    """D3 on the rows of `fs --json blip`: a model and a run item that failed
    with a token in the tenant text keep the text, minus the token."""
    import json as json_lib

    from fabricsensei.core.refresh import STATE_FAILED
    from test_blip import row, run_item

    text = f"call to https://api.example.invalid failed: Authorization: Bearer {JWT}"
    for made in (
        row("Sales", STATE_FAILED, error=text),
        run_item("Orders", "DataPipeline", STATE_FAILED, error=text),
    ):
        dumped = json_lib.dumps(made.to_dict())
        assert JWT not in dumped
        assert "https://api.example.invalid" in dumped
