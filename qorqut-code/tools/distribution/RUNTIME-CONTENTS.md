# Native runtime source selection

`runtime_source.py` prepares the source subset used to build the Linux download.
It is a build tool and is excluded from its own output. Run it after exporting
the selected commit with `tools/export-unified.py`; never point it at a worktree
or an installed instance.

```sh
python3 -B tools/distribution/runtime_source.py project \
  --source /absolute/build/export \
  --output /absolute/build/runtime-source \
  --report /absolute/build/reports/runtime-projection.json

python3 -B tools/distribution/runtime_source.py audit \
  --source /absolute/build/runtime-source \
  --wheels /absolute/build/first-party-wheels \
  --report /absolute/build/reports/runtime-audit.json
```

The output directory and report file must be new. Their parent directories must
already exist. Reports stay outside both source and delivered output and are
created with owner-only permissions. The full original manifest and every
excluded or modified file appear in the projection report. The delivered
manifest contains no local repository paths: commit/tree IDs identify the input
history, while recomputed snapshot digests identify the selected runtime bytes.

The default selection contains host, Operations, Context, dashboard, Agentic,
roles, document history and provider-neutral Email Management. treg is a built-in
extension folder under the host's `extensions/treg`; the registry finds it at
every start, and it contacts nothing until the owner types the key on its
Connections card, or Ordubashy hands it in with `extensions_setup` (action
`give`). The OpenRouter extension is under the host's
`extensions/openrouter` directory in the same way: a built-in extension folder the
registry finds at every start, with no wheel and no entry in the selection. It contacts
nothing until the owner signs in with their own OpenRouter account on its card or pastes
a key there. The WhatsApp extension is a built-in extension folder
under `extensions/whatsapp`, like treg's, without its Go source and build tools: the
registry finds it at every start, nothing selects it, and the compiled helper is a file of
the folder's own package (put there by `prepare-local.py`, with no wheel installed). It
contacts nothing until the owner sets it up. The iMessage extension is a built-in extension folder
under `extensions/imessage`, like treg's: it runs only on a Mac and reads nothing until the owner turns it on. The Google connection is under the host's
`extensions/google` directory as a built-in extension folder under the extension contract, like treg (Gmail under the built-in email
engine, and Google Calendar): its whole folder travels with the source, nothing selects it, no wheel is built for it, and it contacts
nothing until the owner sets up their own Google key. Slack is a built-in extension folder under `extensions/slack`, like treg: the
registry finds it at every start, with no wheel and no entry in the selection, and it contacts nothing until the two
Slack keys are typed on its card or Ordubashy hands them in. Fastmail is a built-in extension folder under `extensions/fastmail`
in the same way: its whole folder travels with the source, nothing selects it, no wheel is built for it, and it contacts nothing
until the owner's Fastmail API token is given. Telegram is a built-in extension folder under `extensions/telegram` in the
same way: its whole folder travels with the source, nothing selects it, no wheel is built for it, and it contacts nothing
until the owner pairs their own bot. The email engine (`services/email-engine`, run by
the service as a child process) is core content. Paper, content and Cloudflare components are excluded.

`native_build.py` calls `audit_prepared` once, including wheel resources and
console entry points, and embeds its findings in the build report. A separate
CLI audit is available for investigation; it is not a prerequisite to repeat
before every native build.

The filter removes development tests, CI, Git control files, private reports,
build/deployment tools and the developer release executor. It preserves runtime
initialization, migrations, recovery, native helpers, instruction resources and
notices. Template `.gitignore` files are runtime data and stay. The only byte
edits remove developer release console scripts/package data from the host
metadata and replace the release package initializer so the retained lifetime
helpers do not import the removed executor.

The audit checks the snapshot again, required runtime assets, notices,
first-party Python import closure, optional payload paths and package data.
`--wheels` is the **first-party wheel directory**, with exactly one wheel for
every Python project in the projected source. Missing wheels, changed or absent
resources, optional dependencies/payload, development entry points, unsafe
members and duplicate members fail. Build wheels in a separate copy, because
build backends can write generated files into their source directories.

Projection deliberately leaves still-imported provider modules visible. Moving
an extension out of core must remove its startup/import dependency; deleting
its files during packaging would produce a broken download. Audit reports name
retained importers for any optional payload still present. An unknown manifest
component also requires an explicit policy choice; it is not silently dropped.

Exit codes are `0` for successful projection or a clean audit, `1` for content
audit findings, and `2` for an invalid input/refused operation. A build must stop
on either nonzero audit result. `audit --prepared /absolute/prepared` accepts the
existing prepared layout (`src/`, `wheels/`, `*venv/`) and additionally checks
installed release console scripts.

This gate does not choose the application license, perform a
personal-data review, audit third-party dependencies or prove clean-machine
operation. Those release checks remain required. A missing notice is reported;
the tool does not invent a license to make a build pass.

Run the offline regression checks with:

```sh
python3 qorqut-code/tools/run_tests.py --suite distribution -k test_runtime_source_terminals.py
```

The runner and its options are described in [Running tests](../../README.md#running-tests).
