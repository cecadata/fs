"""The v0.7 write actions of the Radar pane, as locked on #154 (2026-10-14).

ADR 0003 §4, amended 2026-10-15. This module holds what the pane draws for
the v0.7 writes, which change who or when and reach other people (ADR 0004
§5); `radar.py` wires it in. It never sends and never reads: every write goes
through `cli/gate.run_write`, which `radar.py` calls in a worker, with the
v0.5 confirm of `radar_writes.py`.

**Two more item rows**, above `Details as JSON`, the same for every item:
`Change schedule` (a model and a run item) and `Take over` (a model; a run
item shows it dim, `models only`).

**A form first, then the plan.** A schedule and a role need input, so a
small form takes the place of the action list, in exactly the rows of that
block: the facts stay above, and nothing moves while a person types. `⏎`
swaps the form for the plan and the two typed fields of v0.5. `esc` leaves
the whole write.

- **The schedule form:** on or off, the days, the times on `:00` or `:30`,
  and the time zone of the profile (not a field). The plan is the gate's:
  the slot strip of `fs schedule set --plan` is the CLI's only.
- **The access picker:** `Change access` on the workspace card of #149,
  above `Copy link`: the role assignments of the workspace. `←→` cycles
  the role of the row, `remove` included, and the `+ add` row takes the
  object id of a new member (`space` picks its type): one change per plan. A
  member whose removal or lower role would leave no admin is dim, `last
  admin`, and takes no role. The gate refuses that plan too, with no field.

Every plan has its `reaches` line pinned under the head line
(`radar_writes.confirm_view`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.text import Text

from fabricsensei.cli.screens import radar_writes as writes
from fabricsensei.cli.screens.brand import cut
from fabricsensei.cli.tokens import GLYPH_WARN, MENU_FG, TEAL, WARN_AMBER
from fabricsensei.core import gate, radar
from fabricsensei.core.profiles import Profile
from fabricsensei.core.redact import ID_RE
from fabricsensei.core.writes import access as access_write
from fabricsensei.core.writes import schedule as schedule_write
from fabricsensei.core.writes.takeover import TakeOver

#: The kinds of the two item rows, and of the workspace's access picker.
SCHEDULE, TAKEOVER, ACCESS = "schedule", "takeover", "access"
ITEM_KINDS = frozenset({SCHEDULE, TAKEOVER})

#: The labels and the reason of the rows (the lock of #154).
LABEL_SCHEDULE = "Change schedule"
LABEL_TAKEOVER = "Take over"
LABEL_ACCESS = "Change access"
MODELS_ONLY = "models only"

#: What a form's key says: plan it now.
PLAN = "plan"


def item_rows(model: radar.Model) -> list[writes.Row]:
    """(label, command, kind) of the two v0.7 rows of one item."""
    path = writes.scope(model)
    schedule = (LABEL_SCHEDULE, f"fs schedule set {path}", SCHEDULE)
    if model.is_run:
        take = (LABEL_TAKEOVER, MODELS_ONLY, writes.IDLE)
    else:
        take = (LABEL_TAKEOVER, f"fs takeover {path}", TAKEOVER)
    return [schedule, take]


def _line(text: Text, width: int) -> Text:
    """One row of a form: cut to the pane, never wrapped."""
    text.no_wrap, text.overflow = True, "ellipsis"
    text.truncate(width, overflow="ellipsis")
    return text


def _block(rows: list[Text], keys: str, width: int) -> RenderableType:
    """`rows`, blank rows, then the key line: exactly `writes.BLOCK_ROWS`."""
    body = rows[: writes.BLOCK_ROWS - 1]
    body += [Text() for _ in range(writes.BLOCK_ROWS - 1 - len(body))]
    return Group(*body, _line(Text(keys, style="dim"), width))


# -- the schedule form --------------------------------------------------------

DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
FIELDS = ("on", "days", "times")
#: The most characters the times field takes.
TIMES_MAX = 40
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")

#: The words of the form.
WAS_NONE = "no schedule now"
WAS_UNREAD = "not read"
SWITCHES = "space switches"
NO_TIMES = "none"
ZONE_WORD = "{zone} · profile"
SCHEDULE_KEYS = "↑↓ ←→ space · ⏎ plan · esc leaves"
NOT_A_TIME = "{word} is not a time · type 06:00"
OFF_GRID = "{word} · a time starts on :00 or :30"
PICK_DAY = "pick a day · space on a day"
TYPE_TIME = "type a time · 06:00"
NOTHING_CHANGED = "nothing changed yet"


def slot_times(text: str) -> tuple[list[str], str]:
    """The typed times as sorted `HH:MM`, and what is wrong with them."""
    found: set[str] = set()
    for word in text.replace(",", " ").split():
        clock = _CLOCK.fullmatch(word)
        if clock is None or int(clock[1]) > 23 or int(clock[2]) > 59:
            return [], NOT_A_TIME.format(word=word)
        if clock[2] not in ("00", "30"):
            return [], OFF_GRID.format(word=word)
        found.add(f"{int(clock[1]):02d}:{clock[2]}")
    return sorted(found), ""


@dataclass
class ScheduleForm:
    """The input of one schedule change. Nothing is read or sent here: the
    plan reads the schedule as it is now, and shows before → after."""

    key_of: str
    model: radar.Model
    #: The profile's time zone: the zone of the typed times.
    zone: str
    on: bool = False
    days: list[bool] = field(default_factory=lambda: [True] * 7)
    times: str = ""
    #: A dim word beside on/off: what the pane knew of the schedule.
    was: str = ""
    at: int = 0
    day: int = 0
    note: str = ""
    start: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        # A schedule nobody read has no state to match: any ask is a change,
        # so turning it off is never `nothing changed yet`.
        self.start = ("unread",) if self.was == WAS_UNREAD else self.state()

    def state(self) -> tuple[Any, ...]:
        """What the form asks: a schedule that is off asks nothing else."""
        if not self.on:
            return (False,)
        return (True, tuple(self.days), tuple(slot_times(self.times)[0]))

    def wanted(self) -> schedule_write.Wanted:
        """What `fs schedule set` would be asked. The times are in the
        profile's zone (`ChangeSchedule.profile_zone`)."""
        if not self.on:
            return schedule_write.Wanted(on=False)
        picked = tuple(n for n, on in enumerate(self.days) if on)
        times = tuple(slot_times(self.times)[0])
        return schedule_write.Wanted(on=True, days=picked, times=times)

    def problem(self) -> str:
        """What keeps the form from a plan, or blank. A refusal of the gate is
        not a problem of the form: the pane shows it."""
        times, wrong = slot_times(self.times)
        if wrong:
            return wrong
        if self.on and not any(self.days):
            return PICK_DAY
        if self.on and not times:
            return TYPE_TIME
        if self.state() == self.start:
            return NOTHING_CHANGED
        return ""

    def key(self, key: str, character: str | None) -> str:
        """One key: `PLAN` on `⏎` with nothing wrong, `LEFT` on `esc`."""
        self.note = ""
        if key == "escape":
            return writes.LEFT
        if key == "enter":
            self.note = self.problem()
            return "" if self.note else PLAN
        if key in ("up", "down"):
            self.at = (self.at + (1 if key == "down" else -1)) % len(FIELDS)
            return ""
        name = FIELDS[self.at]
        if key == "space" or character == " ":
            if name == "on":
                self.on = not self.on
            elif name == "days":
                self.days[self.day] = not self.days[self.day]
            else:
                self.times = (self.times + " ")[:TIMES_MAX]
        elif name == "days" and key in ("left", "right"):
            self.day = (self.day + (1 if key == "right" else -1)) % len(DAYS)
        elif name == "times" and key == "backspace":
            self.times = self.times[:-1]
        elif name == "times" and character and len(character) == 1 and (
            character in "0123456789:,"
        ):
            self.times = (self.times + character)[:TIMES_MAX]
        return ""


def form_of(
    model: radar.Model,
    rows: Sequence[Mapping[str, Any]] | None,
    zone: str,
    today: date,
) -> ScheduleForm:
    """The form, filled from the schedule the pane holds, in the profile's
    zone. A schedule whose days run at other times in that zone, or that is
    not weekly, keeps its days and leaves the times to type."""
    if rows is None:
        return ScheduleForm(model.key, model, zone, was=WAS_UNREAD)
    if not rows:
        return ScheduleForm(model.key, model, zone, was=WAS_NONE)
    first = rows[0]
    if model.is_run:
        slots = schedule_write.item_slots(first)
    else:
        slots = schedule_write.model_slots(first)
    if slots is None:
        return ScheduleForm(model.key, model, zone, was=WAS_UNREAD)
    days, times = [True] * 7, ""
    groups = schedule_write.local_groups(slots, zone, today)
    if len(groups) == 1:
        named = groups[0]["days"]
        days = [name in named for name in schedule_write.DAY_NAMES]
        times = ", ".join(groups[0]["times"])
    elif slots.days:
        days = [n in slots.days for n in range(7)]
    return ScheduleForm(
        model.key, model, zone, on=slots.enabled, days=days, times=times
    )


def schedule_view(form: ScheduleForm, width: int) -> RenderableType:
    """The form in the rows of the action block. Values are cut to the row."""

    def row(n: int | None, label: str, value: Text) -> Text:
        here = n is not None and form.at == n
        out = Text("› " if here else "  ", style=TEAL)
        out.append(f"{label:<7}", style="dim")
        out.append_text(value)
        return _line(out, width)

    at = FIELDS[form.at]
    on = Text(
        schedule_write.STATE_ON if form.on else schedule_write.STATE_OFF,
        style=f"bold {MENU_FG}" if form.on else "dim",
    )
    if form.was:
        on.append(f" · {form.was}", style="dim")
    on.append(f"  {SWITCHES}", style="dim")
    days = Text()
    for n, (word, picked) in enumerate(zip(DAYS, form.days, strict=True)):
        style = f"bold {MENU_FG}" if picked else "dim"
        if at == "days" and n == form.day:
            style += " reverse"
        days.append(word, style=style)
        days.append(" ")
    times = Text(form.times, style=f"bold {TEAL}" if at == "times" else "")
    if at == "times":
        times.append("▌", style=TEAL)
    elif not form.times.strip():
        times.append(NO_TIMES, style="dim")
    note = Text()
    if form.note:
        note = _line(Text(f"{GLYPH_WARN} {form.note}", style=WARN_AMBER), width)
    rows = [
        row(0, "on", on),
        row(1, "days", days),
        row(2, "times", times),
        row(None, "zone", Text(ZONE_WORD.format(zone=form.zone), style="dim")),
        Text(),
        note,
    ]
    return _block(rows, SCHEDULE_KEYS, width)


# -- the access picker --------------------------------------------------------

#: The role a row turns into to take the member out.
REMOVE = "remove"
#: The principal types the `+ add` row cycles with `space`.
ADD_TYPES = ("User", "Group", "ServicePrincipal", "ServicePrincipalProfile")
#: The member rows in view: the block less its head, the add row, the note,
#: a blank row and the key line. More scroll inside them.
MEMBER_ROWS = writes.BLOCK_ROWS - 5
#: The width of the role column.
ROLE_W = 11

#: The words of the picker.
MEMBERS_HEAD = "members · ←→ role"
READING = "reading the members …"
NOT_READ_HEAD = "members not read"
LAST_ADMIN = "last admin"
LAST_ADMIN_NOTE = "last admin · add one first"
ADD = "+ add "
ACCESS_KEYS = "↑↓ who · ←→ role · ⏎ plan · esc leaves"
ENDED_KEYS = "esc leaves · Change access reads again"
PICK_ROLE = "pick a role with ←→ first"
TYPE_ID = "type the object id · fs looks up no name"
ALREADY = "already a member · change its role"
#: The characters of an object id.
_HEX = "0123456789abcdef-"


def card_rows(rows: list[writes.Row], scope: str) -> list[writes.Row]:
    """The workspace card's rows (#149) with `Change access` above `Copy
    link`: seven rows for every workspace."""
    at = next(n for n, (label, _, _) in enumerate(rows) if label == "Copy link")
    access = (LABEL_ACCESS, f"fs access {scope}", ACCESS)
    return [*rows[:at], access, *rows[at:]]


@dataclass
class AccessForm:
    """One access change of one workspace. `members` is `None` until the
    list is read. `closed` takes every key but `esc`: a read that failed, a
    refusal, or a write that ran."""

    key_of: str
    client: str
    #: The linked name of the workspace: the name the confirm asks for.
    workspace: str
    workspace_id: str
    members: tuple[access_write.Assignment, ...] | None = None
    at: int = 0
    top: int = 0
    #: The one change: the row (the add row is `len(members)`) and its role.
    pick: int | None = None
    to: str = ""
    add: str = ""
    add_type: int = 0
    note: str = ""
    closed: bool = False

    @property
    def add_row(self) -> int:
        return len(self.members or ())

    @property
    def admins(self) -> int:
        return len(access_write.admins(self.members or ()))

    def last_admin(self, n: int) -> bool:
        """The row of the only `Admin`: no removal and no lower role."""
        members = self.members or ()
        return n < len(members) and members[n].role == access_write.ADMIN and (
            self.admins <= 1
        )

    def key(self, key: str, character: str | None) -> str:
        """One key: `PLAN` on `⏎` with nothing wrong, `LEFT` on `esc`."""
        self.note = ""
        if key == "escape":
            return writes.LEFT
        if self.members is None or self.closed:
            return ""
        last = self.add_row
        if key == "enter":
            self.note = self.problem()
            return "" if self.note else PLAN
        if key in ("up", "down"):
            self.at = (self.at + (1 if key == "down" else -1)) % (last + 1)
            low = min(self.at, last - 1)
            self.top = max(min(self.top, low), low - MEMBER_ROWS + 1, 0)
        elif key in ("left", "right"):
            self._role(1 if key == "right" else -1)
        elif self.at == last:
            if key == "space" or character == " ":
                self.add_type = (self.add_type + 1) % len(ADD_TYPES)
            elif key == "backspace":
                self.add = self.add[:-1]
            elif character and len(character) == 1 and character.lower() in _HEX:
                self.add = (self.add + character.lower())[:36]
            if self.add and self.pick != last:
                self.pick, self.to = last, access_write.ROLES[-1]
            elif not self.add and self.pick == last:
                self.pick, self.to = None, ""
        return ""

    def _role(self, step: int) -> None:
        last = self.add_row
        if self.at == last:
            order = list(access_write.ROLES)
            now = self.to if self.pick == last else access_write.ROLES[-1]
        elif self.last_admin(self.at):
            self.note = LAST_ADMIN_NOTE
            return
        else:
            order = [*access_write.ROLES, REMOVE]
            held = (self.members or ())[self.at].role
            now = self.to if self.pick == self.at else held
            if now not in order:
                now = order[-1]
        to = order[(order.index(now) + step) % len(order)]
        # One change per plan: a change on this row drops one on another.
        self.pick, self.to = self.at, to
        if self.at != last and to == (self.members or ())[self.at].role:
            self.pick, self.to = None, ""

    def problem(self) -> str:
        if self.pick is None:
            return PICK_ROLE
        if self.pick == self.add_row:
            if not ID_RE.fullmatch(self.add):
                return TYPE_ID
            if any(m.principal_id == self.add for m in self.members or ()):
                return ALREADY
        return ""

    def change(self) -> access_write.AccessChange:
        """The one change, as `fs access` sends it."""
        if self.pick == self.add_row:
            return access_write.AccessChange(
                action=access_write.ACTION_ADD,
                principal_id=self.add,
                principal_type=ADD_TYPES[self.add_type],
                role=self.to,
            )
        one = (self.members or ())[self.pick or 0]
        if self.to == REMOVE:
            return access_write.AccessChange(
                action=access_write.ACTION_REMOVE,
                principal_id=one.principal_id,
                principal_type=one.kind,
                assignment_id=one.id,
            )
        return access_write.AccessChange(
            action=access_write.ACTION_SET,
            principal_id=one.principal_id,
            principal_type=one.kind,
            role=self.to,
            assignment_id=one.id,
        )


def _who(name: str, kind: str, room: int, style: str) -> Text:
    """A member's name; a group or an app says so after it, dim."""
    word = access_write.kind_word(kind)
    tail = "" if kind == access_write.USER else f" · {word}"
    head = cut(name, max(room - cell_len(tail), 4))
    out = Text(head, style=style)
    out.append(cut(tail, room - cell_len(head)), style="dim")
    return out


def _member_row(
    cursor: bool, mark: Text, who: Text, role: Text, width: int, dim: bool = False
) -> Text:
    room = max(width - 4 - ROLE_W - 1, 6)
    out = Text("›" if cursor else " ", style=TEAL)
    out.append(" ")
    out.append_text(mark)
    out.append(" ")
    who.truncate(room, overflow="ellipsis")
    out.append_text(who)
    out.append(" " * (room - cell_len(who.plain) + 1))
    out.append_text(role)
    if dim:
        out.stylize("dim")
    return _line(out, width)


def picker_head(form: AccessForm) -> str:
    """The head line of the picker: what it holds now. A read that ended
    with no list says so; only a read that runs says `reading`."""
    if form.members is not None:
        return MEMBERS_HEAD
    return NOT_READ_HEAD if form.closed else READING


def picker_view(form: AccessForm, width: int, result: Text | None) -> RenderableType:
    """The picker in the rows of the action block: the head, the member rows,
    the add row, the note (or the last result) and the key line."""
    active = form.members is not None and not form.closed
    rows: list[Text] = [
        Text(picker_head(form), style="dim")
    ]
    members = form.members or ()
    room = max(width - 4 - ROLE_W - 1, 6)
    for n in range(form.top, min(form.top + MEMBER_ROWS, len(members))):
        one = members[n]
        here = active and n == form.at
        name = one.name or one.principal_id
        who = _who(name, one.kind, room, f"bold {TEAL}" if here else MENU_FG)
        if form.last_admin(n):
            rows.append(
                _member_row(here, Text(" "), who, Text(LAST_ADMIN), width, dim=True)
            )
            continue
        mark, role = Text(" "), Text(one.role, style="dim")
        if form.pick == n and form.to == REMOVE:
            mark, role = Text("-", style=WARN_AMBER), Text(REMOVE, style=WARN_AMBER)
        elif form.pick == n:
            mark = Text("~", style=MENU_FG)
            role = Text(form.to, style=f"bold {MENU_FG}")
        rows.append(_member_row(here, mark, who, role, width))
    rows += [Text() for _ in range(MEMBER_ROWS + 1 - len(rows))]
    if form.members is not None:
        here = active and form.at == form.add_row
        adding = form.pick == form.add_row
        typed = form.add
        # The end of a long id stays in view while it is typed.
        if cell_len(ADD + typed) + 1 > room:
            typed = "…" + typed[-max(room - cell_len(ADD) - 2, 1) :]
        who = Text(ADD, style="dim")
        who.append(typed, style=f"bold {TEAL}" if here else MENU_FG)
        if here:
            who.append("▌", style=TEAL)
        kind = access_write.kind_word(ADD_TYPES[form.add_type])
        who.append(f" · {kind}", style="dim")
        role = Text(
            form.to if adding else access_write.ROLES[-1],
            style=f"bold {MENU_FG}" if adding else "dim",
        )
        rows.append(
            _member_row(here, Text("+" if adding else " ", style=MENU_FG), who, role,
                        width)
        )  # fmt: skip
    else:
        rows.append(Text())
    rows.append(Text())
    if result is not None:
        rows.append(_line(result.copy(), width))
    elif form.note:
        rows.append(_line(Text(f"{GLYPH_WARN} {form.note}", style=WARN_AMBER), width))
    else:
        rows.append(Text())
    return _block(rows, ACCESS_KEYS if active else ENDED_KEYS, width)


# -- the write ----------------------------------------------------------------


def item_write(
    model: radar.Model, kind: str, profile: Profile, form: ScheduleForm | None
) -> tuple[gate.WriteType, gate.Target] | None:
    """The write type of a v0.7 item row, and its target. `None` when the
    workspace is not linked, or the row has nothing to write."""
    name = writes.linked_name(profile, model.row.workspace_id)
    if name is None:
        return None
    row = model.row
    write: gate.WriteType
    if kind == TAKEOVER and not model.is_run:
        write = TakeOver(dataset_id=row.item_id, model=row.name)
    elif kind == SCHEDULE and form is not None and form.key_of == model.key:
        write = schedule_write.ChangeSchedule(
            item_id=row.item_id,
            item=row.name,
            item_type=row.type,
            wanted=form.wanted(),
            profile_zone=profile.zone,
        )
    else:
        return None
    return write, gate.Target(profile, name)
