"""Find a tenant id from a domain (ADR 0004 §8).

`fs connect` asks a work email, not a tenant id. The tenant id comes from
Microsoft's public OpenID configuration document:

    GET https://login.microsoftonline.com/<domain>/v2.0/.well-known/openid-configuration

Documented at
https://learn.microsoft.com/en-us/entra/identity-platform/v2-protocols-oidc.
That page says the `{tenant}` segment "can be the domain name of the Microsoft
Entra tenant or the tenant ID in GUID format". It does not show `issuer` in its
sample response, it does not say what a custom domain returns, and it gives no
status code for an unknown domain. So this module trusts one thing only: a GUID
as the first path segment of `issuer`. Every other answer is a
`TenantLookupError`, and the wizard then asks for the tenant id.

The request is public. It carries no token, no cookie and no account name: only
the domain, in the path. It is a GET, it follows no redirect, and it never
goes through `FabricClient`, which exists to send a bearer token.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx

#: The Azure public cloud authority. National clouds have their own, and a
#: tenant there takes `--tenant-id`.
AUTHORITY_HOST = "login.microsoftonline.com"
AUTHORITY = f"https://{AUTHORITY_HOST}"

#: Seconds. The wizard waits on this before the first prompt after the domain,
#: and a lookup that fails has a fallback, so it does not wait long.
TIMEOUT = 5.0

#: Where a person finds the id by hand. One line, shown when the lookup fails.
#: Source: https://learn.microsoft.com/en-us/entra/fundamentals/how-to-find-tenant
WHERE_TO_FIND = (
    "Find the tenant id at entra.microsoft.com › Entra ID › Overview › "
    "Properties › Tenant ID."
)

_GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")

#: The nil GUID. It has the shape of a tenant id and names no tenant.
_NIL_GUID = "00000000-0000-0000-0000-000000000000"

#: A DNS name: labels of letters, digits and hyphens, at least one dot. The
#: last label is letters, or a punycode label (`xn--…`). The domain goes into
#: a URL path, so nothing else is let through. The reserved authorities
#: `common`, `organizations` and `consumers` have no dot.
_DOMAIN = re.compile(
    r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,63}|xn--[a-z0-9-]{0,58}[a-z0-9])"
)


class TenantLookupError(RuntimeError):
    """The lookup did not give a tenant id. The message is ours, never remote."""


def clean_tenant_id(value: str) -> str:
    """`value` as a tenant id, or `ValueError`.

    A tenant id is a GUID. The words `common`, `organizations` and `consumers`
    are sign-in authorities and not tenants, and the nil GUID names nothing.
    """
    cleaned = value.strip().lower()
    if not _GUID.fullmatch(cleaned) or cleaned == _NIL_GUID:
        raise ValueError(
            f"{value.strip()!r} is not a tenant id. A tenant id is a GUID: "
            "8-4-4-4-12 hex digits."
        )
    return cleaned


def clean_domain(domain: str) -> str:
    """`domain` in the one form the lookup sends, or `ValueError`."""
    cleaned = domain.strip().rstrip(".").casefold()
    if not _DOMAIN.fullmatch(cleaned):
        raise ValueError(f"{domain.strip()!r} is not a domain name.")
    return cleaned


def email_domain(email: str) -> str:
    """The domain of a work email, or `ValueError`."""
    local, at, domain = email.strip().rpartition("@")
    if not at or not local:
        raise ValueError(f"{email.strip()!r} is not an email address.")
    return clean_domain(domain)


def discovery_url(domain: str) -> str:
    """The OpenID configuration document of `domain`'s tenant."""
    return f"{AUTHORITY}/{clean_domain(domain)}/v2.0/.well-known/openid-configuration"


def issuer_tenant_id(issuer: object) -> str:
    """The tenant id in `issuer`, or `""`.

    Only `https://login.microsoftonline.com/<GUID>/…` counts: that scheme, that
    host with no port and no user part, and the GUID as the first path segment.
    """
    if not isinstance(issuer, str):
        return ""
    try:
        parts = urlsplit(issuer)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != AUTHORITY_HOST:
        return ""
    segment = parts.path.removeprefix("/").partition("/")[0]
    try:
        return clean_tenant_id(segment) if segment == segment.strip() else ""
    except ValueError:
        return ""


def http_client() -> httpx.Client:
    """The client the lookup sends with. Tests replace it with a fake."""
    return httpx.Client(timeout=TIMEOUT, follow_redirects=False)


def find_tenant_id(domain: str) -> str:
    """The tenant id of the Entra tenant that owns `domain`.

    Raises `ValueError` for a string that is not a domain name, before any
    request. Raises `TenantLookupError` when the answer holds no tenant id: a
    transport failure or timeout, a status other than 200, a body that is not
    a JSON object, or an `issuer` with no GUID.
    """
    url = discovery_url(domain)
    try:
        with http_client() as client:
            response = client.get(url)
    except httpx.TimeoutException:
        raise TenantLookupError("the lookup timed out") from None
    except httpx.HTTPError as exc:
        # By class name: a transport message can hold a proxy address.
        raise TenantLookupError(
            f"the lookup did not connect ({type(exc).__name__})"
        ) from None
    if response.status_code != httpx.codes.OK:
        raise TenantLookupError(f"the lookup answered HTTP {response.status_code}")
    try:
        document = response.json()
    except ValueError:
        raise TenantLookupError("the lookup answer was not JSON") from None
    issuer = document.get("issuer") if isinstance(document, dict) else None
    tenant_id = issuer_tenant_id(issuer)
    if not tenant_id:
        raise TenantLookupError("the lookup answer names no tenant id")
    return tenant_id
