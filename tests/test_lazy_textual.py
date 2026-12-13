"""A command that prints loads no Textual (#273).

Textual is the screens' library. Loaded on every command, it cost each
`fs --json` run of an agent the import of a screen it never opens. Each case
runs in a new interpreter: this one has Textual loaded by the screen tests.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

#: Runs `fs <args>` in-process with no terminal, then prints whether Textual
#: was imported, and the exit code.
PROBE = """
import json, sys
from typer.testing import CliRunner
from fabricsensei.cli import app
result = CliRunner().invoke(app, sys.argv[1:])
print(json.dumps({"exit": result.exit_code, "textual": "textual" in sys.modules}))
"""


def _probe(args: list[str], home: Path) -> dict[str, object]:
    done = subprocess.run(
        [sys.executable, "-c", PROBE, *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"FS_CONFIG_DIR": str(home), "PATH": "", "NO_COLOR": "1"},
        check=False,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_importing_the_cli_loads_no_textual(tmp_path: Path) -> None:
    code = "import sys, fabricsensei.cli; print('textual' in sys.modules)"
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        env={"FS_CONFIG_DIR": str(tmp_path), "PATH": ""},
        check=True,
    )
    assert done.stdout.strip() == "False"


@pytest.mark.parametrize(
    "args",
    [
        ["--json", "version"],
        ["--agent-info"],
        ["--json", "clients", "list"],
        ["--json", "logs"],
        ["--json", "blip", "nobody"],
    ],
    ids=lambda args: " ".join(args),
)
def test_a_command_that_prints_loads_no_textual(
    args: list[str], tmp_path: Path
) -> None:
    seen = _probe(args, tmp_path / "config")
    assert seen["textual"] is False, seen
