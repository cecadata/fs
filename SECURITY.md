# Security

`fs` holds sign-in tokens for Microsoft Fabric tenants in the OS credential store and can write to a tenant through its write gate. A flaw in either is serious, so please report it privately.

## Report a problem

- Email **info@fabricsensei.com**. Do not open a public issue.
- Say what you found, the `fs version`, and the steps that show it.
- Never send a real token, tenant id or client data. A fictional reproduction is enough.

You get an answer within 5 working days. We tell you when the fix ships and credit you in the release notes, unless you ask us not to.

## In scope

- A token or a secret printed anywhere: on a screen, in `--json`, in a log or in an error.
- A full tenant id printed outside `--json`, `fs clients show` and the sign-in step of `fs connect`. Those show it by design: a tenant id is not a secret. Other output shows a short form.
- A write that reaches a tenant without the gate: no plan, no confirm, or a client that is not allowed writes for that tenant.
- A request to any host other than the Microsoft endpoints `fs` documents.

## Not a flaw in `fs`

- `fs auth logout` is local: it removes the credentials from this machine, and Microsoft does not revoke the refresh token. A command that is running keeps its token until that token expires.
- A `--plan` hash can be redeemed by an agent as well as by a person. Human approval of a write lives in the agent's permission settings: see "Who gates an agent" in `AGENTS.md`.

## Supported versions

Only the newest release gets security fixes.
