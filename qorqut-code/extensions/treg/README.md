# treg

A Qorqbot extension for [treg](https://treg.to), a hosted gateway to thousands of outside tools behind one key, paid per
call from a prepaid balance. It gives the agents four tools through Qorqbot's own tool server, so they work the same in
Claude Code and Codex and the service, not the agent, decides what may run and what it may cost.

The extension follows the [extension contract](../../docs/EXTENSION-CONTRACT.md). It is one built-in folder:

```
extension.yaml
plugin/skills/treg/SKILL.md
plugin/instructions/setup.md
code/pyproject.toml
code/qorqut_treg/
```

Qorqbot finds it at start, draws its card in Settings, Connections, and supplies the set-up tool, the route and the
private folder. The factory, the load and `install` read no key and no settings file, start nothing and contact
nothing.

## The tools

- `treg_search` finds tools in treg's catalog. Free, no key.
- `treg_tool_get` shows one tool's inputs and price. Free, no key.
- `treg_lookup` runs one lookup with the owner's key and returns its answer and what it cost. A tool whose example
  request in treg's catalogue is a list gets the inputs as a one-item list.
- `treg_balance` reports the owner's remaining balance.

Under the contract a tool of an extension reaches an agent only while the extension is `ready` and switched on for that
agent. Until the owner has set up treg's key, none of the four reaches an agent.

## The key

The owner types the key on the treg card in Settings, Connections, or gives it to Ordubashy, who hands it in with
`extensions_setup`. Ordubashy gets the guide `plugin/instructions/setup.md` with the actions `status` and `start` of
`extensions_setup`. Qorqbot checks the key with treg (`/auth/me`, then `/orgs` for a personal key) and keeps the set-up's
values in `private/extensions/treg/setup.json` with the installation's private-file rules (folders 0700, files 0600).
The extension reads the key only for a call that needs treg; nothing returns it to the dashboard or an agent. An
installation that had treg before the contract (an entry in `config/extensions.json`, a key in `config/treg-key`) is
carried over by the launcher: the key moves into the private folder when it can be read privately, its own ceiling moves
into `settings.json`, and the old entry leaves in every case. The old key file is removed only once `setup.json` holds a
key; otherwise it stays exactly as it is, and the next start tries again.

## What may run, and what it may cost

`treg_lookup` runs only what treg's own catalog labels a lookup (`data`, `routed` or `utility`) and only with GET or
POST. A tool the catalog labels an action (posting, sending, buying, changing an account) is refused before anything is
sent to treg.

Every lookup carries treg's `X-Treg-Route-Max-Cost` header, set by the service. treg refuses a call that would cost more
instead of charging for it. The ceiling is `1.00` US dollars per lookup by default, which is also the most it can be; an
agent can lower it for one call and can never raise it. To lower it for every lookup, the owner puts `settings.json` in
treg's private folder (`private/extensions/treg/settings.json`, above `0`, at most `1.00`):

    {"lookup_ceiling_usd": 0.25}

The file is read when a call needs it, never at start. A missing file means the default; a file that cannot be read or
holds a value outside the rule is refused with one fixed sentence at the call.

Lookups run without the owner's approval. The owner can still switch any of the four tools off for one agent in that
agent's tool settings.

## Lookups bought by another extension

Another extension's code can buy one lookup through Qorqbot's paid-lookup door (`runtime.paid_lookups`) without ever
holding the key: treg offers the door at install, applies the same ceiling and makes the same call, and the caller gets
the answer and what it cost. An extension may also buy from its background service, on behalf of the agent whose call
started the work; that agent is the one recorded. A refused lookup comes back as an answer too, naming `refused` for the
kind of refusal and, in `error`, treg's own short word for it. Before anything is spent, the door's `state` answers
whether a lookup can be bought now, the remaining balance and the most one lookup may cost, and buys nothing. The door
does not look at treg's per-agent switches; the caller's own switch decides which agents reach the caller's tools.

## What it sends to treg

- Catalog reads (`treg_search`, `treg_tool_get`, and the label check before a lookup) carry the search words or the tool
  id and no key.
- A lookup carries the owner's key, the tool id, the inputs the agent gave and the cost ceiling.
- Redirects are never followed, so the key is sent to `treg.to` only.

## What it stores

The set-up's saved values in `private/extensions/treg/setup.json` (the key) and the optional
`private/extensions/treg/settings.json` (the ceiling). Lookups another extension buys through the door are recorded in
`treg_calls`: the caller, the agent, the tool, the ceiling, the cost and the outcome, without the inputs or the answer.
Agent lookups are not recorded. It keeps no copy of an answer and records nothing in the host's history. It does not run treg actions, upload files, use treg's CLI or MCP
server, or add treg as a connector of the owner's Claude account. It does not top up the balance or create the treg
account.

## Licence files

`LICENSE`, `LICENSES/` and `RELEASE-LICENSES.json` sit at the top of the folder, as the contract's folder shape has them.