"""Finding the item a scope names: shared by the reads and the writes.

`client/name` is matched in every linked workspace of the client, without
case. A name in two places exits 2 and names them: `--workspace` or `--type`
picks one. A read (`fs why`, `fs show`) and a write (`fs run`, `fs rebind`,
`fs git`) use the same lines.

**No write lives here.** This module imports neither `cli/gate`, `core/gate`
nor any `core/writes` module, so a read that uses it reaches no write path
(#103, held by `test_run_items.py`).
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Annotated, Any

import typer

from fabricsensei.cli.context import EXIT_ERROR, AppContext
from fabricsensei.cli.render import console, safe_text, unanswered
from fabricsensei.cli.tokens import GLYPH_FAIL
from fabricsensei.core import activity, runs
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core.profiles import Profile, ProfileError
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, call_of

#: The type the Fabric item list names a model by.
MODEL_TYPE = "SemanticModel"

#: What `unanswered` names when the target could not be found.
UNANSWERED_SCOPE = "scope"
UNANSWERED_PROFILE = "profile"
UNANSWERED_WORKSPACE = "workspace"
UNANSWERED_READ = "read"
UNANSWERED_ITEM = "item"
UNANSWERED_AMBIGUOUS = "ambiguous"
UNANSWERED_REFRESH = "refresh"
#: The same word as the gate's budget refusal (`cli/gate.REFUSED_BUDGET`).
UNANSWERED_BUDGET = "budget"

#: Every line a person sees from a lookup.
NO_NAME = "name one {noun}: `{command} <client>/<name>`."
NO_WORKSPACE = "{client} links no workspace named {workspace!r}."
NO_LINK = "{client} links no workspace — `fs clients link` links one."
NOT_READ = "{client}/{workspace}: the item list could not be read ({call})."
NOT_FOUND = "{client} has no {noun} named {name!r} in a linked workspace."
AMBIGUOUS = "{name!r} is in more than one place: {places} — pass {choices}."
CHOICE_WORKSPACE = "--workspace <linked name>"
CHOICE_TYPE = "--type <word>"
BAD_TYPE = "--type takes one of: {words}."
EMPTY_PART = "invalid scope part {name!r}: expected <workspace>/<name>."
NO_ROOM = (
    "{client}: the call budget has {left} calls left, and this write needs "
    "{need} above the reserve of {keep} — nothing was read or sent. Wait, "
    "then plan again."
)

#: The type words of the lock of #140, for `--type`.
TYPE_CHOICES = (runs.MODEL_WORD, *runs.TYPE_WORDS.values())

ScopeArgument = Annotated[
    str,
    typer.Argument(help="client/name — e.g. acme/Sales. The name is matched in "
                   "every linked workspace."),
]
WorkspaceOption = Annotated[
    str | None,
    typer.Option(
        "--workspace",
        help="The linked workspace the name is in, when it is in more than one.",
    ),
]
TypeOption = Annotated[
    str | None,
    typer.Option(
        "--type",
        help="The type of the item, when two items share the name: model, "
        "notebook, pipeline, dataflow, spark job, copy job.",
    ),
]


@dataclass(frozen=True)
class Found:
    """The one item a scope names."""

    profile: Profile
    workspace: str
    workspace_id: str
    item_id: str
    name: str
    item_type: str


class NotFound(Exception):
    """The scope names no one item. Exit 2, with what `unanswered` names."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def is_model(item_type: Any) -> bool:
    return str(item_type or "").casefold() == MODEL_TYPE.casefold()


def _stop(exc: NotFound) -> typer.Exit:
    unanswered(exc.reason, exc.message)
    console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(exc.message)}")
    return typer.Exit(EXIT_ERROR)


def parse(context: AppContext, scope: str, *, noun: str, command: str) -> tuple[
    Profile, str
]:
    """The client and the name of `client/name`."""
    try:
        client, name = activity.parse_scope(scope)
    except activity.ActivityError as exc:
        raise NotFound(UNANSWERED_SCOPE, str(exc)) from None
    if not client or not name:
        raise NotFound(UNANSWERED_SCOPE, NO_NAME.format(noun=noun, command=command))
    try:
        return context.store.get(client), name
    except ProfileError as exc:
        raise NotFound(UNANSWERED_PROFILE, str(exc)) from None


def split_workspace(
    profile: Profile, name: str, workspace: str | None
) -> tuple[str, str | None]:
    """The 3-part scope `client/workspace/item` of `fs show` and `fs radar`
    (#87): the name part `workspace/item` → (`item`, the linked name). The
    workspace part matches a linked name or id without case. With
    `--workspace` the name is taken whole, as before; a name with no `/` is
    the 2-part scope."""
    if workspace is not None:
        return name, workspace
    head, slash, tail = name.partition("/")
    if not slash:
        return name, None
    if not head.strip() or not tail.strip():
        raise NotFound(UNANSWERED_SCOPE, EMPTY_PART.format(name=name))
    for linked, workspace_id in profile.workspace_map.items():
        if head.casefold() in (linked.casefold(), workspace_id.casefold()):
            return tail, linked
    raise NotFound(
        UNANSWERED_WORKSPACE, NO_WORKSPACE.format(client=profile.name, workspace=head)
    )


def _workspaces(profile: Profile, workspace: str | None) -> dict[str, str]:
    """The linked workspaces to look in: all, or the one `--workspace` names
    (by its linked name or its id)."""
    linked = dict(profile.workspace_map)
    if not linked:
        raise NotFound(UNANSWERED_WORKSPACE, NO_LINK.format(client=profile.name))
    if workspace is None:
        return linked
    for name, workspace_id in linked.items():
        if workspace in (name, workspace_id):
            return {name: workspace_id}
    raise NotFound(
        UNANSWERED_WORKSPACE,
        NO_WORKSPACE.format(client=profile.name, workspace=workspace),
    )


def find(
    profile: Profile,
    name: str,
    *,
    workspace: str | None,
    wanted: Any,
    noun: str,
    kind: str | None = None,
    plan_reads: int | None = None,
) -> Found:
    """The one item named `name` whose type `wanted` takes, in the linked
    workspaces, of the type word `kind` when one is given. One fresh item
    list read for each workspace. A list that could not be read stops the
    search: the name could be in it.

    A write passes `plan_reads`, the reads its plan spends (#155): the item
    lists, those reads and one send must all fit above the budget's
    reserve, or nothing is read (`budget`). A read passes none: no check."""
    if kind is not None and kind not in TYPE_CHOICES:
        raise NotFound(
            UNANSWERED_SCOPE, BAD_TYPE.format(words=", ".join(TYPE_CHOICES))
        )
    places = _workspaces(profile, workspace)
    found: list[Found] = []
    with estate.open_client(profile, fresh=True) as client:
        if plan_reads is not None:
            need = len(places) + plan_reads + 1
            left = client.budget.remaining(now=client.now())
            if left - need < budget_ledger.RESERVE:
                raise NotFound(
                    UNANSWERED_BUDGET,
                    NO_ROOM.format(
                        client=profile.name,
                        left=left,
                        need=need,
                        keep=budget_ledger.RESERVE,
                    ),
                )
        for linked, workspace_id in sorted(places.items()):
            try:
                rows = client.items(workspace_id).rows
            except RestError as exc:
                raise NotFound(
                    UNANSWERED_READ,
                    NOT_READ.format(
                        client=profile.name,
                        workspace=linked,
                        call=call_of(str(exc)) or type(exc).__name__,
                    ),
                ) from None
            for row in rows:
                if str(row.get("displayName") or "").casefold() != name.casefold():
                    continue
                if not wanted(row.get("type")):
                    continue
                if kind is not None and runs.type_word(row.get("type")) != kind:
                    continue
                found.append(
                    Found(
                        profile=profile,
                        workspace=linked,
                        workspace_id=workspace_id,
                        item_id=str(row.get("id") or ""),
                        name=str(row.get("displayName") or name),
                        item_type=str(row.get("type") or ""),
                    )
                )
    if not found:
        raise NotFound(
            UNANSWERED_ITEM, NOT_FOUND.format(client=profile.name, noun=noun, name=name)
        )
    if len(found) > 1:
        words = [runs.type_word(one.item_type) for one in found]
        places_text = ", ".join(
            f"{one.workspace} ({word})" for one, word in zip(found, words, strict=True)
        )
        choices = []
        if len({one.workspace for one in found}) > 1:
            choices.append(CHOICE_WORKSPACE)
        if len(set(words)) > 1:
            choices.append(CHOICE_TYPE)
        raise NotFound(
            UNANSWERED_AMBIGUOUS,
            AMBIGUOUS.format(
                name=name, places=places_text, choices=" or ".join(choices)
            ),
        )
    return found[0]


def hint_scope(scope: str, workspace: str | None, kind: str | None) -> str:
    """The scope and the narrowing flags as typed, quoted for a shell: the
    command a hint suggests finds the same item."""
    words = [scope]
    if workspace is not None:
        words += ["--workspace", workspace]
    if kind is not None:
        words += ["--type", kind]
    return shlex.join(words)
