"""The version of the `--json` contract (#104).

**One number for every object.** `SCHEMA_VERSION` is the `schema_version` of
every `--json` payload: each command's object, the exit-2 error envelope, the
bare `fs --json` list and `fs --json --agent-info`. `cli.render` writes it into
the object at the one place stdout JSON is written, so no command can forget
it and no command can set its own.

**The shapes are pinned.** One file per command under `tests/fixtures/schemas/`
holds the keys and the types its `--json` object has, on exit 0 and 1 and on
exit 2. `tests/test_agent_info.py` runs every `--json` line of `AGENTS.md` on
the fakes and checks the object against its pin. A shape that changes fails
there, and its pin has to change with it.

**A pin that changes is seen.** `SCHEMA_HASHES` records, for each version,
the hash of the pinned files. A test hashes them again: a pin that changed
without its row changing fails it, so a shape change never ships in silence.
"""

from __future__ import annotations

#: The `schema_version` of every `--json` object.
SCHEMA_VERSION = 1

#: The sha256 of the pinned schemas (`tests/fixtures/schemas/`), per version.
#: Until v1.0 ships, `SCHEMA_VERSION` stays 1 and the row of 1 is edited with
#: each pin change (decided for #104). From v1.0 on, a pin change is a bump
#: and a new row, and an old row is never edited.
#: The first PyPI upload defines contract 1: bump to 2 on any pin change after it.
SCHEMA_HASHES: dict[int, str] = {
    1: "8dc69ad12ecc71b30e483534dd58e7c4396bb752c2cf86cfa9d8ee2dd8b37ec0",
}
