"""Profiles — one profile per client, per ADR 0001 §8.

`profiles.yml` holds non-secret config only. A token never appears in this
file; credentials are keychain-only (`core.secrets`).

File shape:

```yaml
version: 1
active: acme
repo_map:
  /Users/me/work/acme: acme
profiles:
  acme:
    name: acme
    tenant_id: ...
    ...
```

`repo_map` is a top-level path → profile mapping rather than a field on the
profile, so the locked §8 schema stays exactly as the ADR states it. An optional
top-level `radar_interval: 30` sets Radar's check speed in minutes. An optional
top-level `pill: square` draws the selection with square ends, for a terminal
font with no Powerline glyphs (ADR 0003 §12.4).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import ntpath
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from fabricsensei.core.config import ensure_config_dir, owner_only, profiles_path

SCHEMA_VERSION = 1

AUTH_FLOWS = ("device-code", "browser")
DEFAULT_ACCENT = "#249D87"
#: The default accent before v0.3. It was stored on every save, so a profile
#: that holds it never chose a colour. It is read as the default above. The
#: file is not rewritten on read.
RETIRED_DEFAULT_ACCENT = "#498AEA"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
#: A tenant id is a GUID, never `common`, `organizations` or a path. The same
#: rule as `fabric.tenant.clean_tenant_id`, kept here so a load does not pull
#: in the HTTP client.
_TENANT_RE = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_NIL_TENANT = "00000000-0000-0000-0000-000000000000"
#: A deploy env name (#81): the same shape as a profile name.
ENV_NAME_RE = _NAME_RE

PROFILE_ENV = "FS_PROFILE"

#: The stage of a workspace (ADR 0004 §5). A workspace with no stage counts as
#: `prod`, so the stricter confirm is the default.
STAGE_DEV = "dev"
STAGE_TEST = "test"
STAGE_PROD = "prod"
STAGES = (STAGE_DEV, STAGE_TEST, STAGE_PROD)

#: The shapes of the selection pill (ADR 0003 §12.4). Rounded needs a Nerd
#: Font, so it has a square fallback.
PILL_ROUNDED = "rounded"
PILL_SQUARE = "square"
PILLS = (PILL_ROUNDED, PILL_SQUARE)

#: Old command name → the name that replaced it (ADR 0003 §8, ADR 0004 §7).
#: An old name runs nothing: it prints `renamed: fs <new>` and exits 2. It
#: stays reserved, so a client can never take the word and change what a
#: script that still types it does.
RENAMED = {
    "watch": "radar",
    "status": "blip",
    "activity": "logs",
    "profile": "clients",
    "init": "connect",
    "doctor": "selftest",
}

#: Every `fs` command name, the old names included (ADR 0004 §7). `fs <client>`
#: is Blip for that client, and a command wins over a client of the same name,
#: so a client named like a command could never be reached by name. The CLI
#: tests check that every registered command is in this set.
#:
#: The commands announced for later versions are reserved now. Only a new name
#: is checked, so a client created today as `deploy` would stay, and lose its
#: `fs deploy` the day the command ships.
COMMAND_NAMES = frozenset(
    {
        # The menu names (ADR 0003 §8) and the commands outside the menu.
        "radar", "blip", "logs", "clients", "connect", "auth", "selftest",
        "ws", "version", "reset",
        # The old names: gone at v0.4, reserved for good.
        *RENAMED,
        # Announced in `fs --help` and ADR 0004 §3, §5: v0.5 to v0.7.
        "refresh", "run", "cancel", "schedule", "deploy", "model", "diff",
        "lint", "serve", "show", "sql-sync", "why",
        # v0.6 (#151).
        "rebind",
        # v0.6 (#152).
        "git",
        # v0.6 (#153).
        "pipeline",
        # v0.6 (#150).
        "params",
        # v0.7 (#155).
        "takeover",
        # v0.7 (#156).
        "access",
        # v1.0 (#275).
        "repo",
    }
)  # fmt: skip


#: The time zone of a profile with none set (#78).
DEFAULT_TIME_ZONE = "UTC"


def is_time_zone(name: str) -> bool:
    """Whether `name` is an IANA time zone this machine knows."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def check_new_name(name: str) -> None:
    """Refuse a new profile whose name is an `fs` command."""
    if name in COMMAND_NAMES:
        raise ProfileError(
            f"{name!r} is an fs command name (some ship in later versions), so "
            f"`fs {name}` could never reach this client — pick another name.",
            field_name="name",
            safe="the profile name is an fs command name",
        )


class ProfileError(ValueError):
    """A profile is invalid, missing, or corrupt.

    The message may quote the offending value, which is the right thing when an
    operator just typed it. It is the wrong thing when the value came out of a
    hand-edited `profiles.yml`: any field in that file can have had a
    connection string or a token pasted into it, and a check that echoes the
    file back puts it on screen and into `--json`.

    `safe_detail` is the form for anything that reports on the *file*: a fixed
    sentence per failure class, plus the offending field's **name**, never its
    value.
    """

    def __init__(
        self, message: str, *, field_name: str | None = None, safe: str | None = None
    ) -> None:
        super().__init__(message)
        self.field_name = field_name
        self._safe = safe

    @property
    def safe_detail(self) -> str:
        detail = self._safe or "the profile config is invalid"
        return f"{detail} (field: {self.field_name})" if self.field_name else detail


class ProfileConflict(ProfileError):
    """Another command changed a profile this one changes, between this
    command's read of `profiles.yml` and its save. Nothing is saved."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"{name} changed in profiles.yml while this command ran — nothing "
            "was saved. Run the command again.",
            safe="a profile changed while the command ran",
        )


#: How long a save waits for another command's lock of `profiles.yml`.
LOCK_TIMEOUT = 5.0
#: The lock refused for longer than `LOCK_TIMEOUT`.
LOCKED = (
    "profiles.yml is held by another fs command — nothing was saved. Run the "
    "command again in a moment."
)


def lock_path() -> Path:
    """The sidecar file the lock of `profiles.yml` is taken on."""
    return profiles_path().with_name(profiles_path().name + ".lock")


def _try_lock(fd: int) -> bool:
    """One try at the exclusive lock of `fd`. `fcntl.flock` on macOS and
    Linux, `msvcrt.locking` on Windows. A platform with neither takes no
    lock: the save then runs as it did before the lock (documented)."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        try:
            import msvcrt
        except ImportError:
            return True
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        try:
            import msvcrt
        except ImportError:
            return
        with contextlib.suppress(OSError):
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def profiles_lock(timeout: float | None = None) -> Iterator[None]:
    """The exclusive lock of `profiles.yml` (Codex round 2, F2): one save at
    a time, across processes. Advisory, on a sidecar file of mode 0600 next
    to `profiles.yml`. A lock held past `timeout` seconds raises a
    `ProfileError` with one line, and nothing is saved."""
    ensure_config_dir()
    path = lock_path()
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        wait = LOCK_TIMEOUT if timeout is None else timeout
        deadline = time.monotonic() + wait
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise ProfileError(LOCKED, safe="profiles.yml is locked")
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def derive_token_cache_name(microsoft_account: str, tenant_id: str) -> str:
    """`token_cache_name = hash(microsoft_account_upn + tenant_id)` (ADR §8).

    Case- and whitespace-insensitive, with an explicit separator so that no two
    different (account, tenant) pairs can concatenate to the same string.
    """
    upn = (microsoft_account or "").strip().lower()
    tenant = (tenant_id or "").strip().lower()
    if not upn or not tenant:
        raise ProfileError(
            "microsoft_account and tenant_id are both required",
            field_name="microsoft_account, tenant_id",
            safe="a required identity field is empty",
        )
    digest = hashlib.sha256(f"{upn}|{tenant}".encode()).hexdigest()
    return digest[:32]


def same_tenant(tenant_id: str) -> str:
    """A tenant id as two ids are compared: trimmed, in lower case."""
    return (tenant_id or "").strip().lower()


def _under(target: Path, mapped: Path) -> bool:
    """Whether `target` is `mapped` or inside it.

    On macOS a disk is commonly case-insensitive, so a link typed in other
    letter case is the same folder: the parts are compared casefolded, and
    the match is confirmed as the same folder on disk. Linux counts case.
    """
    if target == mapped or mapped in target.parents:
        return True
    if sys.platform != "darwin":
        return False
    depth = len(mapped.parts)
    if len(target.parts) < depth:
        return False
    head = target.parts[:depth]
    if [p.casefold() for p in head] != [p.casefold() for p in mapped.parts]:
        return False
    try:
        return os.path.samefile(Path(*head), mapped)
    except OSError:
        return False


def moved_identity(store: ProfileStore, profile: Profile) -> bool:
    """Whether saving `profile` moves its name to another tenant or account."""
    previous = store.profiles.get(profile.name)
    return previous is not None and not previous.same_identity(profile)


def stranded_cache_name(store: ProfileStore, profile: Profile) -> str:
    """The credential name an overwrite of `profile` is about to orphan, or `""`.

    `token_cache_name` is derived from account + tenant, so replacing a profile
    with a different account or tenant leaves the old pair of keychain entries
    with nothing naming them: invisible, and un-removable by any later `fs`
    command. It is only ours to remove when no surviving profile shares it.
    Read it before the overwrite; purge it after the save succeeds.
    """
    previous = store.profiles.get(profile.name)
    if previous is None or previous.token_cache_name == profile.token_cache_name:
        return ""
    shared = any(
        other.token_cache_name == previous.token_cache_name
        for name, other in store.profiles.items()
        if name != profile.name
    )
    return "" if shared else previous.token_cache_name


def is_tenant_id(value: str) -> bool:
    """Whether `value` is a tenant id: a GUID that is not the nil GUID."""
    cleaned = same_tenant(value)
    return bool(_TENANT_RE.fullmatch(cleaned)) and cleaned != _NIL_TENANT


def _as_mapping(value: Any, field_name: str) -> dict[str, Any]:
    """A YAML mapping field, or a `ProfileError` naming it. `null` means empty."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProfileError(
            f"{field_name} must be a mapping, got {type(value).__name__}",
            field_name=field_name,
            safe="the field is not a mapping",
        )
    return {str(key): item for key, item in value.items()}


def _read_accent(value: Any) -> str:
    """A stored `accent_color`, with no colour and the retired default as teal.

    Any other value is the person's own choice and is returned as it is, so
    validation still refuses one that is not `#RRGGBB`.
    """
    accent = str(value or "")
    if not accent or accent.lower() == RETIRED_DEFAULT_ACCENT.lower():
        return DEFAULT_ACCENT
    return accent


def _as_str_mapping(value: Any, field_name: str) -> dict[str, str]:
    """As `_as_mapping`, with every value rendered as a string."""
    return {key: str(item) for key, item in _as_mapping(value, field_name).items()}


def parse_workspace_pairs(pairs: list[str] | None) -> dict[str, str]:
    """Turn repeated `name=id` arguments into a `workspace_map`."""
    mapping: dict[str, str] = {}
    for pair in pairs or []:
        name, _, workspace_id = pair.partition("=")
        if not name.strip() or not workspace_id.strip():
            raise ProfileError(
                f"invalid workspace {pair!r}: expected name=id",
                field_name="workspace_map",
                safe="a workspace is not written as name=id",
            )
        mapping[name.strip()] = workspace_id.strip()
    return mapping


@dataclass
class Profile:
    """A client profile. Field names are the locked ADR 0001 §8 schema.

    `watch` is the one addition to it, mandated by ADR 0002 §4. It is additive
    and optional, so `SCHEMA_VERSION` stays where it is: a profile written
    before this field existed loads unchanged and means "no watch set chosen".
    """

    name: str
    tenant_id: str
    client_id: str
    auth_flow: str = "device-code"
    token_cache_name: str = ""
    microsoft_account: str = ""
    workspace_map: dict[str, str] = field(default_factory=dict)
    #: Which workspaces `fs radar` checks (ADR 0002 §4). Same `name -> id` shape
    #: as `workspace_map`, and deliberately so: the board opens its skeleton from
    #: local config before any tenant is asked, and a bare list of ids would draw
    #: a tree of thirty-two hex characters until the first read landed. An empty
    #: map is not "watch nothing" — it is "no watch set was ever chosen", and the
    #: board falls back to every linked workspace, which is what every profile
    #: written before this field existed means.
    #:
    #: Nothing else reads it. An agent and every print command keep the whole
    #: estate: a watch set is an attention filter, not a permission.
    watch: dict[str, str] = field(default_factory=dict)
    param_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    read_only: bool = True
    accent_color: str = DEFAULT_ACCENT
    #: The per-workspace write switch (ADR 0004 §5, #145). Same `name -> id`
    #: shape as `watch`. A workspace is open for writes only while its linked
    #: name maps to the same id here and in `workspace_map`, so a relink to
    #: another workspace turns the switch off. Empty is every workspace
    #: read-only, which is what every profile written before this field means.
    writes: dict[str, str] = field(default_factory=dict)
    #: `workspace id -> dev | test | prod`. Keyed by id like `writes` is
    #: bound to one: a relink to another workspace drops the mark, and an
    #: unmarked workspace is `prod`.
    stage: dict[str, str] = field(default_factory=dict)
    #: The client's time zone, an IANA name (#78): `fs schedule` shows and
    #: sets clock times in it. Additive and optional like `watch`: empty is
    #: `UTC`, and a profile written before this field loads unchanged.
    time_zone: str = ""
    #: The deploy envs (#81, #113 §2): `env -> workspace id`. The env names
    #: are the keys of `parameter.yml`. Keyed to the id like `writes` and
    #: `stage`: a relink to another workspace drops the env. Empty is no
    #: deploy env set.
    deploy: dict[str, str] = field(default_factory=dict)
    #: The write opt-in of the client (#145): the tenant id it was given for,
    #: by `fs clients edit <client> --allow-writes <tenant-id>`. Writes are
    #: allowed only while it is the profile's `tenant_id`, so a profile edited
    #: to another tenant takes no write until it opts in again. Empty is no
    #: opt-in: every profile written before this field takes no write.
    writes_allowed_tenant: str = ""

    @property
    def writes_allowed(self) -> bool:
        """Whether the client opted in to writes, for the tenant it is on."""
        allowed = same_tenant(self.writes_allowed_tenant)
        return bool(allowed) and allowed == same_tenant(self.tenant_id)

    def deploy_target(self, env: str) -> tuple[str, str]:
        """`(linked name, workspace id)` of a deploy env.

        A `ProfileError` for an env that is not set, for a workspace that is
        no longer linked, and for an env named `dev`, `test` or `prod` whose
        workspace is marked another stage.
        """
        linked = self.deploy.get(env)
        if linked is None:
            known = ", ".join(sorted(self.deploy)) or "none"
            raise ProfileError(
                f"{self.name!r} has no deploy env {env!r} (set: {known}) — add it "
                f"with `fs clients edit {self.name} --deploy-env {env}=<workspace>`."
            )
        names = sorted(n for n, ws in self.workspace_map.items() if ws == linked)
        if not names:
            raise ProfileError(
                f"deploy env {env!r} of {self.name!r} points at a workspace that is "
                f"no longer linked — set it again with `fs clients edit {self.name} "
                f"--deploy-env {env}=<workspace>`."
            )
        name = names[0]
        if env in STAGES and self.stage_of(name) != env:
            raise ProfileError(
                f"deploy env {env!r} of {self.name!r} is {name!r}, which is marked "
                f"{self.stage_of(name)} — mark it with `fs clients edit {self.name} "
                f"--stage {name}={env}`, or name another workspace."
            )
        return name, linked

    @property
    def zone(self) -> str:
        """The time zone `fs schedule` uses: `time_zone`, or `UTC`."""
        return self.time_zone or DEFAULT_TIME_ZONE

    def stage_of(self, workspace: str) -> str:
        """The stage of a linked workspace, by linked name. Unmarked is `prod`."""
        linked = self.workspace_map.get(workspace)
        return self.stage.get(linked, STAGE_PROD) if linked else STAGE_PROD

    def writes_on(self, workspace: str) -> bool:
        """Whether the write switch of a linked workspace is on."""
        linked = self.workspace_map.get(workspace)
        return linked is not None and self.writes.get(workspace) == linked

    def __post_init__(self) -> None:
        self.token_cache_name = derive_token_cache_name(
            self.microsoft_account, self.tenant_id
        )

    def same_identity(self, other: Profile) -> bool:
        """Whether `other` signs in as this profile does: same tenant, same
        account."""
        return same_tenant(self.tenant_id) == same_tenant(other.tenant_id) and (
            self.microsoft_account.strip().lower()
            == other.microsoft_account.strip().lower()
        )

    # -- validation -----------------------------------------------------

    def validate(self) -> None:
        if not _NAME_RE.match(self.name or ""):
            raise ProfileError(
                f"invalid profile name {self.name!r}: use lowercase letters, "
                "digits, '-' or '_', starting with a letter or digit",
                field_name="name",
                safe="the profile name is not a valid identifier",
            )
        if not is_tenant_id(self.tenant_id):
            raise ProfileError(
                f"profile {self.name!r}: the tenant id is not a GUID "
                "(8-4-4-4-12 hex digits). Remove the profile from profiles.yml "
                "and run `fs connect` again.",
                field_name="tenant_id",
                safe="the tenant id is not a GUID: remove the profile from "
                "profiles.yml and run `fs connect` again",
            )
        if self.auth_flow not in AUTH_FLOWS:
            raise ProfileError(
                f"invalid auth_flow {self.auth_flow!r}: expected one of "
                f"{', '.join(AUTH_FLOWS)}",
                field_name="auth_flow",
                safe=f"auth_flow is not one of {', '.join(AUTH_FLOWS)}",
            )
        if not _HEX_COLOR_RE.match(self.accent_color or ""):
            raise ProfileError(
                f"invalid accent_color {self.accent_color!r}: expected #RRGGBB",
                field_name="accent_color",
                safe="accent_color is not a #RRGGBB colour",
            )
        if not isinstance(self.read_only, bool):
            raise ProfileError(
                "read_only must be a boolean",
                field_name="read_only",
                safe="read_only is not a boolean",
            )
        for workspace_id, stage in self.stage.items():
            if stage not in STAGES:
                raise ProfileError(
                    f"invalid stage {stage!r} for {workspace_id!r}: expected one of "
                    f"{', '.join(STAGES)}",
                    field_name="stage",
                    safe=f"a stage is not one of {', '.join(STAGES)}",
                )
        if self.time_zone and not is_time_zone(self.time_zone):
            raise ProfileError(
                f"invalid time_zone {self.time_zone!r}: expected an IANA name "
                "like America/New_York",
                field_name="time_zone",
                safe="time_zone is not an IANA time zone name",
            )
        for env in self.deploy:
            if not ENV_NAME_RE.match(env):
                raise ProfileError(
                    f"invalid deploy env {env!r}: use lowercase letters, digits, "
                    "'-' or '_'",
                    field_name="deploy",
                    safe="a deploy env is not a valid name",
                )
        expected = derive_token_cache_name(self.microsoft_account, self.tenant_id)
        if self.token_cache_name != expected:
            raise ProfileError(
                f"profile {self.name!r} is corrupt: token_cache_name does not "
                "match its microsoft_account + tenant_id",
                field_name="token_cache_name",
                safe="the profile is corrupt: token_cache_name does not match "
                "microsoft_account + tenant_id",
            )

    # -- serialization --------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        # `time_zone` is written only once set, so a profile with none saves
        # as it did before the field existed.
        zone = {"time_zone": self.time_zone} if self.time_zone else {}
        return {
            "name": self.name,
            "tenant_id": self.tenant_id,
            "client_id": self.client_id,
            "auth_flow": self.auth_flow,
            "token_cache_name": self.token_cache_name,
            "microsoft_account": self.microsoft_account,
            "workspace_map": dict(self.workspace_map),
            "watch": dict(self.watch),
            "param_profiles": dict(self.param_profiles),
            "read_only": self.read_only,
            "accent_color": self.accent_color,
            "writes": dict(self.writes),
            "stage": dict(self.stage),
            "deploy": dict(self.deploy),
            "writes_allowed_tenant": self.writes_allowed_tenant,
            **zone,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Profile:
        if not isinstance(data, dict):
            raise ProfileError(
                "a profile entry must be a mapping",
                field_name="profiles",
                safe="a profile entry is not a mapping",
            )
        name = str(data.get("name", ""))

        # The write gate is the one field a coercion bug could silently flip
        # open: `null`, `0` and `[]` all fall to `False` under `bool()`. Only a
        # real YAML boolean counts; anything else is a hand edit, so it is
        # corrupt rather than "not read-only".
        read_only = data.get("read_only", True)
        if not isinstance(read_only, bool):
            raise ProfileError(
                f"profile {name!r} is corrupt: read_only must be true or false, "
                f"got {read_only!r}",
                field_name="read_only",
                safe="read_only is not true or false",
            )
        # The write opt-in: a tenant id, or nothing. Any other value is a hand
        # edit, so it is corrupt rather than read as some string.
        opted = data.get("writes_allowed_tenant")
        if opted is not None and not isinstance(opted, str):
            raise ProfileError(
                f"profile {name!r} is corrupt: writes_allowed_tenant must be a "
                "tenant id",
                field_name="writes_allowed_tenant",
                safe="writes_allowed_tenant is not a tenant id",
            )

        profile = cls(
            name=name,
            tenant_id=str(data.get("tenant_id", "")),
            client_id=str(data.get("client_id", "")),
            auth_flow=str(data.get("auth_flow", "device-code")),
            microsoft_account=str(data.get("microsoft_account", "")),
            workspace_map=_as_str_mapping(data.get("workspace_map"), "workspace_map"),
            # Absent, `null` and `{}` all mean the same thing here — no watch set
            # was chosen — so a profile written before this field existed loads
            # without a migration and keeps behaving exactly as it did.
            watch=_as_str_mapping(data.get("watch"), "watch"),
            param_profiles=_as_mapping(data.get("param_profiles"), "param_profiles"),
            read_only=read_only,
            accent_color=_read_accent(data.get("accent_color")),
            writes=_as_str_mapping(data.get("writes"), "writes"),
            stage=_as_str_mapping(data.get("stage"), "stage"),
            time_zone=str(data.get("time_zone") or ""),
            deploy=_as_str_mapping(data.get("deploy"), "deploy"),
            writes_allowed_tenant=opted or "",
        )

        # `__post_init__` re-derives the field. A written profile always carries
        # it, so a missing, empty, non-string or disagreeing value all mean the
        # same thing: the file was hand-edited, which ADR §8 calls corrupt.
        stored = data.get("token_cache_name")
        if (
            not isinstance(stored, str)
            or not stored.strip()
            or stored != profile.token_cache_name
        ):
            raise ProfileError(
                f"profile {profile.name!r} is corrupt: token_cache_name does "
                "not match its microsoft_account + tenant_id",
                field_name="token_cache_name",
                safe="the profile is corrupt: token_cache_name does not match "
                "microsoft_account + tenant_id",
            )
        profile.validate()
        return profile


def _minutes(value: Any, path: Path) -> int | None:
    """`radar_interval` as whole minutes, one or more, or `None` when unset."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProfileError(
            f"{path}: radar_interval must be a whole number of minutes, 1 or more",
            field_name="radar_interval",
            safe="radar_interval is not a whole number of minutes",
        )
    return value


@dataclass
class ProfileStore:
    """The whole `profiles.yml` document."""

    profiles: dict[str, Profile] = field(default_factory=dict)
    active: str | None = None
    repo_map: dict[str, str] = field(default_factory=dict)
    #: Radar's one check speed, in minutes (ADR 0004 §6). Top-level, like
    #: `repo_map`: it belongs to the operator, not to a client. `None` is the
    #: default speed.
    radar_interval: int | None = None
    #: The `pill:` key as the file holds it, so a save writes it back as it
    #: was. `None` is no key. Read `pill_shape` for the shape to draw.
    pill: Any = None
    #: The file as this store read it (`load`), the base of a save. `None`
    #: for a store built in code: its save writes it as the whole file.
    _loaded: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    @property
    def pill_shape(self) -> str:
        """`rounded` or `square`. Anything else in the file is the default:
        a look setting never stops a command."""
        return PILL_ROUNDED if self.pill is None or self.pill_unknown else self.pill

    @property
    def pill_unknown(self) -> bool:
        """Whether the file holds a `pill:` value that is not a shape.
        `fs selftest` says so."""
        return self.pill is not None and not (
            isinstance(self.pill, str) and self.pill in PILLS
        )

    # -- persistence ----------------------------------------------------

    @classmethod
    def load(cls) -> ProfileStore:
        """The file, with what it held kept as the base of a later save."""
        store = cls._read()
        store._loaded = store._snapshot()
        return store

    @classmethod
    def _read(cls) -> ProfileStore:
        path = profiles_path()
        if not path.exists():
            return cls()

        # Everything below is a hand-editable file, so every parse failure is a
        # `ProfileError` the CLI can render as a clean exit 2 — never a
        # traceback with a bare `ValueError` in it.
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ProfileError(
                f"{path} could not be read: {exc.strerror}",
                safe="the config file could not be read",
            ) from None
        except UnicodeDecodeError:
            # A config that is not UTF-8 is a corrupt config, not a crash. The
            # decoder's message quotes the offending bytes, so it is dropped.
            raise ProfileError(
                f"{path} is not valid UTF-8",
                safe="the config file is not valid UTF-8",
            ) from None
        try:
            raw = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            raise ProfileError(
                f"{path} is not valid YAML", safe="the config file is not valid YAML"
            ) from None
        if not isinstance(raw, dict):
            raise ProfileError(
                f"{path} is not a mapping", safe="the config file is not a mapping"
            )

        raw_version = raw.get("version", SCHEMA_VERSION)
        if isinstance(raw_version, bool) or not isinstance(raw_version, (int, str)):
            raise ProfileError(
                f"{path} has a non-numeric schema version",
                field_name="version",
                safe="the schema version is not a number",
            )
        try:
            version = int(raw_version)
        except ValueError:
            raise ProfileError(
                f"{path} has a non-numeric schema version {raw_version!r}",
                field_name="version",
                safe="the schema version is not a number",
            ) from None
        if version > SCHEMA_VERSION:
            raise ProfileError(
                f"{path} was written by a newer FabricSensei (schema v{version})",
                field_name="version",
                safe=f"the config was written by a newer FabricSensei "
                f"(schema v{version})",
            )

        entries = _as_mapping(raw.get("profiles"), "profiles")
        profiles: dict[str, Profile] = {}
        for name, entry in entries.items():
            if entry is not None and not isinstance(entry, dict):
                raise ProfileError(
                    f"profile {name!r} is not a mapping",
                    field_name="profiles",
                    safe="a profile entry is not a mapping",
                )
            profiles[name] = Profile.from_dict({**(entry or {}), "name": name})

        active = raw.get("active")
        if active is not None and str(active) not in profiles:
            active = None
        repo_map = {
            str(Path(p).expanduser()): str(name)
            for p, name in _as_mapping(raw.get("repo_map"), "repo_map").items()
            if str(name) in profiles
        }
        return cls(
            profiles=profiles,
            active=active,
            repo_map=repo_map,
            radar_interval=_minutes(raw.get("radar_interval"), path),
            pill=raw.get("pill"),
        )

    def _snapshot(self) -> dict[str, Any]:
        """What this store holds, as plain values: the base a save merges
        onto the file as it is then."""
        return copy.deepcopy(
            {
                "profiles": {n: p.to_dict() for n, p in self.profiles.items()},
                "active": self.active,
                "repo_map": dict(self.repo_map),
                "radar_interval": self.radar_interval,
                "pill": self.pill,
            }
        )

    def _onto(self, disk: ProfileStore) -> ProfileStore:
        """This store's changes, put onto `disk`, the file read again under
        the lock (#145, Codex round 2, F2).

        A profile this store did not change is taken from the file as it is
        now: another command's change to it stays. A profile this store
        changed must be in the file as this store read it, or as this store
        would write it: else another command changed it meanwhile, and the
        save is refused (`ProfileConflict`), so no stale copy ever writes a
        revoked opt-in or switch back. A store that was never read from the
        file (built in code) is the whole file."""
        if self._loaded is None:
            return self
        base = self._loaded
        profiles: dict[str, Profile] = {}
        for name in sorted({*base["profiles"], *self.profiles, *disk.profiles}):
            was = base["profiles"].get(name)
            mine = self.profiles.get(name)
            theirs = disk.profiles.get(name)
            mine_dict = mine.to_dict() if mine is not None else None
            if mine_dict == was:
                if theirs is not None:
                    profiles[name] = theirs
                continue
            theirs_dict = theirs.to_dict() if theirs is not None else None
            if theirs_dict not in (was, mine_dict):
                raise ProfileConflict(name)
            if mine is not None:
                profiles[name] = mine

        def pick(key: str) -> Any:
            mine_value = getattr(self, key)
            return mine_value if mine_value != base[key] else getattr(disk, key)

        repo_map: dict[str, str] = {}
        for path in sorted({*base["repo_map"], *self.repo_map, *disk.repo_map}):
            mine_name = self.repo_map.get(path)
            chosen = (
                mine_name
                if mine_name != base["repo_map"].get(path)
                else disk.repo_map.get(path)
            )
            if chosen is not None and chosen in profiles:
                repo_map[path] = chosen
        active = pick("active")
        return ProfileStore(
            profiles=profiles,
            active=active if active in profiles else None,
            repo_map=repo_map,
            radar_interval=pick("radar_interval"),
            pill=pick("pill"),
        )

    @contextmanager
    def commit(self) -> Iterator[tuple[ProfileStore, ProfileStore]]:
        """One save, as one transaction under the lock of `profiles.yml`:
        the file is read again, this store's changes are put onto it
        (`_onto`), the caller sees `(the file as it is, what will be
        written)`, and the file is written only when the caller's block ends
        with no error. This store then holds what the file holds."""
        with profiles_lock():
            disk = ProfileStore.load()
            merged = self._onto(disk)
            yield disk, merged
            merged._write()
        self.profiles = merged.profiles
        self.active = merged.active
        self.repo_map = merged.repo_map
        self.radar_interval = merged.radar_interval
        self.pill = merged.pill
        self._loaded = merged._snapshot()

    def save(self) -> Path:
        """Write `profiles.yml`, under its lock, onto the file as it is now
        (`commit`). Every writer of the file goes through here."""
        with self.commit():
            pass
        return profiles_path()

    def _write(self) -> Path:
        """The file itself: a temporary file with its mode set, then one
        atomic replace. Nothing that can fail comes after the replace."""
        ensure_config_dir()
        path = profiles_path()
        document = {
            "version": SCHEMA_VERSION,
            "active": self.active,
            "repo_map": dict(sorted(self.repo_map.items())),
            **(
                {"radar_interval": self.radar_interval}
                if self.radar_interval is not None
                else {}
            ),
            **({"pill": self.pill} if self.pill is not None else {}),
            "profiles": {
                name: self.profiles[name].to_dict() for name in sorted(self.profiles)
            },
        }
        tmp = path.with_suffix(".yml.tmp")
        text = yaml.safe_dump(document, sort_keys=False, default_flow_style=False)
        # Made owner-only at create, never after: a leftover temp file of a
        # run that stopped is removed first, so no old mode is kept.
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        # The mode first (Codex round 2, F3): a chmod after the replace could
        # fail with the change already in place.
        owner_only(tmp, 0o600)
        tmp.replace(path)
        return path

    # -- mutation -------------------------------------------------------

    def add(self, profile: Profile, *, overwrite: bool = False) -> None:
        profile.validate()
        previous = self.profiles.get(profile.name)
        if previous is not None and not overwrite:
            raise ProfileError(f"profile {profile.name!r} already exists")
        if previous is None:
            check_new_name(profile.name)
        elif not previous.same_identity(profile):
            # Another tenant or account under the old name: a folder linked
            # to the old client is not this client's folder. A `--repo` on
            # the same command links again after this.
            for mapped, name in list(self.repo_map.items()):
                if name == profile.name:
                    del self.repo_map[mapped]
        self.profiles[profile.name] = profile
        if self.active is None:
            self.active = profile.name

    def get(self, name: str) -> Profile:
        try:
            return self.profiles[name]
        except KeyError:
            raise ProfileError(f"no profile named {name!r}") from None

    def use(self, name: str) -> Profile:
        profile = self.get(name)
        self.active = name
        return profile

    def link_repo(self, path: Path | str, name: str) -> Path:
        """Map a local repo directory to a profile (ADR §14 step 4)."""
        self.get(name)
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise ProfileError(f"{resolved} is not a directory")
        if sys.platform == "win32":
            # A path on Windows has no case: a link in other case replaces
            # the old key, so no old key can shadow the new one on a read.
            key = ntpath.normcase(str(resolved)).rstrip("\\")
            for mapped in list(self.repo_map):
                if ntpath.normcase(mapped).rstrip("\\") == key:
                    del self.repo_map[mapped]
        elif sys.platform == "darwin":
            # The same rule on a case-insensitive Mac disk: the same folder
            # in other case is one key, not two.
            for mapped in list(self.repo_map):
                if mapped != str(resolved) and _under(resolved, Path(mapped)) and (
                    len(Path(mapped).parts) == len(resolved.parts)
                ):
                    del self.repo_map[mapped]
        self.repo_map[str(resolved)] = name
        return resolved

    # -- resolution -----------------------------------------------------

    def profile_for_path(self, path: Path | str) -> Profile | None:
        """Longest mapped ancestor of `path` wins. On Windows the case of a
        path is not counted; on macOS and Linux it is."""
        try:
            target = Path(path).expanduser().resolve()
        except OSError:  # pragma: no cover - unreadable cwd
            return None
        if sys.platform == "win32":
            return self._profile_for_windows_path(target)
        best: tuple[int, str] | None = None
        for mapped, name in self.repo_map.items():
            mapped_path = Path(mapped)
            if _under(target, mapped_path):
                depth = len(mapped_path.parts)
                if best is None or depth > best[0]:
                    best = (depth, name)
        if best is None:
            return None
        return self.profiles.get(best[1])

    def _profile_for_windows_path(self, target: Path) -> Profile | None:
        """`profile_for_path` on Windows: a path there has no case, so each
        path is compared as `ntpath.normcase` gives it (lower case, `\\`)."""
        key = ntpath.normcase(str(target))
        best: tuple[int, str] | None = None
        for mapped, name in self.repo_map.items():
            mapped_key = ntpath.normcase(mapped).rstrip("\\")
            if key == mapped_key or key.startswith(mapped_key + "\\"):
                depth = len(Path(mapped).parts)
                if best is None or depth > best[0]:
                    best = (depth, name)
        if best is None:
            return None
        return self.profiles.get(best[1])

    def resolve(
        self, *, explicit: str | None = None, cwd: Path | str | None = None
    ) -> tuple[Profile | None, str]:
        """Resolve the active profile and say where the answer came from.

        Order: explicit `--profile` → `FS_PROFILE` → mapped repo directory →
        the profile last chosen with `fs clients use`.
        """
        if explicit:
            return self.get(explicit), "flag"
        from_env = os.environ.get(PROFILE_ENV)
        if from_env:
            return self.get(from_env), "env"
        by_path = self.profile_for_path(cwd or Path.cwd())
        if by_path is not None:
            return by_path, "repo"
        if self.active:
            return self.profiles.get(self.active), "active"
        return None, "none"
