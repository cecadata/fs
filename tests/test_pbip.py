"""Local PBIP discovery — `.platform` wins, folders are the fallback."""

from __future__ import annotations

import json
from pathlib import Path

from fabricsensei.core import pbip


def platform_json(name: str, item_type: str = "Report") -> str:
    return json.dumps({"metadata": {"displayName": name, "type": item_type}})


def _item_folder(root: Path, folder: str, *, name: str, item_type: str = "Report"):
    target = root / folder
    target.mkdir(parents=True)
    (target / ".platform").write_text(platform_json(name, item_type), encoding="utf-8")


def found(root: Path) -> list[tuple[str, str, bool]]:
    return [(i.name, i.type, i.inferred) for i in pbip.discover(root).items]


def test_the_sample_project_yields_its_two_items(pbip_sample: Path) -> None:
    project = pbip.discover(pbip_sample)
    assert project.found
    assert [(item.name, item.type) for item in project.items] == [
        ("Sales Overview", "Report"),
        ("Sales", "SemanticModel"),
    ]
    assert not any(item.inferred for item in project.items)
    assert project.notes == ()


def test_platform_beats_the_folder_name_and_a_folder_is_the_fallback(tmp_path: Path):
    """A renamed folder does not change the publish name. That drift produces a
    duplicate item on publish, so the audit compares the file's name."""
    renamed, model = tmp_path / "renamed", "SemanticModel"
    _item_folder(renamed, f"Renamed.{model}", name="Sales", item_type=model)
    assert found(renamed) == [("Sales", model, False)]
    # No `.platform`: inferred, not dropped. The name is trimmed, and the legacy
    # dataset suffix audits as a semantic model.
    for folder, item in {
        "Orphan.Report": ("Orphan", "Report", True),
        "Sales .Report": ("Sales", "Report", True),
        "Old.Dataset": ("Old", "SemanticModel", True),
    }.items():
        (tmp_path / folder / folder).mkdir(parents=True)
        assert found(tmp_path / folder) == [item], folder
    # A local duplicate is the finding; collapsing it here would hide it.
    twice = tmp_path / "twice"
    _item_folder(twice / "a", "Sales.Report", name="Sales")
    _item_folder(twice / "b", "Sales.Report", name="Sales")
    assert len(pbip.discover(twice).items) == 2
    # Noise directories are not walked.
    noisy = tmp_path / "noisy"
    _item_folder(noisy / ".git", "Ghost.Report", name="Ghost")
    _item_folder(noisy / "nested", "Real.Report", name="Real")
    assert [name for name, _, _ in found(noisy)] == ["Real"]


def test_a_malformed_project_is_noted_and_never_crashes(
    pbip_malformed: Path, tmp_path: Path
) -> None:
    """Three broken shapes, and the folder name still carries."""
    project = pbip.discover(pbip_malformed)
    assert project.found
    names = {(item.name, item.type, item.inferred) for item in project.items}
    broken = {("Broken", "Report", True), ("Nameless", "SemanticModel", True)}
    assert names >= {*broken, ("Orphan", "Report", True)}
    # The two files that exist and disagree with the schema are named; the
    # folder with no file at all is a fallback, not a failure.
    assert len(project.notes) == 2
    assert any("Broken.Report" in note for note in project.notes)
    assert any("Nameless.SemanticModel" in note for note in project.notes)
    # A note never quotes the file: it can hold a path or a connection string,
    # and a parser's own message routinely pastes the text it choked on.
    for note in project.notes:
        assert "{" not in note
        assert '"' not in note
    missing = pbip.discover(tmp_path / "nowhere")
    assert not missing.found
    assert missing.notes


def test_discovery_follows_no_symlink_it_was_not_given(tmp_path: Path) -> None:
    """A `.platform` that is a link reads whatever the link points at now, which
    is not the file the repo committed and not the name a publish would use."""
    outside = tmp_path / "outside"
    _item_folder(outside, "Ghost.Report", name="Ghost")
    injected = outside / "platform.json"
    injected.write_text(platform_json("Injected"), encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / "Sales.Report").mkdir(parents=True)
    (repo / "Sales.Report" / ".platform").symlink_to(injected)
    # A discovered directory link is not followed either: no `Ghost`.
    (repo / "nested").symlink_to(outside, target_is_directory=True)
    project = pbip.discover(repo)
    assert [(i.name, i.inferred) for i in project.items] == [("Sales", True)]
    assert any("symlink" in note for note in project.notes)
    # A link the operator named is followed, and the fact is still a finding: an
    # audit that silently reconciled another directory than the one on screen
    # would be worse than one that says so.
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    project = pbip.discover(link)
    assert [item.name for item in project.items] == ["Ghost"]
    assert any("symlink" in note for note in project.notes)
