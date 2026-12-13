"""The write gate in the shell (#145): the plan print, the typed confirm, the
plan hash, and the result line.

A write command (#76 refresh, #147 cancel, #148 SQL endpoint refresh, the v0.6
deploys) is a `WriteType` in its own module in `core/writes/`, plus one call:

    code = run_write(write, Target(profile, workspace), json_mode=...,
                     plan_hash=plan_hash)
    raise typer.Exit(code)

with `PlanHashOption` as its `--plan-hash` option. The Radar confirm (#146)
calls this module too. This module is the only one that imports the send step
(`fabric/send.py`).

The caller passes no client and no reader: `open_session` builds both from
`target.profile`, after the write opt-in, so a write can reach no other tenant.
Plain text in the style of `fs clients`: no screen.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
import typer

from fabricsensei.cli.context import EXIT_CLEAN, EXIT_ERROR, ask
from fabricsensei.cli.render import (
    console,
    emit_json,
    safe_text,
    stdout_is_tty,
    unanswered,
)
from fabricsensei.cli.screens.radar_writes import PaneConfirm
from fabricsensei.cli.tokens import GLYPH_FAIL, GLYPH_PASS, GLYPH_WARN, OK_GREEN
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import gate
from fabricsensei.core.profiles import Profile
from fabricsensei.fabric import client as fabric_client
from fabricsensei.fabric import estate
from fabricsensei.fabric import send as send_step

#: The `--plan-hash` option of every write command.
PlanHashOption = Annotated[
    str | None,
    typer.Option(
        "--plan-hash",
        help="Run the plan a person saw: the hash it printed. One run, 10 minutes.",
    ),
]

#: The `--plan` option of every write command (#87): the plan and a plan
#: hash, on a terminal too, and nothing sent. A clean plan exits 0, so an
#: agent can run `<write> --plan` as a read.
PlanOption = Annotated[
    bool,
    typer.Option(
        "--plan",
        help="Print the plan and a plan hash, and send nothing. Exit 0 on a "
        "clean plan.",
    ),
]

#: click's `UsageError`, found by name as `cli/__init__.py` finds it. The
#: root group turns it into exit 2 with `unanswered` `usage`.
UsageError = next(
    base for base in typer.BadParameter.__mro__ if base.__name__ == "UsageError"
)

PLAN_WITH_HASH = (
    "--plan prints a plan and sends nothing: it does not go with --plan-hash."
)
PLAN_DONE = "plan only — nothing was sent."
PLAN_ON_SCREEN = (
    "--plan prints a plan in the shell: the Radar pane has no plan-only "
    "confirm — nothing was sent."
)
#: What `unanswered` names for a line the parser or a flag check refuses.
REFUSED_USAGE = "usage"


def plan_flags(plan: bool, plan_hash: str | None) -> None:
    """A usage error for `--plan` with `--plan-hash`, before any read. An
    empty hash (`--plan-hash ""`) is a hash that was given."""
    if plan and plan_hash is not None:
        raise UsageError(PLAN_WITH_HASH)

#: Every line a person sees from the gate. Listed here, so a review sees them.
PLAN_HEAD = "plan · {operation} · {profile}/{workspace} · stage {stage}"
PLAN_DOES = "  {does}"
PLAN_REACHES = "  reaches {reaches}"
PLAN_WARNING = "  " + GLYPH_WARN + " {warning}"
PLAN_ROW = "  {what}: {before} → {after}"
PLAN_BLOCK_HEAD = "  {what}:"
PLAN_BLOCK_SIDE = "    {side}:"
PLAN_BLOCK_LINE = "      {line}"
NOOP = "{glyph} already in the planned state — nothing was sent."
ASK_WORKSPACE = "  type the workspace name to confirm"
ASK_PROD = "  this workspace is prod — type prod to confirm"
HASH_LINE = "plan hash: {plan_hash} (one run, 10 minutes)"
#: A write to this workspace that a stop cut at its send (`gate.INTERRUPTED`).
INTERRUPTED_BEFORE = (
    "{glyph} a write to this workspace was stopped at its send ({started} UTC): "
    "the tenant may have taken it. Check the workspace before you send again."
)
NO_TERMINAL = (
    "no terminal to confirm on — run the same command again with "
    "--plan-hash {plan_hash}"
)
NO_SIGN_IN = "{detail} — nothing was sent."
READ_FAILED = "the tenant could not be read ({call}) — nothing was sent."
TOKEN_TENANT = "the sign-in token is not for the client's tenant"
WRONG_TENANT = f"{TOKEN_TENANT} — nothing was sent."
TOKEN_ACCOUNT = "the sign-in token is not for the client's account"
WRONG_ACCOUNT = (
    f"{TOKEN_ACCOUNT} — nothing was sent. `fs auth login` signs in as it."
)

#: Why a write stopped: the token is for another user than the profile's
#: account (#155). Every plan acts as that account.
REFUSED_ACCOUNT = gate.REFUSED_ACCOUNT
DONE_LINE = "{glyph} done and verified · journal row {journal_ids}"
#: The end of the done line when the write names a next step (#150).
DONE_NEXT = " · next: `{next_step}`"
FAILED_LINE = (
    "{glyph} {detail} — journal row {journal_ids} keeps the old value. "
    "It keeps no secret value, so a secret cannot be restored from it. "
    "Read the tenant before you run it again."
)


#: Why a write stopped when the tenant could not be read for its plan.
REFUSED_READ = "read"

#: A write path of the Power BI API (`fabric/send.py`, `POWERBI_PREFIX`).
POWERBI_PATH = "/v1.0/myorg/groups/"

#: The paths of a deployment pipeline (#153), from the Fabric base.
PIPELINE_PATH = "/deploymentPipelines"

#: Why a write stopped: a read would take the call budget below its reserve.
REFUSED_BUDGET = gate.REFUSED_BUDGET
NO_BUDGET = (
    "{profile}: the call budget is down to its reserve of {keep} calls — "
    "nothing was sent. Wait, then plan again."
)
NO_BUDGET_FOR = (
    "{profile}: this write can spend {need} calls, and the budget has {left} "
    "above its reserve of {keep} — nothing was sent. Wait, then plan again."
)
READ_OUTSIDE ="a read outside the target workspace was refused — nothing was sent."

#: Why a write stopped before its plan: the target is the account's own "My
#: workspace". Its Power BI paths are `/myorg/...`, which no send may take.
REFUSED_PERSONAL = "personal"
PERSONAL_WORKSPACE = "fs does not write to My workspace — nothing was sent."
PERSONAL_UNKNOWN = (
    "fs could not tell whether this is My workspace — nothing was sent."
)


#: The last segment of the one read that is a POST (#80): a path that ends
#: in it, in any case, goes to the send step's `read_definition`, never to
#: the GET reader.
DEFINITION_READ = "getdefinition"


def names_definition(path: str) -> bool:
    """The last segment of the path (no query, no fragment) is
    `getDefinition`, in any case. A query or a name that holds the word is
    an ordinary GET."""
    last = urlsplit(path).path.rsplit("/", 1)[-1]
    return last.lower() == DEFINITION_READ


#: Why a write stopped: a workspace it reads in is not linked to its client.
NOT_LINKED = gate.NOT_LINKED


def read_is_bound(
    path: str,
    workspace_id: str,
    operations: set[str],
    also: Collection[str] = (),
    pipeline: gate.PipelineBinding | None = None,
) -> bool:
    """A read of a write stays where its send may go: the target workspace,
    by the Fabric path or the Power BI path, or a long-running operation
    whose id this run's send step got back. `also` holds the ids of the
    other linked workspaces of the same client that the write type reads in
    (`reads_in`, #151): a GET there, never a send. `pipeline` is the one
    deployment pipeline of a stage deploy (#153): its own path, its stage
    list and the items of one of its stages, and no other pipeline."""
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or not workspace_id:
        return False
    if "%" in parts.path or "\\" in path or "//" in parts.path:
        return False
    if any(s in {".", ".."} for s in parts.path.split("/")):
        return False
    operation = fabric_client.OPERATION_PATH.fullmatch(parts.path)
    if operation is not None:
        return not parts.query and operation["id"].lower() in operations
    found = fabric_client.PIPELINE_READ_PATH.fullmatch(parts.path)
    if found is not None or parts.path.startswith(PIPELINE_PATH):
        return (
            found is not None
            and pipeline is not None
            and not parts.query
            and found["pipeline"].lower() == pipeline.pipeline_id.lower()
        )
    for bound in (workspace_id, *also):
        if not bound:
            continue
        fabric = f"/workspaces/{bound}"
        if (
            parts.path == fabric
            or parts.path.startswith(f"{fabric}/")
            or parts.path.startswith(f"{POWERBI_PATH}{bound}/")
        ):
            return True
    return False


def _operation_ids(answer: gate.Sent) -> set[str]:
    """The ids of the long-running operations an answer names: the
    `x-ms-operation-id` header, and a `Location` of an operation."""
    found: set[str] = set()
    header = str(answer.operation_id or "")
    if fabric_client.OPERATION_PATH.fullmatch(f"/v1/operations/{header}"):
        found.add(header.lower())
    location = fabric_client.OPERATION_PATH.fullmatch(
        urlsplit(answer.location or "").path
    )
    if location is not None:
        found.add(location["id"].lower())
    return found


@dataclass(frozen=True)
class Session:
    """A tenant connection for one write: the client for the send step and
    the GET reader for the plan and the verify, both built from one profile.
    The client carries its bearer token as its `Authorization` header: the
    `tid` claim of that token is the tenant the gate checks.

    `http` sends the Fabric paths, from the Fabric base. `powerbi` sends the
    Power BI paths of a model refresh, from the root of the Power BI host.
    With no `powerbi`, `http` sends both (a fake tenant in a test)."""

    http: httpx.Client
    read: gate.Reader
    powerbi: httpx.Client | None = None
    #: The call budget of the profile (ADR 0004 §6). The reads of `read`
    #: spend it as every read does; `connect` checks its headroom before the
    #: plan, and each send spends one call of it. `None`: a fake tenant.
    budget: fabric_client.RateBudget | None = None
    #: Renews the token of both clients, as the reads renew theirs, and checks
    #: its `tid`. Called before each send. `None`: a fake tenant.
    renew: Callable[[], str] | None = None
    #: Closes the read client. `None`: nothing to close.
    close_reader: Callable[[], None] | None = None
    #: Whether a workspace is the account's "My workspace" (`True`, `False`,
    #: or `None` for not known). `connect` refuses `True` before the plan.
    #: `None`: a fake tenant with no such workspace.
    personal: Callable[[str], bool | None] | None = None

    def close(self) -> None:
        """Close the clients and the reader of this session."""
        for http in {id(c): c for c in (self.http, self.powerbi) if c}.values():
            http.close()
        if self.close_reader is not None:
            self.close_reader()


def _root(base_url: str) -> str:
    """`https://host/v1.0/myorg` → `https://host`: the Power BI paths carry
    their version."""
    url = httpx.URL(base_url)
    return f"{url.scheme}://{url.netloc.decode()}"


def renewer(profile: Profile, clients: tuple[httpx.Client, ...]) -> Callable[[], str]:
    """The token of one write, renewed on each use the way the reads renew
    theirs (`fabric_client.bearer_token`): a `--wait` of an hour outlives one
    token. Each renewed token goes into the `Authorization` header of every
    send client, and its `tid` must be the profile's tenant. The reader gets
    the same function as its token provider."""

    def renew() -> str:
        token = fabric_client.bearer_token(profile)
        for http in clients:
            http.headers["Authorization"] = f"Bearer {token}"
        if not all(
            send_step.tenant_matches(http, profile.tenant_id) for http in clients
        ):
            raise fabric_client.AuthRequiredError(TOKEN_TENANT)
        if not all(
            send_step.account_matches(http, profile.microsoft_account)
            for http in clients
        ):
            raise fabric_client.AuthRequiredError(TOKEN_ACCOUNT)
        return token

    return renew


def _open_session(profile: Profile) -> Session:
    """The session of one write, built the way the reads are built: the
    profile's sign-in, renewed on each use, and the read client of
    `fabric.estate`, fresh. A profile with no usable sign-in is refused with
    the line that names `fs auth login`."""
    timeout = fabric_client.DEFAULT_TIMEOUT_SECONDS
    headers = {"Accept": "application/json"}
    fabric = httpx.Client(
        base_url=fabric_client.FABRIC_BASE_URL, headers=headers, timeout=timeout
    )
    powerbi = httpx.Client(
        base_url=_root(fabric_client.POWERBI_BASE_URL), headers=headers, timeout=timeout
    )
    renew = renewer(profile, (fabric, powerbi))
    try:
        renew()
    except fabric_client.RestError as exc:
        fabric.close()
        powerbi.close()
        raise gate.GateRefused(
            gate.REFUSED_SESSION, NO_SIGN_IN.format(detail=exc)
        ) from None
    reader = estate.open_client(profile, fresh=True, token_provider=renew)
    # Every read of a write leaves the reserve, its first call too: the
    # check and the spend are one step (`RateBudget.take`).
    reader.hold_first = True
    return Session(
        http=fabric,
        read=reader.read_path,
        powerbi=powerbi,
        budget=reader.budget,
        renew=renew,
        close_reader=reader.close,
        personal=reader.personal_workspace,
    )


#: Builds the session from the profile. Tests set a fake tenant here: no test
#: opens a real session.
open_session: Callable[[Profile], Session] = _open_session


def _block(value: Any) -> list[str]:
    return str(value).splitlines() or [""]


def plan_lines(plan: gate.Plan) -> list[str]:
    """The plan as a person reads it: a head line, what it does, and one line
    per change. A value of more than one line prints as an indented block."""
    target = plan.target
    lines = [
        PLAN_HEAD.format(
            operation=plan.operation,
            profile=target.profile.name,
            workspace=target.workspace,
            stage=target.stage,
        ),
        PLAN_DOES.format(does=plan.draft.does),
        *(
            [PLAN_REACHES.format(reaches=plan.draft.reaches)]
            if plan.draft.reaches
            else []
        ),
        *(PLAN_WARNING.format(warning=line) for line in plan.draft.warnings),
    ]
    for change in plan.changes:
        if "\n" not in f"{change.before}{change.after}":
            lines.append(
                PLAN_ROW.format(
                    what=change.what, before=change.before, after=change.after
                )
            )
            continue
        lines.append(PLAN_BLOCK_HEAD.format(what=change.what))
        for side, value in (("before", change.before), ("after", change.after)):
            lines.append(PLAN_BLOCK_SIDE.format(side=side))
            lines += [PLAN_BLOCK_LINE.format(line=line) for line in _block(value)]
    return [safe_text(line) for line in lines]


def plan_payload(plan: gate.Plan, status: str) -> dict[str, Any]:
    """The `--json` object of a write. `reaches` is there only for a write
    whose plan names who it reaches (the v0.7 writes)."""
    target = plan.target
    reaches = {"reaches": plan.draft.reaches} if plan.draft.reaches else {}
    return {
        "operation": plan.operation,
        "does": plan.draft.does,
        **reaches,
        "warnings": list(plan.draft.warnings),
        "profile": target.profile.name,
        "workspace": target.workspace,
        "workspace_id": target.workspace_id,
        "stage": target.stage,
        "changes": [
            {"what": change.what, "before": change.before, "after": change.after}
            for change in plan.changes
        ],
        "status": status,
    }


#: Where a screen takes the lines a write would print (#146). With one, the
#: gate prints nothing: a screen draws the plan itself.
Say = Callable[[str], None]

#: More a write command shows of its own plan (#78, the slot strip of
#: `fs schedule set`): lines after the plan print, keys in each `--json`
#: object. Neither is part of the digest: both are drawn from the plan.
MoreLines = Callable[[gate.Plan], list[str]]
MoreJson = Callable[[gate.Plan], dict[str, Any]]

#: Why a screen's confirm ended with no answer.
LEFT = "left the confirm — nothing was sent."

#: Why a screen confirm of any other type is refused.
NOT_A_PANE = "a screen confirm is the Radar pane's only — nothing was sent."


def refuse(exc: gate.GateRefused, say: Say | None = None) -> int:
    """Exit 2 for a refusal: the reason for `unanswered`, one `✗` line."""
    unanswered(exc.reason, exc.message)
    line = f"{GLYPH_FAIL} {safe_text(exc.message)}"
    if say is not None:
        say(line)
    else:
        console(stderr=True).print(line)
    return EXIT_ERROR


def _typed_confirm(
    plan: gate.Plan, screen: PaneConfirm | None = None
) -> gate.Confirmation:
    """The workspace name first. The second word, when there is one, is
    `prod` (`gate.confirm_words`). The Radar pane asks in its own fields; the
    match is the gate's either way (`gate.confirm_typed`)."""
    if screen is not None:
        answers = screen(plan)
        if answers is None:
            raise gate.GateRefused(gate.REFUSED_CONFIRM, LEFT)
        return gate.confirm_typed(plan, answers)
    words = gate.confirm_words(plan)
    answers = [ask(ASK_PROD if index else ASK_WORKSPACE) for index in range(len(words))]
    return gate.confirm_typed(plan, answers)


def connect(
    target: gate.Target,
    opened: list[Session] | None = None,
    *,
    also_read: Sequence[str] = (),
    pipeline: gate.PipelineBinding | None = None,
    access: gate.AccessBinding | None = None,
    need: int = 0,
) -> gate.Connection:
    """Steps 1 to 3 first, then a session built from the profile. The `tid`
    claim of the token its client sends must be the profile's tenant, before
    any read. `gate.execute` calls this again on the profile it read again,
    and the send step checks the token once more before each request.
    `opened` collects the session, so `run_write` closes it at the end.

    `also_read` names other linked workspaces of the same profile the reader
    may GET in (a write type's `reads_in`). They are resolved in this very
    profile, so a relink between the plan and the send is seen; they need no
    write switch, and the send step stays bound to the target alone.

    `pipeline` is the binding of a stage deploy (#153, `gate.pipeline_of`):
    the reader may GET that pipeline's own paths, and the send step takes
    its one deploy POST. The gate checks at each plan that the bound target
    stage sits on the target workspace (`gate.bind_pipeline`).

    `access` is the binding of an access change (#156, `gate.access_of`):
    the send step takes its one role assignment request, and no other.

    `need` is the most calls the write spends (`gate.calls_of`, #78): the
    budget must have them above its reserve before the first read."""
    gate.check(target)
    also = gate.linked_ids(target, also_read)
    session = open_session(target.profile)
    if opened is not None:
        opened.append(session)
    fabric, powerbi = session.http, session.powerbi or session.http
    if not all(
        send_step.tenant_matches(http, target.profile.tenant_id)
        for http in (fabric, powerbi)
    ):
        raise gate.GateRefused(gate.REFUSED_SESSION, WRONG_TENANT)
    if not all(
        send_step.account_matches(http, target.profile.microsoft_account)
        for http in (fabric, powerbi)
    ):
        raise gate.GateRefused(REFUSED_ACCOUNT, WRONG_ACCOUNT)

    budget = session.budget
    keep = budget_ledger.RESERVE
    if budget is not None and budget.remaining() <= keep:
        raise gate.GateRefused(
            REFUSED_BUDGET, NO_BUDGET.format(profile=target.profile.name, keep=keep)
        )
    def check_need(more: int) -> None:
        """The rest of the run, and `more` calls before it, fit above the
        reserve: or nothing more is read."""
        if budget is not None and budget.remaining() - keep < need + more:
            raise gate.GateRefused(
                REFUSED_BUDGET,
                NO_BUDGET_FOR.format(
                    profile=target.profile.name,
                    need=need + more,
                    left=budget.remaining() - keep,
                    keep=keep,
                ),
            )

    # The "My workspace" check below reads the workspace list: one call at
    # least, checked here with the rest, and the rest again after it (a list
    # of more pages spends more).
    check_need(1 if session.personal is not None else 0)
    # A narrowing: "My workspace" is refused here, before the plan, in plain
    # words. No path is opened for it; the send step refuses `/myorg/` too.
    # It fails closed: only a trusted list that names the target as shared
    # (`False`) lets the write go on.
    if session.personal is not None:
        personal = session.personal(target.workspace_id)
        if personal is True:
            raise gate.GateRefused(REFUSED_PERSONAL, PERSONAL_WORKSPACE)
        if personal is not False:
            raise gate.GateRefused(REFUSED_PERSONAL, PERSONAL_UNKNOWN)
        check_need(0)
    #: The operation ids the send step got back in this run.
    operations: set[str] = set()
    #: The answers of this run's sends that reached the tenant (2xx).
    landed: list[gate.Sent] = []

    def spent() -> gate.GateRefused:
        """The refusal of a read that would go below the budget's reserve."""
        return gate.GateRefused(
            REFUSED_BUDGET, NO_BUDGET.format(profile=target.profile.name, keep=keep)
        )

    def read_definition(path: str) -> gate.Sent:
        """The one read that is a POST (#80): the definition of one item in
        the target workspace, and only after a send of this run landed (a
        verify, never a plan). One call of the budget above its reserve, as
        every read of a write (#228): a spent budget is `budget`, nothing is
        sent. A renewed token, whose `tid` must be the profile's tenant and
        whose user must be the profile's account (#155), and the checks of
        the send step. Returns the `Sent`: a `202` names an operation the
        verify waits on."""
        if not landed or not send_step.definition_read_is_bound(
            path, target.workspace_id
        ):
            raise gate.GateRefused(REFUSED_READ, READ_OUTSIDE)
        if budget is not None:
            if budget.remaining() <= keep:
                raise spent()
            try:
                budget.take(keep=keep)
            except fabric_client.RateBudgetExceededError:
                raise spent() from None
        if session.renew is not None:
            session.renew()
        if not send_step.tenant_matches(fabric, target.profile.tenant_id):
            raise gate.GateRefused(gate.REFUSED_SESSION, WRONG_TENANT)
        if not send_step.account_matches(fabric, target.profile.microsoft_account):
            raise gate.GateRefused(REFUSED_ACCOUNT, WRONG_ACCOUNT)
        # The profile from disk once more, after the budget call, the renewal
        # and the build of the request, right before the POST: a switch
        # turned off since the send stops this POST too (the v0.7 audit, F2).
        answer = send_step.read_definition(
            fabric,
            path,
            workspace_id=target.workspace_id,
            tenant_id=target.profile.tenant_id,
            last_check=lambda: gate.recheck_profile(target),
        )
        operations.update(_operation_ids(answer))
        return answer

    def read(path: str) -> Any:
        """A read that failed stops the write: exit 2, nothing sent. A read
        outside the target is refused before any call. Every read keeps the
        budget's reserve, not only the first check: a plan read, the second
        plan, each verify poll and the definition read stop at it (`budget`).
        The real reader spends with the reserve held too (`_open_session`,
        `hold_first`). A path whose last segment is `getDefinition` is the
        one read by POST (`read_definition`)."""
        if names_definition(path):
            return read_definition(path)
        if not read_is_bound(path, target.workspace_id, operations, also, pipeline):
            raise gate.GateRefused(REFUSED_READ, READ_OUTSIDE)
        if budget is not None and budget.remaining() <= keep:
            raise spent()
        try:
            return session.read(path)
        except fabric_client.RateBudgetExceededError:
            raise spent() from None
        except fabric_client.RestError as exc:
            call = fabric_client.call_of(str(exc)) or type(exc).__name__
            # A throttle keeps the wait the tenant named: a verify that polls
            # waits for it and reads again (`core.writes.patient`).
            wait = (
                exc.retry_after
                if isinstance(exc, fabric_client.ThrottledError)
                else None
            )
            raise gate.GateRefused(
                REFUSED_READ,
                READ_FAILED.format(call=call),
                retry_after=wait,
                status=exc.status_code,
            ) from None

    def send(request: gate.WriteRequest, ready: Callable[[], None]) -> gate.Sent:
        """One call of the budget first, above the reserve: a budget that
        has no room is a failed step, and nothing is sent. The token is
        renewed, and its tenant checked, before each request. Then the send
        step builds and checks the request, and runs `ready`, the gate's last
        checks (`gate.execute`: the profile from disk, a stage deploy's
        stages), right before `http.send`: nothing runs between them."""
        if budget is not None:
            budget.take(keep=keep)
        if session.renew is not None:
            session.renew()
        answer = send_step.send_write(
            powerbi if request.path.startswith(POWERBI_PATH) else fabric,
            request,
            workspace_id=target.workspace_id,
            tenant_id=target.profile.tenant_id,
            pipeline=pipeline,
            access=access,
            last_check=ready,
        )
        operations.update(_operation_ids(answer))
        if 200 <= answer.status < 300:
            landed.append(answer)
        return answer

    return gate.Connection(read=read, transmit=send)


def run_write(
    write: gate.WriteType,
    target: gate.Target,
    *,
    json_mode: bool,
    plan_hash: str | None = None,
    interactive: bool | None = None,
    screen: PaneConfirm | None = None,
    say: Say | None = None,
    more_lines: MoreLines | None = None,
    more_json: MoreJson | None = None,
    plan_only: bool = False,
    journal: list[int] | None = None,
) -> int:
    """One write through the whole gate. Returns the exit code.

    `more_lines` and `more_json` add what one write command shows of its
    own plan (#78): lines after the printed plan, keys in each `--json`
    object.

    With no `--plan-hash`, a terminal gets the typed confirm. With no terminal
    (or under `--json`) the plan and a new hash are printed, and the exit is
    2: nothing waits for an answer. `plan_only` (`--plan`, #87) prints the
    plan and a new hash on a terminal too, and exits 0: the same steps run
    up to the plan, and nothing is sent. Every session the write opened is
    closed at the end, whatever the end.

    Radar (#146) passes `screen`, its typed confirm in the pane, and `say`,
    which takes each line this run would print: the gate prints nothing on a
    screen, and the screen draws the plan `screen` gets. `screen` is a
    `PaneConfirm` and nothing else, never with a plan hash or `--json`: any
    other value is refused before the tenant is read.
    """
    if plan_only and screen is not None:
        return refuse(gate.GateRefused(REFUSED_USAGE, PLAN_ON_SCREEN), say)
    if plan_only and plan_hash is not None:
        return refuse(gate.GateRefused(REFUSED_USAGE, PLAN_WITH_HASH), say)
    if screen is not None and (
        type(screen) is not PaneConfirm or plan_hash is not None or json_mode
    ):
        return refuse(gate.GateRefused(gate.REFUSED_CONFIRM, NOT_A_PANE), say)
    # A write that a stop cut at its send may have reached the tenant: it is
    # named before the next write to the same workspace is planned.
    for started in gate.interrupted_steps(target.profile.name, target.workspace_id):
        line = INTERRUPTED_BEFORE.format(glyph=GLYPH_WARN, started=started)
        if say is not None:
            say(line)
        else:
            console(stderr=True).print(line)
    opened: list[Session] = []
    try:
        return _run_write(
            write,
            target,
            json_mode=json_mode,
            plan_hash=plan_hash,
            interactive=interactive,
            connect=lambda checked: connect(
                checked,
                opened,
                also_read=gate.reads_in(write),
                pipeline=gate.pipeline_of(write),
                access=gate.access_of(write),
                # Each stage is checked before it starts: before the first
                # plan, the most a plan reads; before the second plan, what
                # the first one read, the send and the verify.
                need=gate.calls_of(write),
            ),
            screen=screen,
            say=say,
            more_lines=more_lines,
            more_json=more_json,
            plan_only=plan_only,
            journal=journal,
        )
    finally:
        for session in opened:
            session.close()


def _run_write(
    write: gate.WriteType,
    target: gate.Target,
    *,
    json_mode: bool,
    plan_hash: str | None,
    interactive: bool | None,
    connect: Callable[[gate.Target], gate.Connection],
    screen: PaneConfirm | None = None,
    say: Say | None = None,
    more_lines: MoreLines | None = None,
    more_json: MoreJson | None = None,
    plan_only: bool = False,
    journal: list[int] | None = None,
) -> int:
    if screen is not None:
        interactive = True
    if interactive is None:
        interactive = not json_mode and sys.stdin.isatty() and stdout_is_tty()
    out = console(json_mode=json_mode)

    def show(line: str, style: str | None = None) -> None:
        if say is not None:
            say(safe_text(line))
        else:
            out.print(line, style=style)

    try:
        connection = connect(target)
        plan = gate.make_plan(write, target, connection.read)
    except gate.GateRefused as exc:
        return refuse(exc, say)

    def payload(status: str) -> dict[str, Any]:
        """The gate's keys win: `more_json` adds keys and changes none."""
        extra = more_json(plan) if more_json is not None else {}
        return {**extra, **plan_payload(plan, status)}

    if plan.noop:
        if json_mode:
            emit_json(payload("noop"))
        else:
            show(NOOP.format(glyph=GLYPH_PASS), style=OK_GREEN)
        return EXIT_CLEAN

    if not json_mode and say is None:
        for line in plan_lines(plan):
            out.print(line)
        for line in more_lines(plan) if more_lines is not None else []:
            out.print(safe_text(line))

    try:
        if plan_only:
            # `--plan` (#87): the plan and a hash, and the run ends here. No
            # confirm is asked, and `gate.execute` never runs.
            issued = gate.issue_hash(plan)
            if json_mode:
                emit_json({**payload("planned"), "plan_hash": issued})
            else:
                out.print(HASH_LINE.format(plan_hash=issued))
                out.print(PLAN_DONE)
            return EXIT_CLEAN
        if plan_hash is not None:
            # An empty hash was given too: it is redeemed, and refused.
            confirmation = gate.redeem_hash(plan, plan_hash)
        elif interactive:
            confirmation = _typed_confirm(plan, screen)
        else:
            issued = gate.issue_hash(plan)
            message = NO_TERMINAL.format(plan_hash=issued)
            if json_mode:
                emit_json({**payload("planned"), "plan_hash": issued})
            else:
                out.print(HASH_LINE.format(plan_hash=issued))
            unanswered(gate.REFUSED_CONFIRM, message)
            console(stderr=True).print(f"{GLYPH_FAIL} {message}")
            return EXIT_ERROR
        outcome = gate.execute(
            plan, confirmation, write=write, connect=connect, journal=journal
        )
        if journal is not None:
            journal.extend(outcome.journal_ids)
    except gate.GateRefused as exc:
        return refuse(exc, say)

    rows = ", ".join(str(row) for row in outcome.journal_ids)
    next_step = plan.draft.next_step if outcome.status == gate.DONE else ""
    if json_mode:
        done = payload(outcome.status)
        if next_step:
            done["next_command"] = next_step
        if outcome.tenant_error:
            # The tenant's own error code and message, redacted and cut.
            done["tenant_error"] = outcome.tenant_error
        emit_json({**done, "journal_ids": list(outcome.journal_ids)})
    if outcome.status == gate.DONE:
        if not json_mode:
            line = DONE_LINE.format(glyph=GLYPH_PASS, journal_ids=rows)
            if next_step:
                line += DONE_NEXT.format(next_step=next_step)
            # `show` escapes for the pane itself; the shell line is escaped here.
            show(line if say is not None else safe_text(line), style=OK_GREEN)
            if outcome.detail:
                # The note of a verify that passed (`gate.note_of`).
                note = f"  {outcome.detail}"
                show(note if say is not None else safe_text(note))
        return EXIT_CLEAN
    message = FAILED_LINE.format(
        glyph=GLYPH_FAIL, detail=outcome.detail, journal_ids=rows
    )
    unanswered("write", message.removeprefix(GLYPH_FAIL).strip())
    if say is not None:
        say(safe_text(message))
    else:
        console(stderr=True).print(safe_text(message))
    return EXIT_ERROR
