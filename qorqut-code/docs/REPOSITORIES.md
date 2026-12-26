# Repository ownership

The publication source is one Git repository with ordinary component directories. A clone needs no private sibling repository
or submodule initialization. The directories retain package boundaries and independent wheels:

```text
qorqut-code/                   host application
  qorqut-operations/           Operations engine
  qorqut-context/              shared Context engine
  dashboard/                   owner dashboard
  extensions/                  built-in extensions under the extension contract
qorqut-agentic/                agentic engine and bundled role resources
services/email-engine/        built-in email engine (every installation)
dependencies/                document-history and email-management
```

`tools/export-unified.py` exports selected component subtrees from one exact commit and records their tree and byte digests.
`tools/export-source.py` remains the private assembly tool for existing independent development repositories; its gitlinks are
input metadata, not a requirement of the publication layout. Neither exporter publishes or changes repository visibility.

## Core

| Repository | Responsibility |
|---|---|
| Host `extensions/telegram` | Separately installed Telegram connector. |
| `qorqut-code` | Application host: composition, database and migrations, permissions, Signoffs, catalog, MCP and HTTP transports, native chat and bootstrap, background jobs, browser and managed agent session support and everyday integrations. |
| `qorqut-operations` | Portable Operations engine: authority, application and storage contract, Projects, Tasks/Actions, tags, relationships, operational tables, assets, source documents and exact document history, inbox, Signoffs, routines, background services and the snapshot engine. A library; it starts no thread or store until the host invokes it, and it imports nothing from the host, Context or an extension. |
| `qorqut-context` | Shared Context engine: knowledge graph, evidence, propagation, publication and graph history, with no dependencies. Its `qorqut_context.integration` package (extra `integration`, which requires `qorqut-operations`) owns the Context queue, filing, graph edits, reads, questions, usage and recovery that connect it to Operations. |
| `dashboard` | Owner dashboard (static frontend and its small local helpers). Served by the host. |
| `qorqut-agentic` | Standalone agentic engine and packaged defaults, including the three role definitions and shared procedures. Source availability does not imply publication or adoption. |

## Supporting libraries and services

| Repository | Responsibility |
|---|---|
| `document-history` | `qorqut-docs-versioning`: shared document revision history and append-only activity, stored in a SQLite connection the host owns. |
| `email-engine` | Fastmail JMAP mail service: account API, rebuildable cache and durable action ledger. It is in every installation: the service runs it as a child process (`mail_engine`) and it holds the Fastmail and Gmail accounts the built-in extensions hand it (it can also still run on its own for an operator, as before); Qorqut core keeps no mailbox model. |
| `email-management` | Instruction-only Email Management package (v3: no tools, `owner_input` approval, a native discovery skill and an `instance-template/`), granted by default to the configured Ordubashy. |

The independent `learning-library` repository (`qorqut-learning`) and its Git history are retained separately, but it is
not part of a Qorqbot installation, preparation, build or schema after the retired procedural-learning removal (2026-10-28).
Historical issue-bridge records describe that retired integration.

## Built-in extensions

| Repository | Responsibility |
|---|---|
| Host `extensions/fastmail` | Built-in Fastmail extension under the contract (`extension.yaml`, `plugin/`, `code/`): `fastmail_*` account operations through the built-in email engine, Fastmail CalDAV for the generic calendar operations, and the offline export of legacy mail records; dormant until the owner's Fastmail API token is given. |
| Host `extensions/whatsapp` | Built-in WhatsApp extension under the contract (`extension.yaml`, `plugin/`, `code/`) and the source of its native helper, dormant until it is set up. |
| Host `extensions/imessage` | Built-in iMessage extension under the contract (`extension.yaml`, `plugin/`, `code/`), for a Mac only: reads the Messages app and sends what the owner approves, with WhatsApp's shared code; dormant until it is turned on. |
| Host `extensions/treg` | Built-in treg extension under the contract (`extension.yaml`, `plugin/`, `code/`), dormant until it is set up. |
| Host `extensions/openrouter` | Built-in OpenRouter extension under the contract (`extension.yaml`, `plugin/`, `code/`; voice input in Chat), dormant until the owner connects their own OpenRouter account. |
| Host `extensions/slack` | Built-in Slack extension under the contract (`extension.yaml`, `plugin/`, `code/`), dormant until the owner's two Slack keys are given. |
| Host `extensions/telegram` | Built-in Telegram extension under the contract (`extension.yaml`, `plugin/`, `code/`), dormant until it is set up by pairing; one private chat then carries Ordubashy, Signoffs and urgent notices. |

Paper, content creation and their supporting libraries are outside this publication repository. Cloudflare and service
provisioning are excluded. Every extension above ships in the default download and stays dormant until it is set up.

The [v1.3 module map](v1.3/MODULE-MAP.md) states which package owns which code and which host adapters remain.

[Installation](INSTALLATION.md) exports exact commits of these repositories into one tree and prepares environments
from it; nothing is cloned, fetched or pulled from a private location.

The core starts without either extension installed; extensions are installed
independently and can coexist. Source availability of an extension does not imply it
is installed, published or adopted.

## Catalog and package sources

The host's source map (`app/package-sources.json`) selects the retained role and plugin sources
(`qorqut-agentic/src/qorqut_agentic/resources/defaults`, `qorqut-code/app`, `dependencies/email-management`) by paths relative to an explicit
installation workspace; it carries no repository ownership or URL and enables no Paper or content source.
Publication snapshots only manifest-selected files; profiles pin individual package versions and digests. Repository code is not implicitly added to an
agent's context. There is no automatic discovery of executable code: adding a source
entry does not implement a new operation. The runtime catalog serves role/plugin
discovery and assignment; no marketplace repository or service is needed.

## Housekeeping

Keep SQL schema migrations and the authority and backup/recovery helpers. Before
deleting any checkout, verify that its remote copy exists, its working tree is clean,
its commits are pushed and no linked worktrees depend on it. Preserve unresolved work
rather than deleting it with the checkout.

Default roles and shared role skills are maintained only in `qorqut-agentic/src/qorqut_agentic/resources/defaults/`. The installed Agentic layer owns the active instructions and preferences.
