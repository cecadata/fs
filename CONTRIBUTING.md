# Contributing to fs

Thank you for the help. `fs` is small on purpose, so read this page before you open a pull request.

## This repo is a mirror

`fs` is developed in a separate repo. This repo gets one commit for each release.

- Pull requests here are welcome. A maintainer applies yours in the dev repo, and it ships in the next release. Then your pull request here is closed.
- Nothing is ever merged on `main` here. `main` changes only by a release.
- Credit goes in the release notes, by your name or handle. Commits here carry no co-author lines.

## Before you start

- Open an issue first for anything larger than a typo. Say what you want to change and why. A pull request with no issue can wait.
- A bug report names the `fs version`, the OS, the command line and what it printed. Remove every tenant id, workspace name, email and token first.
- `fs` writes to a tenant only through its write gate. A change that adds a write, or a way around the gate, is not accepted.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer.

```
uv sync
uv run pytest -q
uv run ruff check
```

The suite is offline: it reads committed fixtures, the keychain is a fake, and no test reaches a tenant. Keep it so.

## The rules of a pull request

- `uv run pytest -q` and `uv run ruff check` are green.
- Each rule you add has a test that fails when the code is reverted. The test rules are in [`docs/testing.md`](docs/testing.md).
- The look of the screens is fixed by [`docs/design.md`](docs/design.md). A change to the look needs an issue first.
- No new dependency without an issue that says why.
- No real tenant id, workspace, person, email or domain in code, tests or fixtures. Use fictional names (`acme`, `globex`) and `aaaaaaaa-…` style ids.
- One topic per pull request. Write the commit summary as `type(scope): what changed`.

## Licence

By contributing you agree that your work is released under the [MIT licence](LICENSE) of this project.
