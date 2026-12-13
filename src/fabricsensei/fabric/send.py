"""The send step of the write gate (#145): the one place in `src` that uses
an HTTP verb other than GET.

Only `core.gate.execute` reaches it, after the write opt-in, the flag, the
switch, the plan, the confirm and the second plan. A write type never sends:
it declares its `WriteRequest`s, and this function sends one of them. Only
`cli/gate.py` imports this module; the Radar confirm (#146) calls
`cli/gate.py`. `tests/test_run_items.py` and `tests/test_gate.py` hold it.

One read is a POST too: the definition of one item (#80, `read_definition`),
which the verify of `fs deploy` reads back. It has one path shape, bound to
the checked workspace, and goes through the same checks.

The tenant is proved by the token, not by a name: the `tid` claim of the
bearer token the client sends must be the target's tenant. The token is
decoded for that one comparison, never verified, and never printed, logged
or journalled. Nothing else here can print a credential: no header leaves
this function, except the two that name a long-running operation, and a
body leaves only as the parsed JSON of a 2xx answer (`_kept_body`).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from fabricsensei.core.gate import (
    POLL_MAX_INTERVAL,
    SENT_BODY_MAX,
    AccessBinding,
    PipelineBinding,
    Sent,
    WriteRequest,
    tenant_error_of,
)

#: The verbs a write may use. v0.5 writes start or stop something (ADR 0004
#: §5): each is a POST, except the cancel of a model refresh, which the Power
#: BI API takes as a DELETE (#147). A DELETE goes to that one path shape only
#: (`_delete_is_a_refresh_cancel`). A write type that needs another verb adds
#: it here, in a reviewed PR. v0.7 (#156): a PATCH changes the role of the one
#: role assignment the gate bound, and a DELETE also removes that one
#: assignment (`_access_is_bound`). v0.7 (#78): a PATCH changes one schedule,
#: the refresh schedule of one model or one schedule of one run item, in the
#: checked workspace, with the documented body keys only
#: (`_patch_is_a_schedule_change`). Nothing else takes a PATCH.
WRITE_VERBS = frozenset({"POST", "DELETE", "PATCH"})

#: A role assignment of a workspace (#156): the list (a POST adds one) and one
#: assignment by its id (a PATCH changes its role, a DELETE removes it).
_ROLE_ASSIGNMENT = re.compile(
    r"/workspaces/(?P<workspace>[^/]+)/roleAssignments"
    r"(?:/(?P<assignment>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}))?"
)

#: The path segments that grant or take access, in any letter case: a role
#: assignment of the Fabric API, and the `users` or `permissions` of a
#: workspace, a model, a report, a dataflow or an item ("Groups - Add Group
#: User", "Datasets - Post Dataset User", "Items - ... permissions"). No write
#: type may reach one: an access change is the bound role assignment of the
#: Fabric API, or nothing.
ACCESS_SEGMENTS = frozenset({"roleassignments", "users", "permissions"})

#: The roles and the principal types an access change may send.
ACCESS_ROLES = frozenset({"Admin", "Member", "Contributor", "Viewer"})
ACCESS_TYPES = frozenset(
    {"User", "Group", "ServicePrincipal", "ServicePrincipalProfile"}
)

_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _touches_access(path: str) -> bool:
    """A path that changes who can reach a workspace or one of its items: a
    segment of `ACCESS_SEGMENTS`, in any letter case, anywhere in it."""
    segments = urlsplit(path).path.lower().split("/")
    return any(segment in ACCESS_SEGMENTS for segment in segments)


def _access_is_bound(
    request: WriteRequest, workspace_id: str, access: AccessBinding | None
) -> bool:
    """The one role assignment change the gate bound, and nothing else: its
    verb, in the checked workspace, no query. A POST adds the bound principal
    with the bound role to the list. A PATCH sends only the bound role to the
    bound assignment. A DELETE of the bound assignment has no body."""
    if access is None or not workspace_id or request.method != access.method:
        return False
    parts = urlsplit(request.path)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        return False
    match = _ROLE_ASSIGNMENT.fullmatch(parts.path)
    if match is None or match["workspace"] != workspace_id:
        return False
    try:
        body = None if request.body is None else json.loads(request.body)
    except (TypeError, ValueError):
        return False
    assignment = (match["assignment"] or "").lower()
    if request.method == "POST":
        return (
            not assignment
            and _UUID.fullmatch(access.principal_id) is not None
            and access.principal_type in ACCESS_TYPES
            and access.role in ACCESS_ROLES
            and body
            == {
                "principal": {"id": access.principal_id, "type": access.principal_type},
                "role": access.role,
            }
        )
    bound = access.assignment_id.lower()
    if not assignment or _UUID.fullmatch(bound) is None or assignment != bound:
        return False
    if request.method == "PATCH":
        return access.role in ACCESS_ROLES and body == {"role": access.role}
    return request.method == "DELETE" and body is None

#: The two prefixes a write path may start with, each bound to the one
#: workspace the gate checked: the Fabric API, and the Power BI API of a
#: model refresh (a group id is a workspace id). The Power BI path is sent
#: from the root of its host, so it carries its version.
FABRIC_PREFIX = "/workspaces/{workspace_id}/"
POWERBI_PREFIX = "/v1.0/myorg/groups/{workspace_id}/"
#: The only query a write path may carry: a definition update (`fs deploy`).
WRITE_QUERIES = frozenset({"updateMetadata=True"})

#: The one path a DELETE may take: cancel one refresh of one model in the
#: checked workspace. No query, nothing after the refresh id.
_CANCEL_REFRESH = re.compile(
    r"/v1\.0/myorg/groups/(?P<workspace>[^/]+)/datasets/[^/]+/refreshes/[^/]+"
)


#: The two paths a PATCH may take (#78), each in the checked workspace, no
#: query, nothing after the last segment: the refresh schedule of one model
#: ("Datasets - Update Refresh Schedule In Group"), and one schedule of one
#: run item ("Job Scheduler - Update Item Schedule").
_REFRESH_SCHEDULE = re.compile(
    r"/v1\.0/myorg/groups/(?P<workspace>[^/]+)/datasets/[^/]+/refreshSchedule"
)
_ITEM_SCHEDULE = re.compile(
    r"/workspaces/(?P<workspace>[^/]+)/items/[^/]+/jobs/[^/]+/schedules/[^/]+"
)

#: The body keys each schedule PATCH may send, each with the one plain type
#: the API documents. A model: the days, the times, on or off and the zone.
#: `notifyOption` (who gets the failure mail) is not among them: no flag
#: changes it, so a body that names it is refused. A run item: on or off,
#: the configuration, and `executionData`, which the write type sends back
#: exactly as it read it, or leaves out.
REFRESH_SCHEDULE_KEYS: dict[str, type] = {
    "days": list, "times": list, "enabled": bool, "localTimeZoneId": str,
}  # fmt: skip
ITEM_SCHEDULE_KEYS: dict[str, type] = {
    "enabled": bool, "configuration": dict, "executionData": dict,
}  # fmt: skip
#: The keys of a schedule `configuration`, and the documented types.
CONFIGURATION_KEYS: dict[str, type | tuple[type, ...]] = {
    "type": str, "startDateTime": str, "endDateTime": str, "localTimeZoneId": str,
    "times": list, "weekdays": list, "interval": int, "occurrence": dict,
    "recurrence": int,
}  # fmt: skip
CONFIGURATION_TYPES = frozenset({"Cron", "Daily", "Weekly", "Monthly"})


def _plain(value: object) -> bool:
    """A text, a whole number, a boolean, or a list or a mapping of those,
    one level deep."""
    if isinstance(value, (str, int, bool)):
        return True
    if isinstance(value, list):
        return all(isinstance(one, (str, int)) for one in value)
    if isinstance(value, dict):
        return all(isinstance(one, (str, int, bool)) for one in value.values())
    return False


def _typed(body: dict, keys: dict) -> bool:
    """Every key of `body` is one of `keys`, with its type. A boolean is
    never taken for a whole number."""
    for key, value in body.items():
        kind = keys.get(key)
        if kind is None or not isinstance(value, kind):
            return False
        if kind is int and isinstance(value, bool):
            return False
    return bool(body)


def _patch_is_a_schedule_change(request: WriteRequest, workspace_id: str) -> bool:
    """A PATCH changes one schedule in the checked workspace, and does
    nothing else: one of the two path shapes, and a body with the documented
    keys and types of that shape only, nested keys included."""
    parts = urlsplit(request.path)
    if parts.query or parts.fragment or not workspace_id:
        return False
    try:
        body = json.loads(request.body or b"")
    except (TypeError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    model = _REFRESH_SCHEDULE.fullmatch(parts.path)
    if model is not None:
        value = body.get("value")
        return (
            model["workspace"] == workspace_id
            and set(body) == {"value"}
            and isinstance(value, dict)
            and _typed(value, REFRESH_SCHEDULE_KEYS)
            and all(_plain(one) for one in value.values())
        )
    item = _ITEM_SCHEDULE.fullmatch(parts.path)
    if item is None or item["workspace"] != workspace_id:
        return False
    if not _typed(body, ITEM_SCHEDULE_KEYS) or not {"enabled", "configuration"} <= (
        set(body)
    ):
        return False
    config = body["configuration"]
    if "executionData" in body and not _execution_data(body["executionData"]):
        return False
    return (
        _typed(config, CONFIGURATION_KEYS)
        and config.get("type") in CONFIGURATION_TYPES
        and all(_plain(one) for one in config.values())
    )


#: The largest `executionData` a schedule PATCH sends back, as JSON.
EXECUTION_DATA_BYTES = 16 * 1024


def _execution_data(value: object, depth: int = 0) -> bool:
    """`executionData` is JSON data the tenant gave: mappings, lists, text,
    numbers, booleans and nulls, four levels deep at most, 16 KB at most.
    Anything else is not what was read."""
    if depth == 0:
        try:
            if len(json.dumps(value)) > EXECUTION_DATA_BYTES:
                return False
        except (TypeError, ValueError):
            return False
    if value is None or isinstance(value, (str, bool, int, float)):
        return True
    if depth >= 4:
        return False
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _execution_data(one, depth + 1)
            for key, one in value.items()
        )
    if isinstance(value, list):
        return all(_execution_data(one, depth + 1) for one in value)
    return False


#: The one write path outside a workspace (#153): the deploy of one stage of
#: one deployment pipeline. A POST, no query, nothing after `deploy`.
PIPELINE_PREFIX = "/deploymentPipelines/"
_DEPLOY_STAGE = re.compile(
    r"/deploymentPipelines/(?P<pipeline>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/deploy"
)

#: The body keys a stage deploy may send. No `createdWorkspaceDetails` (a
#: deploy makes no workspace) and no `options`.
DEPLOY_KEYS = frozenset({"sourceStageId", "targetStageId", "items", "note"})


#: The one POST that reads (#80): "Items - Get Item Definition" of one item
#: in the checked workspace, for the verify of `fs deploy` (#113 §4). The
#: tenant takes it as a POST, so it goes through this step and its checks.
#: Strict uuids, no query (no `format`), no body, nothing after
#: `getDefinition`. `cli/gate.py` sends it only after a send of the same run.
_GET_DEFINITION = re.compile(
    r"/workspaces/(?P<workspace>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/items/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/getDefinition"
)

#: The largest definition answer a read keeps, in bytes: a model definition
#: is far over `SENT_BODY_MAX`, and the verify reads its parts.
DEFINITION_BODY_MAX = 64 * 1024 * 1024


def definition_read_is_bound(path: str, workspace_id: str) -> bool:
    """The path is the definition of one item in the checked workspace, in
    the one shape `_GET_DEFINITION` takes, and nothing else."""
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        return False
    match = _GET_DEFINITION.fullmatch(parts.path)
    return bool(workspace_id) and match is not None and (
        match["workspace"] == workspace_id
    )


def _deploy_is_bound(
    request: WriteRequest, workspace_id: str, pipeline: PipelineBinding | None
) -> bool:
    """A POST that deploys the one pipeline, from the one source stage to the
    one target stage the gate bound to the checked workspace
    (`core.gate.bind_pipeline`), and nothing else: no other pipeline, no
    other sub-path, no other source or target stage. The stage → workspace
    bind is checked at each plan, right before this send and after the
    deploy (`core.gate.execute`), not here: Fabric takes stage ids."""
    if pipeline is None or not workspace_id or request.method != "POST":
        return False
    parts = urlsplit(request.path)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        return False
    match = _DEPLOY_STAGE.fullmatch(parts.path)
    if match is None or match["pipeline"].lower() != pipeline.pipeline_id.lower():
        return False
    try:
        body = json.loads(request.body or b"")
    except (TypeError, ValueError):
        return False
    if not isinstance(body, dict) or not set(body) <= DEPLOY_KEYS:
        return False
    target = str(body.get("targetStageId") or "").lower()
    source = str(body.get("sourceStageId") or "").lower()
    return (
        target == pipeline.target_stage_id.lower()
        and source == pipeline.source_stage_id.lower()
        and source != target
    )


def _path_is_bound(path: str, workspace_id: str) -> bool:
    """The request stays inside the one workspace the gate checked."""
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or not workspace_id:
        return False
    # A write sends the path the plan showed: no fragment, and no query but
    # the one a definition update names.
    if "#" in path or (parts.query and parts.query not in WRITE_QUERIES):
        return False
    segments = parts.path.split("/")
    if any(s in {".", ".."} for s in segments) or "%" in parts.path:
        return False
    if "\\" in path or "//" in parts.path:
        return False
    return any(
        parts.path.startswith(prefix.format(workspace_id=workspace_id))
        for prefix in (FABRIC_PREFIX, POWERBI_PREFIX)
    )


def _delete_is_a_refresh_cancel(path: str, workspace_id: str) -> bool:
    """A DELETE cancels one refresh of a model in the checked workspace, and
    does nothing else."""
    parts = urlsplit(path)
    match = _CANCEL_REFRESH.fullmatch(parts.path)
    return (
        match is not None
        and not parts.query
        and not parts.fragment
        and match["workspace"] == workspace_id
    )


def token_tenant(http: httpx.Client) -> str | None:
    """The `tid` claim of the bearer token this client sends, or `None`.

    The client must carry the token as its own `Authorization` header and
    have no auth flow that could send another one. The payload is decoded
    without a check of the signature: it is only compared, never trusted
    for anything else, and never returned whole.
    """
    if http.auth is not None or _has_request_hooks(http):
        return None
    return _tid_of(http.headers.get("authorization", ""))


def tenant_matches(http: httpx.Client, tenant_id: str) -> bool:
    """Whether the token this client sends is for `tenant_id`."""
    claimed = token_tenant(http)
    return claimed is not None and claimed == tenant_id.strip().lower()


#: The claims that name the signed-in user, in the order they are read.
USER_CLAIMS = ("upn", "preferred_username")
#: The claims that name a guest (B2B) user, whose token carries neither of
#: the above: read only when both are missing. `unique_name` can carry the
#: home issuer before a `#` (`live.com#guest@example.com`): it is cut off.
GUEST_CLAIMS = ("email", "unique_name")


def _claim(claims: Mapping[str, Any], names: tuple[str, ...]) -> str | None:
    """The first of `names` that holds text, trimmed and case folded."""
    for name in names:
        value = claims.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    return None


def account_matches(http: httpx.Client, account: str) -> bool:
    """Whether the token this client sends is for the user `account`, the
    profile's account (#155): its `upn`, else its `preferred_username`,
    matched without case. A guest token with neither is matched on its
    `email`, else its `unique_name`. No claim, or another user: refused. A
    write plans as that account, so a token of another user of the same
    tenant is refused. The claim is compared, never returned, printed or
    journalled."""
    if http.auth is not None or _has_request_hooks(http):
        return False
    claims = _claims_of(http.headers.get("authorization", ""))
    user = _claim(claims, USER_CLAIMS)
    if user is None:
        guest = _claim(claims, GUEST_CLAIMS)
        user = guest.rpartition("#")[2] if guest else None
    wanted = (account or "").strip().casefold()
    return bool(wanted) and user == wanted


def _has_request_hooks(http: httpx.Client) -> bool:
    """A request event hook can change the token, the URL or the body after
    the checks. A client with one is refused."""
    return bool(http.event_hooks.get("request"))


def _claims_of(authorization: str) -> dict[str, Any]:
    """The claims of one `Authorization` header value, or `{}`. Decoded for
    a comparison only: the signature is not checked."""
    scheme, _, token = authorization.partition(" ")
    parts = token.split(".")
    if scheme.lower() != "bearer" or len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _tid_of(authorization: str) -> str | None:
    """The `tid` claim of one `Authorization` header value, or `None`."""
    tid = _claims_of(authorization).get("tid")
    return tid.strip().lower() if isinstance(tid, str) and tid.strip() else None


def send_write(
    http: httpx.Client,
    request: WriteRequest,
    *,
    workspace_id: str,
    tenant_id: str,
    pipeline: PipelineBinding | None = None,
    access: AccessBinding | None = None,
    last_check: Callable[[], None] | None = None,
) -> Sent:
    """Send one write request into one workspace of one tenant.

    `last_check` is the gate's last check (the profile read from disk again,
    a stage deploy's stages read again). It runs on the built and checked
    request, right before `http.send`: nothing runs between the two.

    The request is built first, and the token, the URL and the body are
    checked on that built request, which is then sent as it is. A client
    with a request event hook is refused: a hook runs after the checks. No
    redirect is followed: a 3xx answer is a failure. Returns what `Sent`
    keeps.

    A path under `/deploymentPipelines/` is the deploy of the stage that
    `pipeline` binds, or it is refused (#153). A role assignment path is the
    one change `access` binds, or it is refused (#156). Any other PATCH is the
    change of one schedule (#78), or it is refused: a PATCH passes exactly
    one of the two fences."""
    return _send(
        http,
        request,
        workspace_id=workspace_id,
        tenant_id=tenant_id,
        pipeline=pipeline,
        access=access,
        body_max=SENT_BODY_MAX,
        last_check=last_check,
    )


def read_definition(
    http: httpx.Client,
    path: str,
    *,
    workspace_id: str,
    tenant_id: str,
    last_check: Callable[[], None] | None = None,
) -> Sent:
    """The one read that is a POST (#80): the definition of one item in the
    checked workspace. Any other shape is refused before the send; the
    shape that passes goes through every check of `send_write`. The answer
    keeps a body up to `DEFINITION_BODY_MAX`."""
    if not definition_read_is_bound(path, workspace_id):
        raise ValueError(
            "a read by POST is only the definition of one item in the target "
            "workspace"
        )
    return _send(
        http,
        WriteRequest("POST", path),
        workspace_id=workspace_id,
        tenant_id=tenant_id,
        pipeline=None,
        access=None,
        body_max=DEFINITION_BODY_MAX,
        last_check=last_check,
    )


def _send(
    http: httpx.Client,
    request: WriteRequest,
    *,
    workspace_id: str,
    tenant_id: str,
    pipeline: PipelineBinding | None,
    access: AccessBinding | None,
    body_max: int,
    last_check: Callable[[], None] | None = None,
) -> Sent:
    """The checks and the one send of `send_write` and `read_definition`:
    the pipeline fence (#153), the access and schedule PATCH fences (#156,
    #78), the DELETE fence, and the token `tid` on the client and on the
    built request."""
    if request.method not in WRITE_VERBS:
        raise ValueError(f"{request.method!r} is not a write verb of the gate")
    if request.path.startswith(PIPELINE_PREFIX):
        if not _deploy_is_bound(request, workspace_id, pipeline):
            raise ValueError("a pipeline path is only the deploy of the bound stage")
    elif not _path_is_bound(request.path, workspace_id):
        raise ValueError(
            "the request path is not inside the target workspace, or holds "
            "a query or a fragment"
        )
    if _touches_access(request.path):
        if not _access_is_bound(request, workspace_id, access):
            raise ValueError(
                "a role assignment path or a PATCH is only the bound access change"
            )
    elif request.method == "PATCH":
        if not _patch_is_a_schedule_change(request, workspace_id):
            raise ValueError(
                "a role assignment path or a PATCH is only the bound access "
                "change or the change of one schedule"
            )
    elif request.method == "DELETE" and not _delete_is_a_refresh_cancel(
        request.path, workspace_id
    ):
        raise ValueError("a DELETE is only the cancel of one model refresh")
    if _has_request_hooks(http):
        raise ValueError("the client has a request hook")
    if not tenant_matches(http, tenant_id):
        raise ValueError("the token is not for the target tenant")
    body = request.body
    if body is not None and not isinstance(body, bytes):
        raise ValueError("the request body was not frozen at plan time")
    built = http.build_request(
        request.method,
        request.path,
        content=body,
        headers={"content-type": "application/json"} if body is not None else None,
    )
    # The checks again, on the very request that goes out.
    claimed = _tid_of(built.headers.get("authorization", ""))
    if claimed is None or claimed != tenant_id.strip().lower():
        raise ValueError("the token is not for the target tenant")
    base = http.base_url
    want = base.path.rstrip("/") + urlsplit(request.path).path
    if built.url.host != base.host or built.url.path != want:
        raise ValueError("the request left the target workspace")
    if built.content != (body or b""):
        raise ValueError("the request body is not the planned body")
    # The gate's last check, on the request as it is built and checked: a
    # profile edited while the request was built sends nothing.
    if last_check is not None:
        last_check()
    left = sent_clock()
    response = http.send(built, follow_redirects=False)
    return Sent(
        status=response.status_code,
        location=response.headers.get("Location"),
        operation_id=response.headers.get("x-ms-operation-id"),
        body=_kept_body(response, body_max),
        retry_after=retry_after(response.headers.get("Retry-After")),
        sent_utc=left,
        tenant_error=_tenant_error(response),
    )


def _tenant_error(response: httpx.Response) -> str:
    """The error code and message of a refused send (`gate.tenant_error_of`):
    a 4xx or 5xx answer with a JSON body up to `SENT_BODY_MAX` bytes. No
    header, and nothing of a 2xx answer. It never fails: the status line of
    an answered step must stand whatever the body holds."""
    if response.status_code < 400:
        return ""
    try:
        content = response.content
        if not content or len(content) > SENT_BODY_MAX:
            return ""
        return tenant_error_of(json.loads(content))
    except Exception:  # noqa: BLE001 - the reason is extra, the status is not
        return ""


def sent_clock() -> datetime:
    """When a request leaves, in UTC (`Sent.sent_utc`). Tests replace it."""
    return datetime.now(UTC)


def _kept_body(response: httpx.Response, limit: int = SENT_BODY_MAX) -> Any:
    """The parsed JSON of a 2xx answer with a JSON content type, up to
    `limit` bytes. Anything else keeps no body. Never a header."""
    if not 200 <= response.status_code < 300:
        return None
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind != "application/json" and not kind.endswith("+json"):
        return None
    content = response.content
    if not content or len(content) > limit:
        return None
    try:
        return json.loads(content)
    except ValueError:
        return None


def retry_after(value: str | None) -> int | None:
    """`Retry-After` as whole seconds, capped at the longest wait of the
    gate's `poll`. Only the delta form: a value that is no whole number of
    seconds is no wait."""
    text = (value or "").strip()
    if not text.isdigit():
        return None
    return min(int(text), int(POLL_MAX_INTERVAL))
