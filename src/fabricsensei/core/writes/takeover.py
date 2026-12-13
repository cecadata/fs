"""Take over a model (#155): `fs takeover <client>/<model>`.

The Power BI API "Datasets - Take Over In Group": a POST of
`/v1.0/myorg/groups/{workspace}/datasets/{model}/Default.TakeOver`, with no
body. It makes the signed-in account the owner of the model. The send step
takes it as it is: a POST under the Power BI prefix of the target workspace.

- **The new owner** is the client account: the profile's `microsoft_account`,
  the account the write signs in with. Never a token: no claim is read here.
- **Plan.** It reads the model ("Datasets - Get Dataset In Group": its owner,
  `configuredBy`), its data sources ("Datasets - Get Datasources In Group":
  each one's `gatewayId`) and, for a model that refreshes, its schedule
  ("Datasets - Get Refresh Schedule In Group": `enabled`). Three reads, or
  two for a model that does not refresh.
- **Rows.** `owner`: the old owner → the client account. An owner is shown
  by its handle, the part before `@` (the lock of #140, `⚠ owner drift ·
  <handle>`), cut by `core.redact`. The local journal also keeps the old
  owner (`JOURNAL_OWNER`), redacted as other tenant text is: no email. A
  model the client account owns already is "already in the planned state".
- **Reaches.** The old owner: no longer the owner, and the credentials they
  stored for the data sources stop being used (the lock of #154).
- **Warnings.** The credentials of each data source with no gateway do not
  move to the new owner: they enter them again. A data source on a gateway
  needs the new owner to be a user of it, or the model bound again. A
  scheduled refresh that is on can fail until then. A data source answer in
  an unknown shape refuses the plan (`read`): it is never zero sources. A
  `gatewayId` that is no id refuses it too: it is never "no gateway".
- **Verify.** It reads the model back: its `configuredBy` is the client
  account.

Re-entering the credentials is a later issue: the command prints where a
person does it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from fabricsensei.core import writes
from fabricsensei.core.gate import (
    Change,
    Draft,
    GateRefused,
    Plan,
    Reader,
    Sent,
    Target,
    WriteRequest,
)
from fabricsensei.core.redact import ID_RE, redact_text

OPERATION = "model.takeover"

#: The statuses of a schedule read that mean "this model has no schedule to
#: read" (a model that does not refresh by schedule). Any other failure stops
#: the plan.
NO_SCHEDULE_STATUSES = frozenset({400, 404})

#: The reads a plan spends at most: the model, its data sources, its
#: schedule. `fs takeover` checks the budget for them before it looks for the
#: model (`cli/writes.find`).
PLAN_READS = 3

#: Why a plan stopped: a read the tenant answered in a shape fs does not
#: know. The same word as a failed read (`cli/gate.REFUSED_READ`).
REFUSED_READ = "read"

#: The key of the journal's old value that keeps the old owner, redacted
#: (`core.redact`). The plan and `--json` show the handle.
JOURNAL_OWNER = "owner account"

#: Every line a person sees from this write, besides the gate's.
WHAT_OWNER = "owner"
BAD_SOURCES = (
    "the data sources of {model} came back in a shape fs does not know — "
    "nothing was sent."
)
BAD_GATEWAY = (
    "a data source of {model} names a gateway in a shape fs does not know — "
    "nothing was sent."
)
DOES = "take over model {model}: the client account {account} becomes its owner"
REACHES = (
    "{owner}: no longer the owner — the credentials they stored for the data "
    "sources stop being used"
)
NO_OWNER = "no owner"
OTHER_ACCOUNT = "{handle} (another account)"
CREDENTIALS = (
    "the data source credentials do not move to the new owner: enter them "
    "again for {count} data source(s)"
)
GATEWAY = (
    "check the gateway binding: the new owner must be a user of each gateway "
    "data source, or the model must be bound again"
)
SCHEDULE_ON = (
    "the scheduled refresh is on: it can fail until the new owner enters the "
    "credentials"
)
SCHEDULE_UNKNOWN = (
    "a scheduled refresh can fail until the new owner enters the credentials"
)
UNMET = "the owner of model {model} is {account} (it is {got})"


def handle(upn: Any) -> str:
    """An owner as a person reads it: the part before `@`, on one line, with
    every secret, URL, email and host cut (`core.redact`). An owner with no
    `@` (a service principal names an id) stays whole."""
    text = " ".join(str(upn or "").split())
    if not text:
        return NO_OWNER
    local, at, _domain = text.partition("@")
    return redact_text(local if at else text) or NO_OWNER


def same_account(left: Any, right: Any) -> bool:
    """Two accounts are one when they match without case, whole."""
    a = str(left or "").strip().casefold()
    return bool(a) and a == str(right or "").strip().casefold()


def model_path(workspace_id: str, dataset_id: str) -> str:
    return writes.powerbi_model(workspace_id, dataset_id)


def _text(payload: Any, key: str) -> str:
    value = payload.get(key) if isinstance(payload, Mapping) else None
    return str(value or "").strip()


def data_sources(payload: Any, model: str) -> list[Mapping[str, Any]]:
    """The rows of "Get Datasources In Group": a mapping whose `value` is a
    list of mappings. Any other answer (`{}`, `null`, a changed shape) is
    not zero data sources: it refuses the plan."""
    rows = payload.get("value") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
        raise GateRefused(REFUSED_READ, BAD_SOURCES.format(model=model))
    return rows


def gateway_of(row: Mapping[str, Any], model: str) -> str:
    """The gateway id of one data source, or `""` for a source with none
    (no `gatewayId` key, or `null`). Any other value — an empty string, a
    list, a number, a text that is not an id — refuses the plan (`read`): it
    is never taken as "no gateway", which would drop the gateway warning."""
    if row.get("gatewayId") is None:
        return ""
    value = row["gatewayId"]
    if isinstance(value, str) and ID_RE.fullmatch(value.strip()):
        return value.strip().lower()
    raise GateRefused(REFUSED_READ, BAD_GATEWAY.format(model=model))


@dataclass
class TakeOver:
    """Make the client account the owner of one model in the target
    workspace."""

    dataset_id: str
    model: str

    operation: ClassVar[str] = OPERATION

    @property
    def params(self) -> dict[str, Any]:
        return {"dataset_id": self.dataset_id, "model": self.model}

    def _schedule_on(self, read: Reader, path: str) -> bool | None:
        """`True` or `False` when the schedule was read, `None` when the
        tenant has no schedule to give (`NO_SCHEDULE_STATUSES`)."""
        try:
            schedule = read(f"{path}/refreshSchedule")
        except GateRefused as exc:
            if exc.status in NO_SCHEDULE_STATUSES:
                return None
            raise
        return bool(schedule.get("enabled")) if isinstance(schedule, Mapping) else None

    def plan(self, target: Target, read: Reader) -> Draft:
        # A profile always names its account (`profiles.derive_token_cache_name`).
        account = target.profile.microsoft_account
        path = model_path(target.workspace_id, self.dataset_id)
        model = read(path)
        owner = _text(model, "configuredBy")
        name = redact_text(" ".join((_text(model, "name") or self.model).split()))
        new = handle(account)
        request = WriteRequest("POST", f"{path}/Default.TakeOver")
        if same_account(owner, account):
            # Already the owner: no other read is spent.
            return Draft(
                does=DOES.format(model=name, account=new),
                changes=(Change(WHAT_OWNER, new, new),),
                requests=(request,),
                postconditions={"configuredBy": new},
                revision=owner.casefold(),
            )
        old = handle(owner)
        if old == new:
            # Two accounts with one handle: the plan must not read as a no-op.
            old = OTHER_ACCOUNT.format(handle=old)
        sources = data_sources(read(f"{path}/datasources"), name)
        on_gateway = sorted(
            {str(gateway_of(row, name)) for row in sources if gateway_of(row, name)}
        )
        # A gateway data source keeps the credentials stored on the gateway:
        # only the others are entered again by the new owner.
        own = [row for row in sources if not gateway_of(row, name)]
        refreshes = not isinstance(model, Mapping) or model.get(
            "isRefreshable", True
        ) is not False
        schedule = self._schedule_on(read, path) if refreshes else False
        warnings: list[str] = []
        if own:
            warnings.append(CREDENTIALS.format(count=len(own)))
        if on_gateway:
            warnings.append(GATEWAY)
        if schedule:
            warnings.append(SCHEDULE_ON)
        elif schedule is None:
            warnings.append(SCHEDULE_UNKNOWN)
        return Draft(
            does=DOES.format(model=name, account=new),
            changes=(Change(WHAT_OWNER, old, new),),
            requests=(request,),
            postconditions={"configuredBy": new},
            revision="|".join([owner.casefold(), *on_gateway, str(schedule)]),
            warnings=tuple(warnings),
            reaches=REACHES.format(owner=old),
            # The local journal keeps the old owner as tenant text is kept:
            # cut by `core.redact`, never a whole email (#154 review).
            journal={JOURNAL_OWNER: redact_text(" ".join(owner.split()))},
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> Sequence[str]:
        account = plan.target.profile.microsoft_account
        model = read(model_path(plan.target.workspace_id, self.dataset_id))
        got = _text(model, "configuredBy")
        if same_account(got, account):
            return []
        return [
            UNMET.format(
                model=redact_text(self.model), account=handle(account), got=handle(got)
            )
        ]
