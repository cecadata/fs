"""Change who can reach a workspace (#156): `fs access <client>/<workspace>`.

The Fabric "Workspaces" API, every path under `/workspaces/<id>/roleAssignments`:

- "List Workspace Role Assignments" (`GET`): each assignment's id, its
  principal (id, display name, type, and the user principal name of a user)
  and its role. Paginated: `fs` reads every page, `MAX_PAGES` at most, and a
  longer list refuses the plan. The caller needs Member or higher.
- "Add Workspace Role Assignment" (`POST .../roleAssignments`): the principal
  by its object id and type, and the role. `201` with the new assignment.
- "Update Workspace Role Assignment" (`PATCH .../roleAssignments/<id>`): the
  role only. The caller needs Admin.
- "Delete Workspace Role Assignment" (`DELETE .../roleAssignments/<id>`). The
  caller needs Admin.

**One change per plan.** An add, a role change or a removal of one principal.
The roles are `Admin`, `Member`, `Contributor` and `Viewer`. The principal
types an add takes are `User`, `Group`, `ServicePrincipal` and
`ServicePrincipalProfile`. An add names the principal by its object id: `fs`
makes no Graph call, so it looks up no name and no email.

**The last admin.** A removal or a lower role of the only `Admin` is refused at
plan time: `refused last admin · add one first`. Fabric refuses it too; `fs`
says so before it sends anything. A removal or a lower role of the signed-in
account's own `Admin` role is a `⚠` row.

**Who it reaches** is the plan's `reaches` line: the principal, and for a group
`every member of <group>`.

**Emails.** A user principal name is shown to a person in `fs access` (the
terminal list), so they see who. It never goes into a plan, `--json`, the
digest, the journal or the activity log: those name a principal by its display
name (cut by `core.redact`) and its object id. A token is never read here.

**The revision** (so the digest) holds every assignment of the workspace: its
id, its principal id, its type and its role. Any access change between the
plan and the send is drift: nothing is sent.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from fabricsensei.core import gate, writes
from fabricsensei.core.redact import ID_RE, redact_text

ACTION_ADD = "add"
ACTION_SET = "set"
ACTION_REMOVE = "remove"

#: The journal name of each change.
OPERATIONS = {
    ACTION_ADD: "workspace.access-add",
    ACTION_SET: "workspace.access-set",
    ACTION_REMOVE: "workspace.access-remove",
}
#: The verb each change sends. The send step takes each on one path shape
#: only (`fabric/send.py`, `_access_is_bound`).
METHODS = {ACTION_ADD: "POST", ACTION_SET: "PATCH", ACTION_REMOVE: "DELETE"}

#: The workspace roles, highest first.
ADMIN = "Admin"
ROLES = (ADMIN, "Member", "Contributor", "Viewer")
#: The principal types an add takes, by the word `--principal-type` takes.
TYPES = {
    "user": "User",
    "group": "Group",
    "service-principal": "ServicePrincipal",
    "service-principal-profile": "ServicePrincipalProfile",
}
GROUP = "Group"
USER = "User"
#: The plain word of each principal type, as a line shows it.
TYPE_WORDS = {
    "User": "user",
    "Group": "group",
    "ServicePrincipal": "service principal",
    "ServicePrincipalProfile": "service principal profile",
    "EntireTenant": "entire tenant",
}
#: The role of a principal with no assignment.
NONE = "none"
#: How many pages of the list `fs` reads at most (AGENTS.md "Lists").
MAX_PAGES = 20

#: Why an access change stopped at plan time, as `unanswered` names it.
REFUSED_LAST_ADMIN = "last-admin"
REFUSED_PRINCIPAL = "principal"
REFUSED_FLAGS = "flags"
REFUSED_READ = "read"

#: Every line a person sees from this write, besides the gate's.
LAST_ADMIN = "refused last admin · add one first"
YOU_LOSE = "you lose admin on this workspace"
MAY_LOSE = "you may lose admin through a group — fs reads no group members"
ADMIN_REACH = "an Admin can change who reaches this workspace"
CUT = (
    "the role assignment list of {where} has more than {pages} pages — "
    "nothing was sent."
)
GONE = (
    "the role assignment of {who} on {where} changed after it was found — "
    "nothing was sent. Plan again."
)
HAS_ROLE = (
    "{who} already has the role {role} on {where} — change it with --set. "
    "Nothing was sent."
)
BAD_CHANGE = "an access change names a principal id, a type and a role it can send."
DOES_ADD = "give {who} the role {role} on {where}"
DOES_SET = "change the role of {who} on {where}"
DOES_REMOVE = "remove {who} from {where}"
WHAT = "role of {label}"
REACHES_GROUP = "every member of {name} (group)"
REACHES_ONE = "{name} ({kind})"
REACHES_UNKNOWN = "{principal_id} ({kind}) — fs reads no name before the add"
REACHES_GROUP_UNKNOWN = (
    "every member of the group {principal_id} — fs reads no name before the add"
)
UNMET_ROLE = "{label} has the role {want} (it has {got})"

#: A user principal name a person may see: `name@domain`, nothing else. A
#: guest's local part holds `#EXT#`.
_UPN = re.compile(r"[\w.+'#-]+@[\w-]+(?:\.[\w-]+)+")


def clean(value: Any) -> str:
    """Tenant text as a line shows it: one line, every secret, URL, email
    and host cut (`core.redact`)."""
    return redact_text(" ".join(str(value or "").split()))


def _id(value: Any) -> str:
    text = str(value or "").strip()
    return text.lower() if ID_RE.fullmatch(text) else ""


def kind_word(kind: str) -> str:
    return TYPE_WORDS.get(kind, clean(kind) or "principal")


def role_of(word: str) -> str:
    """`viewer` → `Viewer`; `""` for a word that is no role."""
    for role in ROLES:
        if role.casefold() == word.strip().casefold():
            return role
    return ""


def label_of(name: str, kind: str, principal_id: str) -> str:
    """`Ana (user aaaa…)`, or `user aaaa…` with no name (an add)."""
    typed = f"{kind_word(kind)} {principal_id}"
    return f"{name} ({typed})" if name else typed


def list_path(workspace_id: str) -> str:
    return f"/workspaces/{writes.seg(workspace_id)}/roleAssignments"


def assignment_path(workspace_id: str, assignment_id: str) -> str:
    return f"{list_path(workspace_id)}/{writes.seg(assignment_id)}"


@dataclass(frozen=True)
class Assignment:
    """One role assignment of a workspace. `upn` is the user principal name
    of a user, for a person's eyes only: it is never planned or stored."""

    id: str
    principal_id: str
    name: str
    kind: str
    role: str
    upn: str = ""

    @property
    def label(self) -> str:
        """How a plan and the journal name the principal: its display name,
        its type and its id, so a removal can be undone by hand."""
        return label_of(self.name, self.kind, self.principal_id)

    @property
    def short(self) -> str:
        """How an ambiguity names it: display name, type, last 4 of the id."""
        name = self.name or self.principal_id
        return f"{name} ({kind_word(self.kind)}, …{self.principal_id[-4:]})"

    @property
    def reaches(self) -> str:
        if self.kind == GROUP:
            return REACHES_GROUP.format(name=self.name or self.principal_id)
        return REACHES_ONE.format(
            name=self.name or self.principal_id, kind=kind_word(self.kind)
        )

    def to_dict(self) -> dict[str, str]:
        """The `--json` row: no email."""
        return {
            "id": self.id,
            "principal_id": self.principal_id,
            "name": self.name,
            "type": self.kind,
            "role": self.role,
        }


def _assignment(row: Mapping[str, Any]) -> Assignment | None:
    principal = row.get("principal")
    principal = principal if isinstance(principal, Mapping) else {}
    assignment_id = _id(row.get("id"))
    principal_id = _id(principal.get("id"))
    if not assignment_id or not principal_id:
        return None
    details = principal.get("userDetails")
    upn = str(details.get("userPrincipalName") or "").strip() if isinstance(
        details, Mapping
    ) else ""
    kind = str(principal.get("type") or "").strip()
    role = role_of(str(row.get("role") or "")) or clean(row.get("role"))
    return Assignment(
        id=assignment_id,
        principal_id=principal_id,
        name=clean(principal.get("displayName")),
        kind=kind if kind in TYPE_WORDS else clean(kind),
        role=role,
        upn=upn if _UPN.fullmatch(upn) else "",
    )


def read_assignments(
    workspace_id: str, read: gate.Reader, where: str
) -> tuple[Assignment, ...]:
    """Every role assignment of one workspace, sorted by role then name:
    every page, `MAX_PAGES` at most. A row with no id is left out."""
    found: list[Assignment] = []
    path = list_path(workspace_id)
    for _ in range(MAX_PAGES):
        payload = read(path)
        for row in writes.rows_of(payload):
            one = _assignment(row)
            if one is not None:
                found.append(one)
        token = payload.get("continuationToken") if isinstance(payload, Mapping) else ""
        if not token:
            return tuple(sorted(found, key=_order))
        token_value = quote(str(token), safe="")
        path = f"{list_path(workspace_id)}?continuationToken={token_value}"
    raise gate.GateRefused(REFUSED_READ, CUT.format(where=where, pages=MAX_PAGES))


def _order(one: Assignment) -> tuple[int, str, str]:
    rank = ROLES.index(one.role) if one.role in ROLES else len(ROLES)
    return (rank, one.name.casefold(), one.principal_id)


def admins(assignments: Sequence[Assignment]) -> list[Assignment]:
    return [one for one in assignments if one.role == ADMIN]


def matches(assignments: Sequence[Assignment], given: str) -> list[Assignment]:
    """Every assignment `given` names, by its principal id or its assignment
    id, its user principal name, or its display name, without case: all
    three at once, so a display name that is another user's principal name
    is two matches, not one."""
    wanted = given.strip().casefold()
    if not wanted:
        return []
    return [
        one
        for one in assignments
        if wanted in (one.principal_id, one.id, one.name.casefold())
        or (one.upn and one.upn.casefold() == wanted)
    ]


def _where(target: gate.Target) -> str:
    return f"{target.profile.name}/{target.workspace}"


def revision(assignments: Sequence[Assignment]) -> str:
    """Every assignment of the workspace: any access change is drift."""
    rows = sorted([one.id, one.principal_id, one.kind, one.role] for one in assignments)
    return json.dumps(rows)


def is_self(one: Assignment | None, account: str) -> bool:
    """The signed-in account of the profile, by its user principal name."""
    return bool(
        one is not None
        and one.kind == USER
        and one.upn
        and one.upn.casefold() == account.strip().casefold()
    )


@dataclass(frozen=True)
class AccessChange:
    """One change of one principal's role on the target workspace: an add,
    a role change or a removal. `assignment_id` is the assignment a role
    change or a removal touches, found before the plan (`fs access`) and
    bound by the digest; the plan finds it again in the list it reads."""

    action: str
    principal_id: str
    principal_type: str = ""
    role: str = ""
    assignment_id: str = ""

    @property
    def operation(self) -> str:
        return OPERATIONS.get(self.action, "workspace.access")

    @property
    def params(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "principal_id": self.principal_id,
            "principal_type": self.principal_type,
            "role": self.role,
            "assignment_id": self.assignment_id,
        }

    def _check(self) -> None:
        """What the send step will take, checked before any read."""
        role_ok = self.role in ROLES if self.action != ACTION_REMOVE else not self.role
        ids_ok = bool(ID_RE.fullmatch(self.principal_id))
        if self.action == ACTION_ADD:
            ok = self.principal_type in TYPES.values() and not self.assignment_id
        else:
            ok = bool(ID_RE.fullmatch(self.assignment_id))
        if self.action not in OPERATIONS or not (role_ok and ids_ok and ok):
            raise gate.GateRefused(REFUSED_FLAGS, BAD_CHANGE)

    def _current(
        self, assignments: Sequence[Assignment], where: str
    ) -> Assignment | None:
        """The principal's assignment now. A role change or a removal must
        find the very assignment `fs access` found."""
        principal = self.principal_id.lower()
        if self.action == ACTION_ADD:
            return next(
                (one for one in assignments if one.principal_id == principal), None
            )
        found = next(
            (one for one in assignments if one.id == self.assignment_id.lower()), None
        )
        if (
            found is None
            or found.principal_id != principal
            or (self.principal_type and found.kind != self.principal_type)
        ):
            raise gate.GateRefused(
                REFUSED_PRINCIPAL, GONE.format(who=principal, where=where)
            )
        return found

    def _reaches(self, current: Assignment | None) -> str:
        if current is not None:
            return current.reaches
        kind = kind_word(self.principal_type)
        if self.principal_type == GROUP:
            return REACHES_GROUP_UNKNOWN.format(principal_id=self.principal_id)
        return REACHES_UNKNOWN.format(principal_id=self.principal_id, kind=kind)

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        self._check()
        where = _where(target)
        assignments = read_assignments(target.workspace_id, read, where)
        current = self._current(assignments, where)
        before = current.role if current is not None else NONE
        after = self.role or NONE
        label = (
            current.label
            if current is not None
            else label_of("", self.principal_type, self.principal_id.lower())
        )
        if self.action == ACTION_ADD and current is not None and before != after:
            raise gate.GateRefused(
                REFUSED_PRINCIPAL,
                HAS_ROLE.format(who=label, role=before, where=where),
            )
        lowers_admin = before == ADMIN and after != ADMIN
        if lowers_admin and len(admins(assignments)) <= 1:
            raise gate.GateRefused(REFUSED_LAST_ADMIN, LAST_ADMIN)
        warnings: list[str] = []
        account = target.profile.microsoft_account
        if lowers_admin and is_self(current, account):
            warnings.append(YOU_LOSE)
        elif lowers_admin and not any(
            is_self(one, account) for one in admins(assignments) if one is not current
        ):
            # The account is no direct Admin that stays: its Admin role may
            # come from the group or the principal that loses it.
            warnings.append(MAY_LOSE)
        if after == ADMIN and before != ADMIN:
            warnings.append(ADMIN_REACH)
        who = current.name if current is not None and current.name else label
        does = {
            ACTION_ADD: DOES_ADD.format(who=who, role=after, where=where),
            ACTION_SET: DOES_SET.format(who=who, where=where),
            ACTION_REMOVE: DOES_REMOVE.format(who=who, where=where),
        }[self.action]
        workspace_id = target.workspace_id
        if self.action == ACTION_ADD:
            request = gate.WriteRequest(
                "POST",
                list_path(workspace_id),
                {
                    "principal": {
                        "id": self.principal_id,
                        "type": self.principal_type,
                    },
                    "role": self.role,
                },
            )
        elif self.action == ACTION_SET:
            request = gate.WriteRequest(
                "PATCH",
                assignment_path(workspace_id, self.assignment_id),
                {"role": self.role},
            )
        else:
            request = gate.WriteRequest(
                "DELETE", assignment_path(workspace_id, self.assignment_id)
            )
        return gate.Draft(
            does=does,
            changes=(gate.Change(WHAT.format(label=label), before, after),),
            requests=(request,),
            postconditions={
                "principal_id": self.principal_id.lower(),
                "role": after,
                "label": label,
            },
            revision=revision(assignments),
            warnings=tuple(warnings),
            reaches=self._reaches(current),
        )

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> Sequence[str]:
        """The list read back: the principal holds the planned role, or no
        role after a removal."""
        want = plan.draft.postconditions
        assignments = read_assignments(
            plan.target.workspace_id, read, _where(plan.target)
        )
        now = next(
            (one for one in assignments if one.principal_id == want["principal_id"]),
            None,
        )
        got = now.role if now is not None else NONE
        if got == want["role"]:
            return []
        return [UNMET_ROLE.format(label=want["label"], want=want["role"], got=got)]
