---
title: "fs, the FabricSensei CLI"
description: "One command line for Microsoft Fabric and Power BI across every client tenant."
path: /cli
---

# fs

`fs` is a command line for Microsoft Fabric and Power BI across many client
tenants. It answers one question for every client in one place: which
semantic models and run items refreshed, which failed, when, and how long each
run took. Run items are notebooks, pipelines, Dataflows Gen2, Spark job
definitions and copy jobs.

- **One screen for people.** Radar lists every watched item of every client,
  failed first.
- **The same commands for agents.** Add `--json` and stdout is one object for
  a machine. An agent drives `fs` and never holds a token.
- **Local-first.** No hosted service and no telemetry. The sign-in token stays
  in the OS credential store.
- **Read-only first.** Every client starts read-only.
- **Free.** No feature is gated. Every command is in the free package.

## The screens

![The start screen on a fictional fleet](/docs/screens/start.svg)

![Radar on a fictional fleet](/docs/screens/radar.svg)

The fleet in these screens is fictional and belongs to nobody. Run the same
screens with no client and no sign-in. In bash or zsh:

```
FS_PROTOTYPE_FICTIONAL=1 fs
```

In Windows PowerShell, set the variable first, and remove it when you are done:

```
$env:FS_PROTOTYPE_FICTIONAL = "1"
fs
Remove-Item Env:FS_PROTOTYPE_FICTIONAL
```

## Install

```
uv tool install --python 3.12 fabricsensei
```

It needs Python 3.12 or newer. With no `uv`, use
`pipx install --python python3.12 fabricsensei`, with your Python in place of
`python3.12`. In Windows PowerShell: `pipx install --python 3.12 fabricsensei`
(it needs the `py` launcher; with a Python from the Microsoft Store, give the
full path of its `python.exe` in place of `3.12`). The command is `fs`. Where another `fs` comes
first on your `PATH`, type `fabric-sensei` in its place.

## A tour in three commands

```
fs connect --name acme --email you@acme.example --watch-all
fs blip acme
fs radar acme
```

1. `fs connect` adds a client. It finds the tenant from the email, and you
   sign in once: open the Microsoft URL it prints in a browser and type the
   one-time code.
2. `fs blip` reads every model and run item once, prints a receipt and exits.
   Exit `0` is clean, `1` is a finding, `2` is no answer.
3. `fs radar` opens the live screen, failed first.

## Writes

Every client starts read-only. A write, such as a refresh, a deploy or a
schedule change, goes through one gate: a plan first, then a typed confirm,
then a read back and a row in the local journal. A client takes no write
until you allow writes for it, for its own tenant id:
`fs clients edit <client> --allow-writes <tenant-id>`.

## For agents

Paste this one line into your agent:

```
Set up FabricSensei for me: read https://fabricsensei.com/agents.md
```

The agent installs `fs`, asks you for a client name and your work email, and
adds the client. You sign in once. The agent never sees a token.

## Docs

- [Quickstart](/docs/quickstart): your first Blip in 10 minutes.
- [Command reference](/docs/commands): every command and option, generated
  from the code.
- [The agent contract](/agents.md): setup, every command, the `--json` shapes
  and the exit codes.
- [All docs](/docs)

FabricSensei is not affiliated with or endorsed by Microsoft. Microsoft Fabric and Power BI are trademarks of Microsoft.
