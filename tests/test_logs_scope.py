"""`fs logs` reads one client's tenant, or every client by name only.

A client name reused for another tenant shows only the rows of the tenant it
is on now: in the journal query, `--json`, `--export` and the Logs screen. With
no client resolved, plain `fs logs`, its `--export` and the bare screen exit 2
and ask for a client or `--all`.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import settle
from fabricsensei import cli
from fabricsensei.cli import app
from fabricsensei.cli.screens import host, logs
from fabricsensei.core import activity, radar
from fabricsensei.core.profiles import ProfileStore

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
NOW = datetime.now(UTC)
TENANT = "11111111-2222-3333-4444-555555555555"
OLD_TENANT = "22222222-3333-4444-5555-666666666666"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"


def row(tenant: str, model: str, days: float = 1.0) -> activity.Event:
    return activity.Event(
        profile="acme",
        tenant_id=tenant,
        workspace_id=PROD_WS,
        action=activity.ACTION_REFRESH,
        source=activity.SOURCE_EXTERNAL,
        when=NOW - timedelta(days=days),
        model=model,
        item_id=f"dddddddd-0000-0000-0000-00000000000{len(model) % 10}",
        detail={"basis": activity.BASIS_REFRESH_HISTORY, "result": "ok"},
    )


@pytest.fixture
def two_tenants(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`acme` on its tenant now, with rows of an old tenant under the name."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(config_home)
    activity.ingest_external([row(TENANT, "Current"), row(OLD_TENANT, "Old", days=2.0)])
    return config_home


def no_active() -> None:
    store = ProfileStore.load()
    store.active = None
    store.save()


def models(events: list) -> set[str]:
    return {e["model"] if isinstance(e, dict) else e.model for e in events}


def test_the_query_keeps_to_the_tenant(two_tenants: Path) -> None:
    assert models(activity.query(profile="acme")) == {"Current", "Old"}
    assert models(activity.query(profile="acme", tenant_id=TENANT)) == {"Current"}
    assert models(activity.query(profile="acme", tenant_id=TENANT.upper())) == {
        "Current"
    }


def test_json_and_export_show_only_the_current_tenant(
    two_tenants: Path, tmp_path: Path
) -> None:
    for args in (["--json", "logs", "acme"], ["--json", "logs"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert models(json.loads(result.stdout)["events"]) == {"Current"}, args
    target = tmp_path / "out.json"
    result = runner.invoke(app, ["--json", "logs", "acme", "--export", str(target)])
    assert result.exit_code == 0, result.output
    assert "Old" not in target.read_text(encoding="utf-8")
    assert "Current" in target.read_text(encoding="utf-8")
    # `--all` is the fleet, by name: every stored row.
    every = runner.invoke(app, ["--json", "logs", "--all"])
    assert models(json.loads(every.stdout)["events"]) == {"Current", "Old"}


def test_the_screen_shows_only_the_current_tenant(two_tenants: Path) -> None:
    profiles = list(ProfileStore.load().profiles.values())
    assert {r.event.model for r in logs.load(profiles, NOW)} == {"Current"}


@pytest.mark.parametrize(
    "args",
    [["--json", "logs"], ["logs"], ["logs", "--failed"]],
)
def test_no_client_and_no_all_exits_2(two_tenants: Path, args: list[str]) -> None:
    no_active()
    result = runner.invoke(app, args)
    assert result.exit_code == 2, result.output
    assert "name a client or pass --all" in result.output
    if args[0] == "--json":
        body = json.loads(result.stdout)
        assert "events" not in body
        assert "name a client or pass --all" in body["error"]


def test_export_with_no_client_writes_no_file(
    two_tenants: Path, tmp_path: Path
) -> None:
    no_active()
    target = tmp_path / "out.json"
    result = runner.invoke(app, ["logs", "--export", str(target)])
    assert result.exit_code == 2
    assert not target.exists()


def test_the_bare_screen_with_no_client_exits_2(
    two_tenants: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(host, "terminal", lambda: True)
    monkeypatch.setattr(cli, "open_screen", opened.append)
    no_active()
    result = runner.invoke(app, ["logs"])
    assert result.exit_code == 2
    assert "name a client or pass --all" in result.output
    assert opened == []
    # With a client resolved the screen opens.
    monkeypatch.setenv("FS_PROFILE", "acme")
    assert runner.invoke(app, ["logs"]).exit_code == 0
    assert opened == ["logs"]


async def test_the_screen_opens_on_the_resolved_client(two_tenants: Path) -> None:
    profiles = list(ProfileStore.load().profiles.values())
    names = [p.name for p in profiles]
    screen_app = host.ScreenApp(lambda: logs.LogsScreen(profiles, start="beta"))
    async with screen_app.run_test(size=(160, 44)) as pilot:
        await settle(pilot)
        assert pilot.app.screen.scope == (names.index("beta"), None)
    fleet = host.ScreenApp(lambda: logs.LogsScreen(profiles, start=None))
    async with fleet.run_test(size=(160, 44)) as pilot:
        await settle(pilot)
        assert pilot.app.screen.scope == radar.ALL


def test_blip_reads_the_journal_of_the_current_tenant_only(two_tenants: Path) -> None:
    from fabricsensei.cli import status

    for tenant, model in ((TENANT, "Kept"), (OLD_TENANT, "Gone")):
        event = row(tenant, model)
        activity.record(
            activity.Event(
                profile="acme",
                tenant_id=tenant,
                workspace_id=PROD_WS,
                action=activity.ACTION_PUBLISH,
                when=event.when,
                model=model,
                item_id=event.item_id,
                who="operator@example.invalid",
            )
        )
    index, _ = status._journal_index({"acme": TENANT})
    seen = {e.model for rows in index.values() for e in rows}
    assert seen == {"Kept"}
