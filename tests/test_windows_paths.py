"""The three spots that differ on Windows: the repo map, the link check of a
local deploy, and the file mode of `fs repo init`.

Each test runs here with `sys.platform` patched to `win32`, or with
`os.O_NOFOLLOW` removed, as on Windows.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from fabricsensei.core import repokit
from fabricsensei.core.deploy import local
from fabricsensei.core.profiles import Profile, ProfileStore

TENANT = "11111111-2222-3333-4444-555555555555"

#: A path on Windows itself has no case and no POSIX mode bits.
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX paths and modes")


def link(at: Path, to: Path) -> None:
    """A symlink, or a skip where this account may not make one."""
    try:
        at.symlink_to(to)
    except OSError:
        pytest.skip("this account cannot make a symlink")


def store_with(repo_map: dict[str, str]) -> ProfileStore:
    store = ProfileStore()
    for name in sorted(set(repo_map.values())):
        store.add(
            Profile(
                name=name,
                tenant_id=TENANT,
                client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                microsoft_account="operator@example.invalid",
            )
        )
    store.repo_map = dict(repo_map)
    return store


# -- the repo map ------------------------------------------------------------


def test_on_windows_the_repo_map_does_not_count_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path.resolve()
    (base / "repo" / "sub").mkdir(parents=True)
    store = store_with({str(base / "REPO"): "acme"})
    monkeypatch.setattr(sys, "platform", "win32")
    found = store.profile_for_path(base / "repo" / "sub")
    assert found is not None and found.name == "acme"
    assert store.profile_for_path(base / "repo").name == "acme"  # type: ignore[union-attr]


@POSIX_ONLY
def test_on_macos_and_linux_the_repo_map_counts_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path.resolve()
    (base / "repo" / "sub").mkdir(parents=True)
    store = store_with({str(base / "REPO"): "acme"})
    monkeypatch.setattr(sys, "platform", "linux")
    assert store.profile_for_path(base / "repo" / "sub") is None
    # macOS: the other case is the same folder only when the disk says so.
    one_folder = (base / "REPO").exists()
    monkeypatch.setattr(sys, "platform", "darwin")
    found = store.profile_for_path(base / "repo" / "sub")
    assert (found is not None) is one_folder
    store.repo_map = {str(base / "repo"): "acme"}
    assert store.profile_for_path(base / "repo" / "sub").name == "acme"  # type: ignore[union-attr]


def test_on_windows_a_mapped_path_is_no_prefix_of_a_longer_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path.resolve()
    (base / "repo2").mkdir()
    store = store_with({str(base / "Repo"): "acme"})
    monkeypatch.setattr(sys, "platform", "win32")
    assert store.profile_for_path(base / "repo2") is None


def test_on_windows_the_longest_mapped_path_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path.resolve()
    (base / "outer" / "inner" / "deep").mkdir(parents=True)
    store = store_with(
        {str(base / "OUTER"): "acme", str(base / "Outer" / "INNER"): "beta"}
    )
    monkeypatch.setattr(sys, "platform", "win32")
    found = store.profile_for_path(base / "outer" / "inner" / "deep")
    assert found is not None and found.name == "beta"
    assert store.profile_for_path(base / "outer").name == "acme"  # type: ignore[union-attr]


def test_on_windows_a_relink_in_other_case_leaves_one_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path.resolve()
    (base / "repo").mkdir()
    store = store_with({str(base / "REPO"): "acme", str(base / "other"): "beta"})
    monkeypatch.setattr(sys, "platform", "win32")
    store.link_repo(base / "repo", "beta")
    new_key = str((base / "repo").resolve())
    assert store.repo_map == {new_key: "beta", str(base / "other"): "beta"}
    assert store.profile_for_path(base / "repo").name == "beta"  # type: ignore[union-attr]


# -- the link check of a local deploy ----------------------------------------


def no_nofollow(monkeypatch: pytest.MonkeyPatch) -> None:
    if hasattr(os, "O_NOFOLLOW"):
        monkeypatch.delattr(os, "O_NOFOLLOW")
    monkeypatch.setattr(sys, "platform", "win32")


def test_with_no_nofollow_a_plain_file_is_read_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    part = tmp_path / "model.tmdl"
    part.write_bytes(b"line one\r\nline two\n")
    no_nofollow(monkeypatch)
    assert local._read_one(part) == (b"line one\r\nline two\n", "", "")


def test_with_no_nofollow_a_link_is_refused_before_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "secret.txt"
    target.write_bytes(b"not for the tenant")
    part = tmp_path / "model.tmdl"
    link(part, target)
    no_nofollow(monkeypatch)
    # The real path is the link itself: as if the link came after the
    # `realpath`. Only the check before the open stands in the way.
    monkeypatch.setattr(os.path, "realpath", os.fspath)
    opened: list[str] = []
    real_open = os.open

    def spy(path: str, flags: int, *rest: int) -> int:
        opened.append(path)
        return real_open(path, flags, *rest)

    monkeypatch.setattr(os, "open", spy)
    assert local._read_one(part) == (None, local.READ_FAILED, "could not be opened")
    assert opened == []


def test_with_no_nofollow_a_link_swapped_in_before_the_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    part = tmp_path / "model.tmdl"
    part.write_bytes(b"the model")
    other = tmp_path / "secret.txt"
    other.write_bytes(b"not for the tenant")
    swap = tmp_path / "swap"
    link(swap, other)
    no_nofollow(monkeypatch)
    real_open = os.open

    def swap_then_open(path: str, flags: int, *rest: int) -> int:
        os.replace(swap, path)
        return real_open(path, flags, *rest)

    monkeypatch.setattr(os, "open", swap_then_open)
    assert local._read_one(part) == (None, local.READ_FAILED, "could not be opened")


def test_with_no_nofollow_a_file_swapped_after_the_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    part = tmp_path / "model.tmdl"
    part.write_bytes(b"the model")
    other = tmp_path / "other.tmdl"
    other.write_bytes(b"another file")
    no_nofollow(monkeypatch)
    real_open = os.open

    def open_then_swap(path: str, flags: int, *rest: int) -> int:
        fd = real_open(path, flags, *rest)
        os.replace(other, path)
        return fd

    monkeypatch.setattr(os, "open", open_then_swap)
    assert local._read_one(part) == (None, local.READ_FAILED, "could not be opened")


# -- the file mode of `fs repo init` -----------------------------------------


def kit(root: Path, *paths: str, action: str = repokit.CREATE) -> repokit.KitPlan:
    rows = tuple(
        repokit.FileRow(path, action, "new", content=b"# kit\r\n") for path in paths
    )
    return repokit.KitPlan(
        root=root, options=repokit.Options(), git_repo=False, files=rows
    )


def test_repo_init_reads_no_umask_and_makes_a_new_file_with_0o666(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    there = root / "AGENTS.md"
    there.write_text("# Ours\n")
    there.chmod(0o640)
    real_umask = os.umask
    real_open = os.open
    opens: list[tuple[int, int]] = []

    def no_umask(mask: int) -> int:
        raise AssertionError("the umask is read")

    def spy(path: str, flags: int, mode: int = 0o777) -> int:
        opens.append((flags, mode))
        return real_open(path, flags, mode)

    old = real_umask(0o027)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "win32")
            patch.setattr(os, "umask", no_umask)
            patch.setattr(os, "open", spy)
            repokit.write_kit(kit(root, "AGENTS.md", action=repokit.OVERWRITE))
            repokit.write_kit(kit(root, "docs/NEW.md"))
    finally:
        real_umask(old)

    if os.name != "nt":  # Windows keeps no POSIX mode bits.
        assert stat.S_IMODE(there.stat().st_mode) == 0o640
        new_mode = stat.S_IMODE((root / "docs" / "NEW.md").stat().st_mode)
        assert new_mode == 0o666 & ~0o027
    assert (root / "docs" / "NEW.md").read_bytes() == b"# kit\r\n"
    wanted = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    # One temporary file each, and the name of the new file taken first.
    assert len(opens) == 3
    assert all(flags & wanted == wanted and mode == 0o666 for flags, mode in opens)
    assert not [p for p in root.rglob("*") if p.name.endswith(".fs-tmp")]


def test_repo_init_never_follows_a_link_at_the_temporary_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("left alone\n")
    names = iter(["taken", "free"])
    monkeypatch.setattr(repokit.secrets, "token_hex", lambda _n: next(names))
    link(root / ".AGENTS.md.taken.fs-tmp", outside)
    monkeypatch.setattr(sys, "platform", "win32")
    repokit.write_kit(kit(root, "AGENTS.md"))
    assert outside.read_text() == "left alone\n"
    assert (root / "AGENTS.md").read_bytes() == b"# kit\r\n"


def test_repo_init_never_replaces_a_new_file_that_came_after_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    plan = kit(root, "docs/NEW.md", "AGENTS.md")
    (root / "AGENTS.md").write_text("# Ours, made after the plan\n")
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(repokit.KitError) as raised:
        repokit.write_kit(plan)
    assert str(raised.value) == (
        "AGENTS.md could not be written (FileExistsError); "
        "written before it: docs/NEW.md"
    )
    assert (root / "AGENTS.md").read_text() == "# Ours, made after the plan\n"
    assert (root / "docs" / "NEW.md").read_bytes() == b"# kit\r\n"
    assert not [p for p in root.rglob("*") if p.name.endswith(".fs-tmp")]
