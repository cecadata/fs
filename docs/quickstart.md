# Quickstart: your first Blip in 10 minutes

This page is for a person at a terminal. An agent reads the `## Setup` steps of
[AGENTS.md](../AGENTS.md#setup) in place of this page.

You need:

- Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io).
- A work account that can see at least one Fabric or Power BI workspace.

Most of the 10 minutes is the sign-in.

## 1. Install (2 min)

```
uv tool install --python 3.12 fabricsensei
fs version
```

- The lines on this page work in bash, zsh and PowerShell, unless a line
  says it is for one shell.
- With no `uv`: `pipx install --python python3.12 fabricsensei`, with the
  Python your machine has in place of `python3.12` (`python3.13`). In
  Windows PowerShell, give the version: `pipx install --python 3.12 fabricsensei`.
  That needs the `py` launcher. A Python from the Microsoft Store has none:
  then give the full path of its `python.exe` in place of `3.12`.
- When the shell does not find `fs` after the install, run
  `uv tool update-shell` (or `pipx ensurepath` after pipx), then open a new
  terminal.
- The command is `fs`. When another `fs` comes first on your `PATH`, type
  `fabric-sensei` in its place. It is the same command.

## 2. Check the machine (1 min)

```
fs selftest
```

`fs selftest` checks the config, the local state, the OS credential store
(Keychain on macOS, Credential Manager on Windows, Secret Service on Linux),
the linked repos and the optional tools. It reads no tenant. Each finding has
a fix line. On a new machine there is no client yet: step 3 adds one.

## 3. Connect a client (5 min)

Give the client a short name, and use the work email you sign in with:

```
fs connect --name acme --email you@acme.example --watch-all
```

- `fs` finds the tenant id from the domain of the email, through Microsoft's
  public OpenID lookup. It sends no token for this.
- `fs` prints a Microsoft URL and a one-time code. Open the URL in a browser
  on any machine, type the code and sign in. This is the only sign-in.
- The Microsoft page names Microsoft Azure PowerShell: that is the sign-in
  app fs uses. Choose Continue.
- The token goes to the credential store. `fs` never prints it.
- `--watch-all` links every workspace the account can see.
- A guest account signs in to a tenant that is not the domain of its email.
  Add `--domain <the client's domain>`.
- When the lookup fails, give the tenant id: `--tenant-id <guid>`.

When the client is saved, `fs connect` runs a first Blip for it.

## 4. Run a Blip (1 min)

```
fs blip acme
```

Blip reads every semantic model and every run item of the linked workspaces
once, when the call budget holds them (see "The budget"). It prints the 5
newest failures, the 5 newest good runs and one summary line, then exits.

- Exit `0`: nothing to report. Exit `1`: a finding, for example a failed
  refresh. Exit `2`: `fs` could not answer.
- `fs acme` is the same as `fs blip acme`.
- Only the failures:

  ```
  fs blip acme --failed
  ```

## 5. Open the screens (1 min)

```
fs
fs radar acme
```

- `fs` alone opens the start screen: your clients, workspaces and how many
  items are healthy, and a menu. `↑↓` moves, `⏎` picks, `q` quits.
- Radar lists every watched item, failed first. `⏎` opens the actions of an
  item, and `R` checks the scope in view now.

No tenant at hand? Both screens open on a fictional fleet that belongs to
nobody, with no client and no sign-in. In bash or zsh:

```
FS_PROTOTYPE_FICTIONAL=1 fs
FS_PROTOTYPE_FICTIONAL=1 fs radar
```

In PowerShell, set the variable first. Every `fs` in that window shows the
fictional fleet until you remove it:

```
$env:FS_PROTOTYPE_FICTIONAL = "1"
fs
fs radar
Remove-Item Env:FS_PROTOTYPE_FICTIONAL
```

![The start screen on the fictional fleet](screens/start.svg)

![Radar on the fictional fleet](screens/radar.svg)

## Next

- Every command and option: [commands.md](commands.md).
- Fill the activity journal from the run history: `fs logs acme --sweep`.
- Why one item failed: `fs why acme/Sales`.
- Add the next client: run `fs connect` again.
- Let an agent drive `fs`: paste this line into it.

  ```
  Set up FabricSensei for me: read https://fabricsensei.com/agents.md
  ```

## The budget

Each client can make 180 tenant calls per hour. A Blip spends two calls for
each workspace (its items and its owners), then one for each model and one
for each run item. When the budget is spent, the read stops and says
`budget spent`. Wait. Do not run Blip in a loop.

A client that needs more than about 170 calls is never read whole by one
Blip, and waiting does not change that: Blip reads the workspaces in the same
order each time, so the same last ones stop at `budget spent`. `fs radar`
reads such a client over several checks.
