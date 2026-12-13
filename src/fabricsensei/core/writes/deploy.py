"""Deploy a repo folder into one workspace (#79 the plan; #80 the send).

The write type of `fs deploy`. `plan` reads the workspace item list (GET
only, every page, 20 at most), builds the item plan of `core/deploy/plan.py`
and turns it into the gate's requests, one per item that changes:

- create: `POST /workspaces/<id>/items` with the display name, the type and
  the definition ("Items - Create Item").
- update: `POST /workspaces/<id>/items/<item id>/updateDefinition?updateMetadata=True`
  with the definition ("Items - Update Item Definition"): the id is held.

Both lie under `/workspaces/<the target's id>/`, with the one verb the gate
already sends: no gate change. A skip sends nothing.

A preflight failure is `PreflightFailed`, a refusal of the gate: exit 2, and
no plan hash. A plan where every item is a skip is `NothingToDeploy`. Every
request of a plan can be sent as it is: a report that waits for a model
this deploy creates is not in the plan (a `⚠` row says so).

The digest binds every request body (so every part and every byte), the
`⚠` rows (so a portal change taken over), HEAD, and the cloud item list.

`staged` is the folder the seam of #81 yielded (`core/deploy/stage.py`): the
command enters the seam once per run and passes the folder in, so the local
rules, the plan and the plan again read the same parts.

The send (#80) is `fs deploy --confirm`: the gate confirms, plans again and
sends these requests in order. `verify` (#113 decision 4):

- Each answer: a `200` or `201` landed. A `202` names a long-running
  operation: `gate.poll` waits on it, and a create reads its result (the new
  item, so its id). Any other answer, or an operation that did not succeed,
  is unmet.
- The item list, read back: every held id is still there, every created
  item is there, no folded name is there twice for its type, and each type
  holds the count the plan expects (the items before, plus the creates).
- Every model sent has a static datasource: its definition is read back
  ("Get Item Definition", the one read that is a POST, `fabric/send.py`) and
  checked with `check_datasource_static` (#81).

The change time of an item is not checked: the Fabric item list gives none.

The journal keeps the commit: a `commit` change row, before (the commit of
the last `fs` deploy of this workspace) and after (HEAD).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

from fabricsensei.core import contract, gate, state
from fabricsensei.core.deploy import preflight
from fabricsensei.core.deploy.datasource import (
    check_datasource_static,
    parts_from_definition,
)
from fabricsensei.core.deploy.git import GitState, ignored_paths, read_git_state
from fabricsensei.core.deploy.local import (
    TYPE_MODEL,
    TYPE_WORDS,
    enumerate_items,
    fold,
)
from fabricsensei.core.deploy.plan import (
    ACTION_CREATE,
    ACTION_SKIP,
    DeployPlan,
    ItemPlan,
    build,
    last_deploys,
    parse_cloud,
)
from fabricsensei.core.profiles import ProfileError, ProfileStore
from fabricsensei.core.redact import redact_text
from fabricsensei.core.writes import patient, real_sleep, rows_of, seg
from fabricsensei.core.writes.sql_sync import (
    OPERATION_SUCCEEDED,
    OPERATION_WAITING,
    operation_of,
)

OPERATION = "workspace.deploy"

#: The change row that keeps the commit in the journal (#80).
COMMIT = "commit"
#: The commit before the first `fs` deploy of a workspace, or of a folder
#: that is no git repo.
NO_COMMIT = "none"
#: The `before` of an update whose last `fs` deploy sent these very bytes,
#: when the tenant gives no change time: the plan sends it again.
STATE_UNKNOWN = "portal state unknown"

#: The wait on a long-running operation, 10 minutes at most. The first read
#: waits the `Retry-After` of the `202`. Each wait after it is at least that
#: long, at least `POLL_INTERVAL`, and doubles up to `POLL_MAX_WAIT`
#: (`gate.poll`). A throttled read waits its own `Retry-After`. v1.0 read at
#: once and then every 10 s: two deploys of five items spent much of the
#: hourly budget.
POLL_SECONDS = 600
POLL_INTERVAL = 10.0
POLL_BACKOFF = 2.0
POLL_MAX_WAIT = 60.0

#: The unmet words of the verify that are not one line of a list.
CREATED_ID = (
    "{label} was created with the id the tenant gave ({item_id}): the "
    "workspace lists exactly one item with it, of this type and name"
)
NO_MODEL_PARTS = "its definition held no model parts"
UNREAD_PART = "its definition held a model part that is not base64 UTF-8 text"

#: An item id fs puts into a path or a line: a UUID, nothing else.
_ITEM_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

#: What a line says in place of a tenant id that is not a UUID.
NOT_AN_ID = "not a valid id"
NO_ID = "none"
BAD_LIST_ID = (
    "the item list of {where} holds an id that is not a UUID — nothing was sent."
)


def shown_id(value: str) -> str:
    """A tenant-given id as a line may hold it: a UUID as it is, else a fixed
    word. The value itself is never echoed."""
    if not value:
        return NO_ID
    return value if _ITEM_ID.fullmatch(value) else NOT_AN_ID


#: The version of the `--json` plan of `fs deploy --plan`: the one number of
#: every payload (#104).
SCHEMA_VERSION = contract.SCHEMA_VERSION

#: Why a plan stopped, as `unanswered` names it.
REFUSED_PREFLIGHT = "preflight"
#: The item list could not be read whole (the word of `cli/gate.py`).
REFUSED_READ = "read"

#: The most pages of the item list `fs` reads (AGENTS.md "Lists").
MAX_PAGES = 20
LIST_CUT = (
    "the item list of {where} has more than {pages} pages — fs decides on no "
    "part of a list. Nothing was sent."
)
PREFLIGHT_FAILED = (
    "preflight failed ({rules}) — no plan hash was issued. {item}{message}; "
    "fix: {fix}"
)


class PreflightFailed(gate.GateRefused):
    """A preflight rule refused the plan. Exit 2, no plan hash."""

    def __init__(self, failures: Sequence[preflight.Failure]) -> None:
        first = failures[0]
        rules = ", ".join(dict.fromkeys(failure.rule for failure in failures))
        message = PREFLIGHT_FAILED.format(
            rules=rules,
            item=f"{first.item}: " if first.item else "",
            message=first.message,
            fix=first.fix,
        )
        super().__init__(REFUSED_PREFLIGHT, message)
        self.failures = tuple(failures)


class NothingToDeploy(Exception):
    """Every item is a skip: the workspace holds what the repo holds."""

    def __init__(self, result: DeployPlan) -> None:
        super().__init__("nothing to deploy")
        self.result = result


def items_path(workspace_id: str) -> str:
    return f"/workspaces/{seg(workspace_id)}/items"


def list_items(read: gate.Reader, workspace_id: str, where: str) -> list[Any]:
    """Every row of the item list, page by page. A list longer than
    `MAX_PAGES` decides nothing."""
    path = items_path(workspace_id)
    rows: list[Any] = []
    for _ in range(MAX_PAGES):
        page = read(path)
        rows += rows_of(page)
        token = page.get("continuationToken") if isinstance(page, Mapping) else None
        if not token:
            return rows
        token_text = quote(str(token), safe="")
        path = f"{items_path(workspace_id)}?continuationToken={token_text}"
    raise gate.GateRefused(REFUSED_READ, LIST_CUT.format(where=where, pages=MAX_PAGES))


def journal_rows(profile: str, workspace_id: str) -> list[dict[str, Any]]:
    """The deploy rows of the write journal for one workspace, oldest first."""
    with state.state() as db:
        rows = db.execute(
            "SELECT old_value, new_value, started_utc, finished_utc, status "
            "FROM write_journal WHERE operation = ? AND profile = ? "
            "AND workspace_id = ? ORDER BY id",
            (OPERATION, profile, workspace_id),
        ).fetchall()
    return [dict(row) for row in rows]


def last_commit(rows: Sequence[Mapping[str, Any]]) -> str:
    """The commit of the newest `done` deploy row that kept one, or `""`."""
    for row in reversed(rows):
        if row.get("status") != gate.DONE:
            continue
        try:
            new = json.loads(row.get("new_value") or "{}")
        except ValueError:
            continue
        commit = new.get(COMMIT) if isinstance(new, dict) else None
        if isinstance(commit, str) and commit and commit != NO_COMMIT:
            return commit
    return ""


def definition_path(workspace_id: str, item_id: str) -> str:
    """The path of "Items - Get Item Definition" of one item: a POST, the one
    read that goes through the send step (`fabric/send.py`)."""
    return f"{items_path(workspace_id)}/{seg(item_id)}/getDefinition"


def _at(value: Any, *keys: str) -> Any:
    for key in keys:
        value = value.get(key) if isinstance(value, Mapping) else None
    return value


def request_of(row: ItemPlan, workspace_id: str) -> gate.WriteRequest:
    """The one request of an item that changes."""
    if row.action == ACTION_CREATE:
        body: dict[str, Any] = {
            "displayName": row.item.name,
            "type": row.item.type,
            "definition": row.definition(),
        }
        if row.item.description:
            body["description"] = row.item.description
        return gate.WriteRequest("POST", items_path(workspace_id), body)
    return gate.WriteRequest(
        "POST",
        f"{items_path(workspace_id)}/{seg(row.item_id)}"
        "/updateDefinition?updateMetadata=True",
        {"definition": row.definition()},
    )


@dataclass
class Deploy:
    """The write type of `fs deploy`: the items of `root` into the target
    workspace, with the parts read from `staged` (the folder the seam of
    #81 yielded; `None`: `root`). `git` and `journal` are passed in by
    tests."""

    root: Path
    scope: str
    take_over: bool = False
    staged: Path | None = None
    #: `None`: the module's own `read_git_state` and `journal_rows`, looked
    #: up on each call.
    git: Callable[[Path], GitState] | None = field(default=None, compare=False)
    journal: Callable[[str, str], Sequence[Mapping[str, Any]]] | None = field(
        default=None, compare=False
    )
    #: The item plan of the last `plan` call: the command prints it.
    result: DeployPlan | None = field(default=None, compare=False)
    #: The wait between two reads of an operation. `None`: the real clock.
    sleep: Callable[[float], None] | None = field(default=None, compare=False)
    #: What the last `verify` saw land: item label → item id. The command
    #: journals one `fs` activity row per item from it.
    landed: dict[str, str] = field(default_factory=dict, compare=False)

    operation: ClassVar[str] = OPERATION

    @property
    def params(self) -> dict[str, Any]:
        return {
            "repo": str(self.root.resolve()),
            "take_over_portal_changes": self.take_over,
        }

    def _git(self) -> GitState:
        return (self.git or read_git_state)(self.root)

    def _ignored(self, paths: Sequence[Path]) -> frozenset[Path] | None:
        """Which sent files git ignores, read on the repo and not on the
        staged copy. Tests that pass their own `git` ask no real git."""
        if self.git is not None:
            return frozenset()
        return ignored_paths(self.root, paths)

    def _other_client(self) -> preflight.Failure | None:
        """A folder linked to another client is not this client's repo. An
        unlinked folder passes."""
        client = self.scope.partition("/")[0]
        try:
            owner = ProfileStore.load().profile_for_path(self.root)
        except ProfileError:
            owner = None
        if owner is None or owner.name == client:
            return None
        return preflight.Failure(
            preflight.RULE_CLIENT,
            "",
            preflight.OTHER_CLIENT.format(owner=owner.name, client=client),
            preflight.FIX_OTHER_CLIENT.format(client=client),
        )

    def _build(self, **kwargs: Any) -> DeployPlan:
        result = build(ignored=self._ignored, **kwargs)
        refused = self._other_client()
        if refused is None:
            return result
        return DeployPlan((), (refused, *result.failures), result.warnings)

    def local(self) -> DeployPlan:
        """The local rules only, before any read of the tenant."""
        return self._build(
            root=self.root,
            staged=self.staged or self.root,
            items=enumerate_items(self.root),
            cloud=None,
            deployed={},
            git=self._git(),
            take_over=self.take_over,
            scope=self.scope,
        )

    def plan(self, target: gate.Target, read: gate.Reader) -> gate.Draft:
        where = f"{target.profile.name}/{target.workspace}"
        items = enumerate_items(self.root)
        git = self._git()
        staged = self.staged or self.root
        rows = list_items(read, target.workspace_id, where)
        cloud = parse_cloud(rows)
        # Every list id goes into a request path, the plan, the journal and
        # the activity log: an id that is not a UUID is tenant text, never
        # echoed. The plan stops on it.
        if any(not _ITEM_ID.fullmatch(item.id) for item in cloud):
            raise gate.GateRefused(REFUSED_READ, BAD_LIST_ID.format(where=where))
        journal = list((self.journal or journal_rows)(
            target.profile.name, target.workspace_id
        ))
        deployed = last_deploys(journal)
        result = self._build(
            root=self.root,
            staged=staged,
            items=items,
            cloud=cloud,
            deployed=deployed,
            git=git,
            take_over=self.take_over,
            scope=self.scope,
        )
        self.result = result
        if result.failures:
            raise PreflightFailed(result.failures)
        sending = [row for row in result.items if row.action != ACTION_SKIP]
        if not sending:
            raise NothingToDeploy(result)
        creates = [row for row in sending if row.action == ACTION_CREATE]
        expected = {
            item_type: sum(1 for c in cloud if c.type == item_type)
            + sum(1 for row in creates if row.item.type == item_type)
            for item_type in sorted({row.item.type for row in result.items})
        }
        return gate.Draft(
            does=(
                f"deploy {len(sending)} of {len(result.items)} item(s) from the "
                f"repo to {where}"
            ),
            changes=(
                *(
                    gate.Change(
                        row.label,
                        STATE_UNKNOWN if row.before == row.after else row.before,
                        row.after,
                    )
                    for row in result.items
                ),
                gate.Change(
                    COMMIT, last_commit(journal) or NO_COMMIT, git.head or NO_COMMIT
                ),
            ),
            requests=tuple(request_of(row, target.workspace_id) for row in sending),
            postconditions={
                "sent": [
                    [row.label, row.item.type, row.item.name, row.action, row.item_id]
                    for row in sending
                ],
                "ids held": [
                    [row.label, row.item_id] for row in result.items if row.id_held
                ],
                "created": [[row.item.type, row.item.name] for row in creates],
                "one of each name": [
                    [row.item.type, row.item.name] for row in result.items
                ],
                "counts": expected,
                "static datasource": [
                    row.label for row in sending if row.item.type == TYPE_MODEL
                ],
            },
            revision="|".join(
                [git.head, *sorted(f"{c.type}:{c.id}:{c.name}" for c in cloud)]
            ),
            warnings=result.warnings,
            next_step=f"fs deploy {self.scope} --plan" if result.waiting else "",
        )

    def verify(
        self, plan: gate.Plan, read: gate.Reader, sent: tuple[gate.Sent, ...]
    ) -> Sequence[str]:
        """#113 decision 4, in order: each answer landed (a `202` is waited
        on), the item list (ids held, creates, names, counts), then the
        static datasource of each model sent, on the definition read back."""
        conditions = plan.draft.postconditions
        sleep = self.sleep or real_sleep
        workspace_id = plan.target.workspace_id
        unmet: list[str] = []
        landed: dict[str, str] = {}
        #: label → (type, name, the id the tenant gave) of each create.
        created: dict[str, tuple[str, str, str]] = {}
        rows = conditions.get("sent", [])
        for (label, item_type, name, action, item_id), answer in zip(
            rows, sent, strict=True
        ):
            result, why = self._answer(label, answer, read, sleep, action)
            if why:
                unmet.append(why)
            elif action == ACTION_CREATE:
                created[label] = (item_type, name, str(_at(result, "id") or ""))
            else:
                landed[label] = item_id
        where = f"{plan.target.profile.name}/{plan.target.workspace}"
        cloud = parse_cloud(list_items(read, workspace_id, where))
        ids = {item.id for item in cloud}
        unmet += [
            f"{label} kept its id {item_id}"
            for label, item_id in conditions.get("ids held", [])
            if item_id not in ids
        ]
        for item_type, name in conditions.get("created", []):
            if not any(c.type == item_type and c.name == name for c in cloud):
                word = TYPE_WORDS.get(item_type, item_type)
                unmet.append(f"{word} {name} was created")
        for label, (item_type, name, new_id) in created.items():
            # The id the tenant gave is trusted only when the item list holds
            # exactly one item with it, of the planned type and name.
            valid = bool(_ITEM_ID.fullmatch(new_id))
            listed = [c for c in cloud if valid and c.id == new_id]
            if len(listed) == 1 and (listed[0].type, listed[0].name) == (
                item_type,
                name,
            ):
                landed[label] = new_id
            else:
                unmet.append(CREATED_ID.format(label=label, item_id=shown_id(new_id)))
        counts: dict[tuple[str, str], int] = {}
        for item in cloud:
            key = (item.type, fold(item.name))
            counts[key] = counts.get(key, 0) + 1
        for item_type, name in conditions.get("one of each name", []):
            count = counts.get((item_type, fold(name)), 0)
            if count > 1:
                word = TYPE_WORDS.get(item_type, item_type)
                unmet.append(f"one {word} named {name} (the workspace holds {count})")
        for item_type, want in dict(conditions.get("counts", {})).items():
            have = sum(1 for c in cloud if c.type == item_type)
            if have != want:
                word = TYPE_WORDS.get(item_type, item_type)
                unmet.append(f"{want} {word} item(s) (the workspace holds {have})")
        for label in conditions.get("static datasource", []):
            if label in landed:
                unmet += self._datasource(
                    label, landed[label], workspace_id, read, sleep
                )
        self.landed = landed
        return unmet

    def _wait(
        self, operation: str, read: gate.Reader, sleep: Any, retry_after: float
    ) -> Any:
        """The end state of one operation, or `None` when the wait ran out.
        The first read waits `retry_after`, the `Retry-After` of the `202`."""

        def ended() -> Any:
            state_now = read(f"/operations/{operation}")
            if _at(state_now, "status") in OPERATION_WAITING:
                return None
            return state_now if isinstance(state_now, Mapping) else {}

        first = min(max(retry_after, 0.0), gate.POLL_MAX_INTERVAL)
        if first:
            sleep(first)
        interval = max(first, POLL_INTERVAL)
        return gate.poll(
            patient(ended, sleep),
            attempts=gate.attempts_within(
                POLL_SECONDS - first,
                interval,
                backoff=POLL_BACKOFF,
                max_interval=POLL_MAX_WAIT,
            ),
            interval=interval,
            sleep=sleep,
            backoff=POLL_BACKOFF,
            max_interval=POLL_MAX_WAIT,
        )

    def _operation(
        self,
        operation: str,
        read: gate.Reader,
        sleep: Any,
        what: str,
        result: bool,
        retry_after: float = 0.0,
    ) -> tuple[Any, str]:
        """Wait on an operation; with `result`, read what it made."""
        ended = self._wait(operation, read, sleep, retry_after)
        if ended is None:
            minutes = round(POLL_SECONDS / 60)
            return None, f"{what} (still running after {minutes} minutes)"
        status = _at(ended, "status")
        if status != OPERATION_SUCCEEDED:
            code = _at(ended, "error", "errorCode")
            shown = redact_text(f"{status}, {code}" if code else str(status))
            return None, f"{what} (the operation ended {shown})"
        if not result:
            return {}, ""
        return read(f"/operations/{operation}/result"), ""

    def _answer(
        self, label: str, answer: gate.Sent, read: gate.Reader, sleep: Any, action: str
    ) -> tuple[Any, str]:
        """What one send made, or why it is unmet: a `200`/`201` landed, a
        `202` is waited on."""
        what = f"{label} was sent"
        if answer.status in (200, 201):
            return answer.body, ""
        if answer.status != 202:
            return None, f"{what} (the tenant answered {answer.status})"
        operation = operation_of(answer)
        if operation is None:
            return None, f"{what} (the tenant named no operation to wait on)"
        return self._operation(
            operation,
            read,
            sleep,
            what,
            action == ACTION_CREATE,
            float(answer.retry_after or 0),
        )

    def _datasource(
        self,
        label: str,
        item_id: str,
        workspace_id: str,
        read: gate.Reader,
        sleep: Any,
    ) -> list[str]:
        """The static datasource of one model, on its definition read back
        from the tenant (#81, #113 §4)."""
        what = f"{label} has a static datasource"
        if not _ITEM_ID.fullmatch(item_id):
            return [f"{what} (no item id to read its definition)"]
        try:
            answer = read(definition_path(workspace_id, item_id))
        except gate.GateRefused as exc:
            if exc.reason == gate.REFUSED_BUDGET:
                # The reserve is kept (#228): the verify ends here, and the
                # gate reads nothing more.
                raise
            return [f"{what} (its definition could not be read: {exc.reason})"]
        if not isinstance(answer, gate.Sent):
            return [f"{what} (its definition could not be read)"]
        definition, why = self._answer(label, answer, read, sleep, ACTION_CREATE)
        if why:
            return [f"{what} (its definition could not be read: {why})"]
        parts = _at(definition, "definition", "parts")
        if not isinstance(parts, list):
            return [f"{what} ({NO_MODEL_PARTS})"]
        # No evidence is no pass: a definition with no model part, or with a
        # model part that is not base64 UTF-8 text, is unmet.
        model_parts = [
            part
            for part in parts
            if isinstance(part, Mapping) and _is_model_part(part.get("path"))
        ]
        decoded = parts_from_definition(parts)
        if not decoded:
            return [f"{what} ({NO_MODEL_PARTS})"]
        if len(decoded) != len(model_parts):
            return [f"{what} ({UNREAD_PART})"]
        found = check_datasource_static(decoded)
        return [f"{what} ({redact_text(finding.text)})" for finding in found]


def _is_model_part(path: Any) -> bool:
    """A part `check_datasource_static` reads: TMDL or `model.bim`."""
    return isinstance(path, str) and (
        path.endswith(".tmdl") or path.rsplit("/", 1)[-1] == "model.bim"
    )
