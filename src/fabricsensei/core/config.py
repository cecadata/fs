"""Config-directory resolution.

The config directory holds `profiles.yml` (non-secret config) and `fs.db`
(non-secret state). Secrets never live here — they live in the OS keychain.

`FS_CONFIG_DIR` overrides the default location. Tests set it to a temporary
directory so a test run can never read or write a real operator's config.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

CONFIG_DIR_ENV = "FS_CONFIG_DIR"
DEFAULT_CONFIG_DIR = Path("~/.config/fabricsensei")

PROFILES_FILENAME = "profiles.yml"
STATE_FILENAME = "fs.db"


def config_dir() -> Path:
    """Return the config directory, honouring the `FS_CONFIG_DIR` override."""
    override = os.environ.get(CONFIG_DIR_ENV)
    base = Path(override) if override else DEFAULT_CONFIG_DIR
    return base.expanduser()


def ensure_config_dir() -> Path:
    """Create the config directory, owner-only. A directory that is there
    with wider modes is narrowed to the owner."""
    path = config_dir()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner_only(path, 0o700)
    return path


def owner_only(path: Path, mode: int) -> None:
    """Give `path` exactly `mode` (owner bits only). A chmod that fails
    raises: a file of state that others can read is not left as it is.
    Windows keeps its own access lists: nothing to do there."""
    if sys.platform == "win32":
        return
    if stat.S_IMODE(path.stat().st_mode) != mode:
        os.chmod(path, mode)


def profiles_path() -> Path:
    """Path to `profiles.yml`."""
    return config_dir() / PROFILES_FILENAME


def state_path() -> Path:
    """Path to the SQLite state database."""
    return config_dir() / STATE_FILENAME
