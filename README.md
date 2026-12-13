# FabricSensei

**Connect any agent to every client's Fabric tenant in one line.**

`fs` is a command line for a consultant who works across many Microsoft Fabric and Power BI tenants. For every client in one place, it shows which models and run items refreshed, which failed, when, and why. A person uses the screens. An agent uses the same commands with `--json`. It is local-first: no hosted service, no telemetry, and credentials stay in the OS credential store (Keychain on macOS, Credential Manager on Windows, Secret Service on Linux).

**Status: v1.0.0.** Every write goes through a gate: a plan, a typed confirm, a verify and a journal row.

## Install

The package on PyPI is `fabricsensei`. It needs Python 3.12 or newer. Install it with [uv](https://docs.astral.sh/uv/):

```
uv tool install --python 3.12 fabricsensei
fs connect          # add a client, then sign in once
fs blip acme        # one fresh read of the client, printed once
```

- At sign-in, the Microsoft page names Microsoft Azure PowerShell: that is the sign-in app fs uses. Choose Continue.
- With no `uv`, use [pipx](https://pipx.pypa.io): `pipx install --python python3.12 fabricsensei`, with the Python of your machine in place of `python3.12`.
- In Windows PowerShell: `pipx install --python 3.12 fabricsensei`. It needs the `py` launcher. A Python from the Microsoft Store has none: give the full path of its `python.exe` in place of `3.12`.
- The [Quickstart](https://fabricsensei.com/docs/quickstart) takes 10 minutes.
- To see the screens on a fictional fleet, with no client: `FS_PROTOTYPE_FICTIONAL=1 fs`. In PowerShell: `$env:FS_PROTOTYPE_FICTIONAL = "1"; fs`, then `Remove-Item Env:FS_PROTOTYPE_FICTIONAL`.

## For agents

Paste this one line into your agent:

```
Set up FabricSensei for me: read https://fabricsensei.com/agents.md
```

The line works in any agent that can run commands in a shell: bash, zsh or PowerShell, on macOS, Linux or Windows. [`AGENTS.md`](https://fabricsensei.com/agents.md) is the whole contract: setup, every command with an example, the `--json` shapes and the exit codes. An agent never holds a token.

## Commands

- **Screens:** `fs radar`, `fs logs`, `fs clients`, `fs connect`, `fs auth`.
- **Reads:** `fs blip`, `fs why`, `fs show`, `fs ws`, `fs selftest`, `fs version`.
- **Writes:** `fs refresh`, `fs run`, `fs cancel`, `fs sql-sync`, `fs rebind`, `fs git`, `fs pipeline`, `fs params`, `fs deploy`, `fs takeover`, `fs access`, `fs schedule`.
- **Local only:** `fs repo init` writes the agent files of a Power BI repo. `fs reset` drops local state.

`fs --help` lists them all. [The command reference](https://fabricsensei.com/docs/commands) lists every option, generated from the code.

## More

- In the source repo: `docs/design.md` (the screens), `docs/testing.md` (the test rules), `RELEASING.md` (releases), `CONTRIBUTING.md` (how to contribute).
- Report a security problem as `SECURITY.md` says, never in a public issue.
- No feature is gated. Sponsoring funds the work and buys nothing extra.
- MIT licence: see `LICENSE`.
