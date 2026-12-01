# Brief for the inventory agents: bringing today's extensions under the extension contract

You are one of six agents. Each reads one area and writes one facts file. Nothing is built or changed in this pass.
The manager (the session that sent you) writes the migration plan from your files, so what you write must be facts
with evidence, comparable across agents.

## Words

- The whole add-on is an **extension**. Its agentic-layer part is the **plugin**. Keys, sign-in state and data are the
  **private part**. Say "hooks and nudges" (never "moments"), "project" (never "business").
- Sizes of text are given in tokens, where tokens = characters / 4.

## Where to read (all read-only)

| What | Where |
| --- | --- |
| Current code (`dev` at `a2da9f62`) | `~/qorqbot-public/worktrees/extension-migration-ref` |
| The contract | `qorqut-code/docs/EXTENSION-CONTRACT.md` in that tree. Read it whole before anything else |
| The contract's code | `qorqut-code/app/qorqut/extension_*.py`, `qorqut-code/app/qorqut/extensions.py`, `qorqut-code/app/qorqut/bootstrap/extension_*.py` |
| Example folders that pass the checker | `qorqut-code/app/tests/fixtures/extension-contract/` (`network`, `keyed`, `tablenote`) |
| A local branch of another session, not on `dev` yet: treg converted to a built-in extension under the contract, Ordubashy handing in a key, a set-up guide, a paid-lookup door, a release command for bundles and the index | `~/qorqbot-public/worktrees/extensions-joined` (branch `feature/extensions-joined`, 30 commits ahead of `dev` `484a5537`). Its contract document is newer than `dev`'s |
| Add-ons kept outside the public repository | `<add-on sources>` (branch `project-only`): `extensions/qorqut-paper`, `extensions/qorqut-content`, `extensions/content-library`, `extensions/qorqut-cloudflare-compat`, `channels/*` |
| The owner's live installation | `~/qorqbot-public/previews/pr11/full-instance` (live release code: `~/qorqbot-releases/dev-555eb46`) |

Never read code from `~/qorqbot-public` itself (the top-level checkout is old code with old names). Use the
reference tree above.

## Hard rules

- Read only. Do not edit, create, move or delete anything outside
  `~/qorqbot-extension-foundation/migration/facts/` and your own scratch files. No git commands that change a
  tree (no checkout, commit, stash, reset, clean). No network calls to outside services. Do not start, stop or
  restart any service or agent. Do not run test suites.
- **Secrets.** Never print, quote or copy a key, token, password, cookie, session file or the value of any setting
  that could hold one, into your output, your facts file or a command's output. When you look at a config or private
  file, print only the names of its keys and the type and length of each value (write a two-line script for that), or
  only `ls -la`. Database rows: counts and column names only, never row contents. Agent transcripts and records hold
  typed secrets: do not print tool arguments from them.
- The live installation is read-only and holds real data. Open its SQLite files with `mode=ro` only. Never run
  anything from its `current/deployment/` folder.
- Do not spawn further agents.
- Do not decide product questions. Where a choice is the owner's (built in or downloadable, what to delete, wording,
  which agents, limits), write it under "Questions for the owner" with the options the code allows, and do not pick.
  Do not invent limits or rules.
- Mark every statement as **read** (you saw it in a file: give `path:line`) or **inferred** (say from what). Do not
  state as fact what you did not open.
- Facts files are local working notes.

## What to write, for each extension in your area

Use exactly these numbered headings so the files can be laid side by side.

1. **Identity.** Today's id and names, folder(s), Python package(s), version. Does the id pass the contract's id
   rule? Would any of its table, tool or package names clash with the naming rules (tools `<id>_...`, tables
   `<id>_...`, package `qorqut_<id>`)?
2. **Code part: what it declares.** Every part of the `Extension` declaration (`qorqut/extensions.py`) and every
   other way it plugs into the app that it uses: tools, services and background loops, storage and tables, HTTP
   routes, dashboard files, approval (Signoff) kinds and their executors, inbox or attention-queue sources,
   notification paths, settings entries, launcher or start-up steps, tool servers attached to an agent, command-line
   entry points, anything else. For each one say whether the contract's loader accepts it today (on `dev`, and on the
   joined branch if different), with the line that accepts or refuses it.
3. **Tools.** How many, their names, which hold for the owner's approval, which agents get them today and by what
   mechanism (role, selection file, switch).
4. **Set-up today.** How the key, sign-in or pairing is done (terminal, card, a tool of Ordubashy's, onboarding
   step), where the result is stored (path pattern under the installation, file mode), which environment variables
   or settings carry it. Which of the contract's set-up kinds (`none`, `key`, `sign-in`, `pairing`) it would be, and
   whether that kind is built.
5. **Data and processes.** Files and folders it keeps on an installation. Database tables: names, where they are
   defined (core schema or the extension), whether the names start with `<id>_`. Background services, pollers,
   outside programs or helper binaries, how they are installed and kept running on Linux, Mac and Windows.
6. **Agent text.** Where its instructions, skills, role text and workflow texts are (path), how many tokens, which
   roles or agents receive them and how. Hooks, nudges and tool-result notes that exist for it today, and where they
   are written (core code or the extension).
7. **Core entanglement.** Every file outside the extension's own folder that names it by hand: `path:line` and what
   that line does (grep for the id and the package name across `qorqut-code/`, `qorqut-agentic/`, `extensions/`,
   `services/`, and the dashboard). Dashboard JavaScript, CSS and HTML written for it. Where its tests are.
8. **Packaging and delivery.** How it reaches an installation today (inside the app, a bundle file from a terminal,
   by hand), which downloads carry it (Linux, Mac, Windows), platform-specific pieces, third-party packages it needs
   that the app does not carry, licence files.
9. **What does not fit the contract as it stands.** One row per gap: what the extension needs, what the contract or
   its code says, evidence. Separate "the contract forbids it" from "the contract allows it but it is not built".
10. **What an existing installation must carry over.** One row per item: what, from where, to where under the
    contract (`private/extensions/<id>/`, `plugins/<id>/`, tables), and what breaks if it is not carried.

Then, once for your whole area:

- **Questions for the owner**: numbered, each one sentence, with the options the code allows. No recommendation.
- **Not checked**: what you did not open or could not see.

## Output

- Your facts file: `~/qorqbot-extension-foundation/migration/facts/<name given in your task>.md`. Tables and
  short lines, no essays.
- Your final message to the manager: at most 350 words. The five most important gaps, the questions for the owner,
  and what you did not check. No praise, no recap of this brief.
