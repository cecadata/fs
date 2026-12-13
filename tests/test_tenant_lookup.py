"""`fabric.tenant` — the tenant id of a domain, from a synthetic OpenID answer.

No test here sends a request. The answer comes from `httpx.MockTransport`, and
every domain and id is made up.
"""

from __future__ import annotations

import httpx
import pytest

from conftest import load_rest_fixture
from fabricsensei.fabric import tenant

FOUND = "22222222-3333-4444-5555-666666666666"
NIL = "00000000-0000-0000-0000-000000000000"
HOST = "https://login.microsoftonline.com"

#: Only a GUID as the first path segment of the one host counts.
ISSUERS = [
    (f"{HOST}/{FOUND}/v2.0", FOUND),
    (f"{HOST}/{FOUND.upper()}/v2.0", FOUND),
    # Another host, scheme, port or user part is refused, GUID or not.
    (f"https://sts.example/{FOUND}/extra", ""),
    (f"http://login.microsoftonline.com/{FOUND}/v2.0", ""),
    (f"https://login.microsoftonline.com:8443/{FOUND}/v2.0", ""),
    (f"https://user@login.microsoftonline.com/{FOUND}/v2.0", ""),
    (f"https://login.microsoftonline.com.sts.example/{FOUND}/v2.0", ""),
    (f"//login.microsoftonline.com/{FOUND}/v2.0", ""),
    (f"{HOST}//{FOUND}/v2.0", ""),
    (f"{HOST}/{NIL}/v2.0", ""),
    ("https://[bad/", ""),
    (HOST + "/{tenantid}/v2.0", ""),
    (f"{HOST}/common/v2.0", ""),
    (f"{HOST}/v2.0/{FOUND}", ""),
    (f"{HOST}/{FOUND}0/v2.0", ""),
    ("", ""),
    (None, ""),
    (42, ""),
]

NOT_A_DOMAIN = [
    "", "common", "organizations", "localhost", "home.example/../common",
    "home.example/v2.0", "home.example?x=1", "home.example#x", "user@home.example",
    "-home.example", "home..example", "home.example:443", "a b.example",
]  # fmt: skip

NOT_A_TENANT_ID = [
    "", "common", "organizations", "consumers", "home.example", "1234", NIL,
    f"{FOUND}/v2.0",
]  # fmt: skip

#: What a failed lookup sets on the fake, and the words the error carries.
FAILED = [
    ({"status": 404, "body": {"error": "invalid_tenant"}}, "HTTP 404"),
    ({"body": load_rest_fixture("openid_configuration_no_guid")}, "names no tenant id"),
    ({"body": {"issuer": f"https://sts.example/{FOUND}/v2.0"}}, "names no tenant id"),
    ({"error": httpx.ConnectTimeout("synthetic timeout")}, "timed out"),
    ({"error": httpx.ConnectError("proxy.internal.example refused")}, "ConnectError"),
    ({"body": []}, ""),
    ({"body": "text"}, ""),
    ({"body": {"issuer": None}}, ""),
    ({"body": {}}, ""),
]


def error_of(kind: type[Exception], call, value: object) -> str | None:
    """The text of the error `call(value)` raises, or None when it raises none."""
    try:
        call(value)
    except kind as raised:
        return str(raised)
    return None


def test_the_lookup_is_one_get_of_the_domain_and_nothing_else(openid_lookup) -> None:
    url = f"{HOST}/home.example/v2.0/.well-known/openid-configuration"
    assert tenant.discovery_url(" Home.Example. ") == url
    assert tenant.find_tenant_id("home.example") == FOUND
    (request,) = openid_lookup.requests
    assert request.method == "GET"
    assert str(request.url) == url
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers


def test_the_real_client_follows_no_redirect_and_waits_five_seconds() -> None:
    with tenant.http_client() as client:
        assert client.follow_redirects is False
        assert client.timeout == httpx.Timeout(tenant.TIMEOUT)
        assert "authorization" not in client.headers


def test_only_a_guid_as_the_first_path_segment_counts() -> None:
    for issuer, found in ISSUERS:
        assert tenant.issuer_tenant_id(issuer) == found, issuer


def test_every_failed_lookup_is_a_tenant_lookup_error(openid_lookup) -> None:
    for change, words in FAILED:
        openid_lookup.status, openid_lookup.error = 200, None
        for name, value in change.items():
            setattr(openid_lookup, name, value)
        said = error_of(tenant.TenantLookupError, tenant.find_tenant_id, "home.example")
        assert said is not None and words in said, change
        # A transport failure is named by class only.
        assert "proxy.internal.example" not in said, change


def test_an_answer_that_is_not_json_is_a_failed_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text="<html>"))
    monkeypatch.setattr(
        tenant, "http_client", lambda: httpx.Client(transport=transport)
    )
    with pytest.raises(tenant.TenantLookupError, match="not JSON"):
        tenant.find_tenant_id("home.example")


def test_a_string_that_is_no_domain_sends_no_request(openid_lookup) -> None:
    for domain in NOT_A_DOMAIN:
        said = error_of(ValueError, tenant.find_tenant_id, domain)
        assert said is not None and "not a domain name" in said, domain
        assert openid_lookup.requests == [], domain
    for domain in ("home.xn--p1ai", "xn--80ak6aa92e.example"):
        assert tenant.clean_domain(domain) == domain, "a punycode label is a domain"


def test_a_tenant_id_is_a_guid_and_nothing_else() -> None:
    for value in NOT_A_TENANT_ID:
        said = error_of(ValueError, tenant.clean_tenant_id, value)
        assert said is not None and "is not a tenant id" in said, value
    assert tenant.clean_tenant_id(f" {FOUND.upper()} ") == FOUND


def test_the_domain_of_an_email() -> None:
    assert tenant.email_domain("operator@home.example") == "home.example"
    assert tenant.email_domain(" Operator@Sub.Home.Example ") == "sub.home.example"
    for email in ("operator", "@home.example", "operator@", ""):
        assert error_of(ValueError, tenant.email_domain, email) is not None, email


def test_the_offline_guard_covers_both_httpx_transports() -> None:
    """`conftest.no_socket` replaces both sends. The patch is read, not run."""
    assert httpx.HTTPTransport.handle_request.__name__ == "refuse"
    assert httpx.AsyncHTTPTransport.handle_async_request.__name__ == "refuse_async"
