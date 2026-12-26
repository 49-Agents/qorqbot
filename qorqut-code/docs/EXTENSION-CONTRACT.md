# Extension contract

Draft 4, 27 November 2026. The owner was walked through draft 1 and agreed to the contract with the changes recorded in
[section 15](#15-decisions-and-open-points). Draft 3 follows what the first build pieces settled. Draft 4 adds the owner's
ruling of 27 November: Ordubashy hands in keys, and an extension can ship a set-up guide that reaches him before it is
set up.

This page says how every Qorqbot extension must look and behave. It is the target. Parts marked **to build** do not exist
yet; [section 13](#13-what-exists-and-what-is-to-build) lists them. Bringing today's extensions under this contract is
separate work; [section 14](#14-where-todays-extensions-differ) lists where they differ. How extensions are loaded today
is in [EXTENSIONS.md](EXTENSIONS.md).

## 1. What an extension is

An extension is one add-on with one id, kept in one folder. It has up to three parts.

| Part | What it holds | Where it lives on an installation | Who changes it |
| --- | --- | --- | --- |
| **Plugin** | What agents are told and given: skills, instructions, workflows, hooks and nudges, record types | The agentic layer, under `plugins/<id>/` | The Learning Applier, after the owner approves each change |
| **Code** | Tools, the connection to an outside service, database tables, background work, dashboard parts | Installed program code, loaded when Qorqbot starts | Only a release from us |
| **Private part** | Keys, sign-in state, the extension's own data | Private files of the installation, under `private/extensions/<id>/` | The owner or Ordubashy, through set-up |

An extension may have a plugin only, code only, or both. The private part is never in the extension's folder: it is made
on the installation.

## 2. Two kinds

| | Built in | Downloadable |
| --- | --- | --- |
| How it arrives | Inside the app, dormant | Fetched as one bundle when the owner asks |
| Install | Nothing to do | One restart |
| Set up, switch on or off | No restart | No restart |
| Update or remove | With the app update | One restart |

- The owner decides for each extension which kind it is. There is no rule that decides it.
- After a downloadable extension is installed it behaves exactly like a built-in one.
- A downloadable extension is listed in the index published next to the app
  ([section 11](#11-what-qorqbot-provides-for-every-extension)). Ordubashy asks the owner on a card, or the owner clicks
  Install, Update or Remove on its Connections card.
- Qorqbot restarts only when code is added, replaced or taken out. Switching on or off restarts one agent's session,
  not Qorqbot ([section 3](#3-the-life-of-an-extension)).

## 3. The life of an extension

An extension has one status for the whole installation, and is on or off for each agent.

| Status | Meaning |
| --- | --- |
| `not_installed` | Downloadable and not on this installation |
| `unsupported` | Cannot run on this computer or with this version of Qorqbot; the note says why |
| `not_set_up` | Installed and dormant |
| `setting_up` | The owner or Ordubashy is connecting it |
| `ready` | Set up, or needs no set-up |
| `needs_attention` | Set-up failed, the connection broke, or the folder breaks this contract; the note says why |

**Dormant** means: no process started, no outside service contacted, no key read, no background work, and no tool shown
to any agent except those the manifest names in `setup.tools` ([section 10](#10-the-code-part), rule 5). An installed extension is dormant until it is `ready` and switched on for at least one agent.

**On for an agent** means that agent has the extension's tools, skills, instructions, hooks and nudges. **Off** means it
has none of them. An extension is on for an agent only while its status is `ready`, and only when the agent's role is in
`agents.allowed`.

- Until somebody switches it for an agent, an extension is on for every agent whose role is in `agents.on_after_setup`.
  That includes an agent created later.
- A switch made for one agent holds for that agent until it is switched again. A switch made before the extension is
  `ready` is kept and takes effect when it is.
- When an extension goes on or off for an agent, Qorqbot restarts that agent's session. The conversation continues, and
  the agent is told in one line what changed. Qorqbot itself keeps running and no other agent is touched. An agent with
  no open session gets the change when its session next opens.

**Install, update and remove** exist for downloadable extensions only. An update is an install of an extension that is
already there, when the index has a higher version.

1. The change is checked. An install or update needs the extension in the index, in a version that fits this computer
   and this version of Qorqbot, with every extension it requires installed. A removal is refused while another installed
   extension requires this one. Only one change waits at a time.
2. For an install or update the bundle is downloaded, compared with the checksum and size the index gives, checked and
   unpacked, and the packages it brings are judged against this Qorqbot and unpacked
   ([section 10](#10-the-code-part), rule 14). A failure up to here changes nothing and is said in one sentence, which
   shows on the extension's Connections card as a warning.
3. Qorqbot restarts once: the service stops without a signal and exits with the restart code, and whoever started it
   starts it again. At start, before it looks for extensions, it judges the new folder's packages again, loads the new
   code in a process of its own, makes the tables that code declares, and only then moves the folder that is replaced
   or removed to a backup and the new folder in. A change that fails before the move leaves the installed folder where
   it is; one that fails in the move puts it back.
4. The result has one form for the three changes: what was done, that Qorqbot restarted, then any note. For a change
   Ordubashy asked for it is written on the approval card, which reaches his inbox. It also shows on the extension's
   Connections card, as a warning when the change failed or the extension cannot be used yet. The request and its
   result each leave one line in the service log.

- An update overwrites local changes to the plugin part.
- A removal keeps the private part unless the owner chooses to delete it. Projects, tables and records the extension
  created always stay. So do the database tables of its own, their rows and the database's record of them; a new
  install finds them. After "Remove and delete its data" the note says that the private data was deleted only when
  there was some, and that its tables in the database stay when it has any.
- A removal forgets for which agents the extension was switched on or off. An install after it starts again from
  `agents.on_after_setup`.
- An install that finds a private part kept by an earlier removal asks the extension's set-up for its status, so a kept
  key that still fits is `ready` again without being typed again.
- After an app update, an installed extension that no longer fits the new version stays installed, is not loaded and
  shows as `unsupported`. Its data stays.

## 4. Who may do what

| Action | Owner in Settings | Ordubashy, on the owner's request | Learning Applier | Other agents |
| --- | --- | --- | --- | --- |
| See the list and each status | Yes | Yes | Yes | No |
| Install or update a downloadable extension | Yes, on its card | Yes, after an approval card | No | No |
| Start set-up | Yes | Yes | No | No |
| Give a key | Yes, on the card | Yes, with `extensions_setup` | Never | Never |
| Sign in, scan a code | Yes, on the card | Never | Never | Never |
| Switch on or off for an agent | Yes | Yes, no card | No | No |
| Remove a downloadable extension | Yes, on its card | Yes, after an approval card | No | No |
| Change the plugin | No | Never | Proposes; applied after the owner approves | File observations |
| Change the code | No | Never | Never | Never |

- Ordubashy operates extensions. He never edits one.
- A key is typed by the owner on the Connections card or handed in by Ordubashy with `extensions_setup`. Signing in and
  scanning a code always need the owner's own step on the card. None of these makes an approval card.
- An extension of set-up kind `key` whose manifest says `setup.sign_in` has both: the owner signs in on the card or
  types a key there. The sign-in is the owner's alone; Ordubashy never starts or finishes one, and his hand-in of a key
  works as before.
- The approval card for an install or update is short: name, version, the one-line summary, and that Qorqbot restarts
  once. The card for a removal has two buttons: "Remove", and "Remove and delete its data".
- The owner's own click on Install, Update or Remove on the Connections card makes no approval card. Remove offers the
  same two choices there.
- A secret reaches the private part from the owner's card or from Ordubashy's hand-in. Qorqbot never writes it to a tool
  result, a log line, the action log or Global Settings.

## 5. The folder

Every extension is one folder named by its id. The author writes only these files.

```
extensions/<id>/
  extension.yaml            the manifest (section 6)
  README.md                 what it does, what it sends to outside services, what it stores
  plugin/                   the plugin part (section 7); leave out when there is none
    skills/<skill>/SKILL.md
    skills/<skill>/examples/
    instructions/<name>.md
    workflows/<name>.yaml
    hooks.yaml              hooks and nudges (section 8)
    records.yaml            record types (section 9)
  code/                     the code part (section 10); leave out when there is none
    pyproject.toml
    qorqut_<id>/
      extension.py
  tests/                    for us; never sent to a user
```

- The id is lowercase letters, digits and underscores, starts with a letter, at most 32 characters. This is the rule
  Qorqbot already applies to extension ids.
- `code/` holds everything that runs: the Python package and whatever it needs, such as the source of a helper program.
  The package inside is named `qorqut_<id>` because the code of every extension is loaded into the one Qorqbot program,
  where each package needs a name of its own. `code` is also the name of a module that comes with Python.
- `tests/` stays in the repository. No app download and no extension bundle carries it. The download builder already
  leaves out every folder named `tests`.
- All extension folders live in one extensions repository, a folder each, each with its own version and release bundle.
  Extensions kept outside this publication repository use the same folder shape. Today the folders are in the main
  repository ([section 14](#14-where-todays-extensions-differ)).
- On an installation Qorqbot looks for extension folders in two places: the built-in ones that come with the app, and
  `extensions/<id>/` in the installation's folder for downloaded ones. A folder counts only when it holds an
  `extension.yaml`. A folder in the wrong one of the two places for its `delivery` is refused.
- Everything Qorqbot needs beyond these files (the agentic-layer package manifest, the per-agent selection, the
  Connections card, the download bundle) is generated from them. An author never writes those by hand.

## 6. The manifest

`extension.yaml` is the one place that describes the extension. Unknown fields are refused.

```yaml
contract: 1
id: whatsapp
name: WhatsApp
summary: Ordubashy reads your chats to catch you up. Sending a message always needs your approval.
version: 1.0.0
delivery: built-in            # or: downloadable
platforms: [linux, mac]
requires:
  qorqbot: ">=1.7.0"
  extensions: []
code:
  factory: qorqut_whatsapp.extension:create
setup:
  kind: pairing               # none | key | sign-in | pairing
  guide: instructions/set-up.md
agents:
  allowed: [ordubashy]
  on_after_setup: [ordubashy]
runs: always                  # optional: only with set-up kind none and no tools; see below
```

| Field | Required | Meaning |
| --- | --- | --- |
| `contract` | Yes | The version of this contract the extension follows. `1` |
| `id` | Yes | Equals the folder name |
| `name` | Yes | Shown on the card and to Ordubashy |
| `summary` | Yes | One or two sentences: what it does for the owner |
| `version` | Yes | Three numbers. Raised whenever any file of the extension changes |
| `delivery` | Yes | `built-in` or `downloadable`. The owner's decision |
| `platforms` | Yes | Any of `linux`, `mac`, `windows`. Elsewhere the status is `unsupported`. Qorqbot on Windows runs its code inside Linux today, so there it counts as `linux` |
| `requires.qorqbot` | Yes | The app versions it works with: comparisons against a version, joined by commas (`>=1.7.0`, `>=1.7.0,<2.0.0`). A build that carries no version number, such as a source checkout, does not compare |
| `requires.extensions` | No | Ids of extensions that must be installed first |
| `code.factory` | With a code part | The function that returns the extension's declaration |
| `setup.kind` | Yes | See below |
| `setup.fields` | With `key` or `pairing` | The values to give: `id`, `label`, and `secret: true` for a key. A `pairing` extension lists the values it needs before a code can be shown, such as a bot token, and the card shows them while it is not set up ([section 10](#10-the-code-part), rule 6) |
| `setup.sign_in` | No | `true` or `false`, with `key` only. The owner may also sign in to the outside service on the card instead of typing a key ([section 10](#10-the-code-part), rule 6). Without it, nothing changes |
| `setup.guide` | No | With `key`, `sign-in` or `pairing`: one text file of the plugin part under `instructions/` that tells Ordubashy how to set the extension up, such as where to register and buy credits ([section 7](#7-the-plugin-part)) |
| `setup.tools` | No | With `key`, `sign-in` or `pairing`: the extension's own tools that the coordinator may use whatever its status is, so that he can connect it himself ([section 10](#10-the-code-part), rule 5). Each is named `<id>_...` and is a tool its `catalog()` declares; the code is refused at load otherwise |
| `agents.allowed` | Yes | The roles the extension may be switched on for, by Qorqbot's role ids: `ordubashy`, `session`, `learning-applier`. Not empty, unless `runs` is `always` |
| `agents.on_after_setup` | No | The roles it is on for once it is `ready`, until somebody switches it. Empty means nobody until asked |
| `runs` | No | Only `always`. The extension's services run whenever it is loaded and `ready`, with no agent that it is on for ([section 10](#10-the-code-part), rule 9). Allowed only with set-up kind `none`, and only for an extension that declares no tool (refused when its code is loaded otherwise). `agents.allowed` may then be empty. Without it, nothing changes |
| `workspace` | No | One tab in the agent's right-hand pane that lists the extension's own record types across every project. `name` (1 to 40 characters) and one to four `lists`. Qorqbot draws it; the extension ships no dashboard code. Without it, nothing changes |

**The pane tab**

```yaml
workspace:
  name: Content
  lists:
    - {id: pieces, label: Pieces of content, icon: pencil, record_types: [content_piece, content_blob]}
    - {id: posts, label: Posts, icon: newspaper, record_types: [content_posting, content_post]}
```

- A list has an `id` of lowercase letters, digits and underscores, unique in the declaration; a `label` of 1 to 40
  characters; an `icon` that is one of `pencil`, `newspaper`, `list`, `image` and `video`; and `record_types`: one to
  eight ids, each declared in this extension's own `plugin/records.yaml` ([section 9](#9-record-types)).
- The type's key is `ext_` and the extension's id, so it never takes the key of a view the pane already has; the tab
  shows the workspace's `name` and the icon of its first list.
- The tab exists while the extension is `ready` and on for at least one agent, as its record types do, and it follows a
  switch or a status change without a restart. Qorqbot offers it to the roles the extension is on for.
- The owner sees one button per list. Below it, the selected list's records are grouped by project; a Story is a parent
  row and the records whose `parent_id` is that Story are nested under it. A title opens the record in the pane. A
  row shows the record's field values by their labels. A record whose `fields.file` is a path shows an "Open file"
  button that opens it in the file viewer, and a field that names a Context object shows "Open in Context"
  ([section 9](#9-record-types)).
- Above the lists is the same pending-Signoff queue as the Focus view, showing only the signoffs whose source is a
  record in one of this tab's lists.
- No dashboard code of the extension is loaded for this tab: it is part of Qorqbot ([section 11](#11-what-qorqbot-provides-for-every-extension)).

Set-up kinds:

| Kind | What is done |
| --- | --- |
| `none` | Nothing. The status is `ready` once installed |
| `key` | The owner types the values listed in `setup.fields` on the card, or Ordubashy hands them in with `extensions_setup`. With `setup.sign_in` the owner may sign in to the outside service on the card instead |
| `sign-in` | The owner signs in to the outside service in a browser window |
| `pairing` | The owner scans a code shown on the card. An extension whose manifest lists `setup.fields` takes those values first, on the same card, and they reach its handler's `accept` as a key's do |

## 7. The plugin part

The plugin part is copied into the agentic layer as `plugins/<id>/` when the extension is installed, with a package
manifest generated from its files. From then on that copy is what agents get. A copy that no longer passes the rules
gives agents nothing of that extension, and the extension shows as `needs_attention` with the reason.

**Skills**

- One folder per skill with a `SKILL.md`. The skill id is the extension id, or the extension id followed by `-` and more
  (`whatsapp`, `whatsapp-groups`). It is not the id of a skill that ships with Qorqbot.
- The front matter has exactly `name` (`qorqut-plugin-<skill id>`), `description` and `read_for`.
- `read_for` is one line that names the kind of work and, in backticks, the tools the skill covers (`whatsapp_*` covers
  every tool with that start). Qorqbot already holds this line to 160 characters for every skill. A token must not cover
  any tool Qorqbot ships itself; `content_*` would also cover Qorqbot's `content_get`. Name a longer start, such as
  `content_blob_*`.
- Every tool of the extension is covered by one skill. Qorqbot refuses a covered tool until the agent has read the skill.
- Tool descriptions name only skills managed by Qorqbot; an agent's own installed skills can still be enforced by the gate without appearing in a description.
- A skill may hold an `examples/` folder directly inside its own folder for a few finished pieces that agents read before
  making a new one. Files there may also be source code (`.html`, `.css`, `.js`, `.mjs`, `.ts`, `.tsx`, `.jsx`, `.py`,
  `.svg`, `.srt`, `.woff2`) and are only read, never run (no executable bit and no symbolic links). Each file is at most
  1,000,000 bytes.

**Instructions**

- Short texts in `instructions/`. A text reaches an agent only through an entry in `hooks.yaml` or as the set-up guide.
- An extension gives agents no text outside its skills, those entries and the guide.
- The set-up guide is the text `setup.guide` names. It needs no entry in `hooks.yaml`. It reaches Ordubashy alone, through
  `extensions_setup`, while the extension is `not_set_up`, `setting_up` or `needs_attention`, whether or not the
  extension is on for anyone. It is read from the copy under `plugins/<id>/`, like the other texts. Reading it contacts
  nothing, so the extension stays dormant. For set-up kinds `sign-in` and `pairing` the Connections card also shows the
  guide's first paragraph (up to the first blank line, as one line, after any leading headings) in place of a sentence that
  the step is not here yet, so that paragraph is written for the owner. A card never shows a heading.

**Workflows**

- The agentic layer's existing workflow format, one file per workflow. A workflow's id equals its file name, and it
  refers only to instructions and checks of its own extension.
- A workflow named `first-use` is offered to Ordubashy once, when the extension is first switched on. He runs it with his
  ordinary tools, for example to create a project and a table. What it creates belongs to the owner and stays when the
  extension is switched off or removed.

**What the Learning Applier may change**

- Any file under the plugin part, through a proposal the owner approves.
- Never the manifest or the code.

**Updates**

- An update replaces the whole plugin part with the released one. Local changes are overwritten; the earlier text stays in
  the agentic layer's history.

## 8. Hooks and nudges

`plugin/hooks.yaml` is the one list where an extension says: at this point, tell the agent this. The examples here and
in section 9 are from an imagined extension `network` that keeps the owner's personal network.

```yaml
- id: note-people-mentioned
  at: owner_message
  text: instructions/note-people-mentioned.md

- id: after-crm-change
  at: after_tool
  tools: [crm_entries_update]
  text: instructions/after-crm-change.md

- id: check-follow-ups
  at: stop
  unless_used: [network_follow_up_set]
  text: instructions/check-follow-ups.md

- id: weekly-review
  at: timed
  every: 7d
  text: instructions/weekly-review.md
```

| Point | When the text reaches the agent |
| --- | --- |
| `start` | A conversation begins |
| `owner_message` | With each message from the owner |
| `after_tool` | As a note beside the result of the tools named in `tools` |
| `stop` | When the agent is about to stop, at most once per turn, on a turn that a message started |
| `timed` | As a nudge, at most once per `every` |

`every` is written as a whole number followed by `m`, `h` or `d`: minutes, hours or days.

A turn that a message started is one that began with a message from the owner, or with a message Ordubashy sent to the
agent. A turn that a reminder, a timed nudge or another notice started is not one, and no `stop` text holds it.
`owner_message` is for the owner's messages alone.

A timed text comes first one `every` after its extension came into effect for the agent, then one `every` after each
delivery. A timed nudge wakes an agent that is asleep. An agent that is paused or stopped gets none.

At `after_tool` the note is given beside the result, under `extension_notes`. The result itself is unchanged.

This contract sets no size limit on these texts. Qorqbot has limits of its own today, which were not set with extensions
in mind: text handed to an agent at a hook is kept under 9,500 characters, because above 10,000 the agent's program
shows only the first 2,000; the correction given at the stop check is at most 2,500 characters; and a tool result is cut
at about 40,000 characters.

Where the texts due at one point do not fit, Qorqbot's own text comes first. What does not fit of the extensions' texts
is written to a file, and the agent is given a sentence that points to that file. That sentence is always delivered.

Conditions an entry may carry, checked by Qorqbot:

| Condition | Meaning |
| --- | --- |
| `if_used: [tools]` | Only when the agent used one of these tools in this turn |
| `unless_used: [tools]` | Only when the agent used none of these tools in this turn |

A condition is given only at `after_tool` and `stop`, the two points that have a turn to look at. It names at least one
tool, and one entry does not name the same tool in both. At `after_tool` the call the note is for counts as used.

Rules:

1. Text is added. An extension never replaces or removes text from Qorqbot or from another extension.
2. On a tool that is not its own, an extension adds a note to the result. It never changes or hides the result.
3. All extensions share the one stop check per turn that exists today. A `stop` entry costs the agent one more step on
   every turn it applies to, so a rule of the kind "every time the owner mentions X" belongs at `owner_message`.
4. An entry reaches only agents the extension is on for.
5. No extension code runs at any of these points. Anything Qorqbot cannot check from the two conditions is written into
   the text for the agent to judge.
6. Every delivery is recorded with the extension id and the entry id.

## 9. Record types

`plugin/records.yaml` lets an extension add a kind of record that is an existing kind with a label and extra fields. It
adds no database table and no code.

```yaml
- id: connection
  based_on: customer
  label: Connection
  plural: Connections
  fields:
    - {id: met_at, label: Where we met, type: string}
    - {id: closeness, label: Closeness, type: enum, values: [close, friendly, distant]}
    - {id: last_contact, label: Last contact, type: date}
```

- `based_on` is one of the existing Task types: `task`, `story` or `customer`.
- Field types are the existing custom field types: `string`, `int`, `bool`, `date`, `enum`. Field ids follow the rule
  Qorqbot already has for custom field names.
- A record of the new type is stored as its base type and behaves as its base type everywhere: in CRM tables, in Focus,
  in what counts as work.
- The dashboard shows the label and draws the extra fields from this list. An extension writes no dashboard code for it.
- A value that is exactly `node:<id>`, the ref `context_find` and `context_object` return, names that Context object. The
  list row and the record's detail link to its Context address, whatever the record type or field. In Testing mode that
  opens the object's page in the Learning Applier's pane; otherwise the Context graph in Ordubashy's pane, with the object
  selected.
- A type id is unique across all extensions, follows the rule for field ids, and is not the name of one of Qorqbot's
  own types.
- A type exists while its extension is `ready` and on for at least one agent. Agents see in `tasks_config_get` the types
  of the extensions on for them; the owner sees every type that exists. A type can be used in every project and in
  Global.
- When the extension is switched off for every agent or removed, its records stay. They show as their base type, with
  the extra values listed under their field ids. An edit keeps those values as they are; a value that is changed is
  checked against the fields the record's project defines.
- Qorqbot reads `records.yaml` from the extension's copy in the agentic layer. A copy that breaks a rule gives no types
  and the extension shows as `needs_attention`. Two extensions that declare the same type id give it to neither.

## 10. The code part

The code part is the `code/` folder. It holds a Python package `qorqut_<id>` whose `extension.py` returns an `Extension`
declaration, as described in [EXTENSIONS.md](EXTENSIONS.md). On top of that, every extension follows these rules.

**Tools**

1. Every tool name starts with `<id>_`, and the code registers exactly the tools it declares. A folder that breaks
   this is refused, so an extension can never take the name of one of Qorqbot's own tools.
2. Tools are offered through Qorqbot's own tool server, so permissions, the owner's approval and the action record
   apply. An extension does not attach a tool server of its own to an agent.
3. A tool that sends, posts, pays or changes something outside Qorqbot is held for the owner's approval by default.
   A tool call whose paid lookups could together cost more than 1.00 US dollars is always held for the owner's
   approval in a Signoff (the owner's rule, 28 November 2026), for every agent, and no override or role default can
   allow it: the tool's `prepare` names `runtime.paid_lookups.approval_operation` with `policy_effect` when
   `runtime.paid_lookups.needs_approval(most)` is true. Such a tool supports a Signoff and buys only after the
   approval, from its `apply` or its own background service.
4. A tool is listed for, and callable by, an agent only while the extension is in effect for it. This is checked at
   listing and at each call.
5. An extension has no tool for installing or switching itself. Those are Qorqbot's
   ([section 11](#11-what-qorqbot-provides-for-every-extension)). It may name tools of its own for setting itself up in
   `setup.tools`, so that the coordinator can connect it himself (Ordubashy wires his own
   connections). Such a tool is listed for, and callable by, an agent whose role is in `agents.allowed` and who was not
   switched off for the extension, in every status, for as long as the extension is loaded (not refused, not unsupported).
   Every other tool of the extension keeps rule 4: ready, and on. A set-up tool keeps its own checks (who may call it, the
   owner's approval), which the code makes in its handler.

**Set-up**

6. The extension implements one set-up interface: report the status with a note, start, accept the typed values, give
   the image to show for `pairing` (a PNG), cancel, and disconnect. Qorqbot supplies the tool, the routes and the card.
   The values reach `accept` the same way from the owner's card and from Ordubashy's hand-in.
   - Values that the extension refuses leave an extension that was `ready` as it was: its saved values and its status
     stay, and the refusal is raised with the extension's note and the code `extension_key_refused`. An extension that
     was not `ready` becomes `needs_attention` with that note.
   - **Sign-in as a second way in.** With `setup.sign_in` in the manifest, `KeySetup`, the ready-made handler for set-up
     kind `key`, takes a sign-in adapter from the extension's code: `KeySetup(folder, fields, check, sign_in=adapter)`.
     The adapter has `start(return_url) -> (open_url, pending)` and `finish(code, pending, return_url) -> values`.
     `values` are the field values to save, such as `{"key": ...}`. Both may raise `DomainError` with a sentence. The
     extension's own `check` then judges the values and they are saved exactly as typed values are.
   - `KeySetup` keeps one sign-in that is open: `{pending, return_url, started_at}`, in process memory only. A new start
     replaces it. A finish takes and clears it before anything is checked, so every finish attempt uses it up. A finish
     is refused with "This sign-in has expired. Start it again." when none is open, when the return address is not the
     one the sign-in started with, or when more than 15 minutes have passed. The 15 minutes are taken from OpenRouter's
     behaviour today. A code is 8 to 2048 characters without spaces.
   - A saved key (typed or handed in), a disconnect and a cancel all end an open sign-in, so a late callback can never
     replace a key that was set another way.
   - The owner's card has two more actions, `sign_in` and `sign_in_finish` (the owner only, no Signoff). Qorqbot
     computes the return address itself: the dashboard's own origin as the request came to it, and a slash. `sign_in` is
     answered with the card's entry and `open_url`, which is in that answer only and is never stored; the status is
     `setting_up` while the sign-in is open. The dashboard keeps the extension id in the tab's session storage and
     goes to `open_url`. Back on the dashboard with `code` in the address, the tab that started the sign-in removes
     `code` and `state` from the address, hands the code over with `sign_in_finish` and shows the result on the card.
     The status is `ready` once the key is saved. Ordubashy's `extensions_setup` offers no sign-in.
   - **Pairing.** For set-up kind `pairing` the card's `start` begins the linking and answers `setting_up`; the status is
     `ready` once the scan is done. An extension whose manifest lists `setup.fields` shows them on the card while the
     status is `not_set_up`; the values reach `accept` as a key's do (and a key's rules about secrecy apply to them), and
     the card shows the code from then on. The handler's `image` is the current code as a PNG, which Qorqbot serves only to the
     owner's card, at `GET /api/root/connections/<id>/image` (404 when there is none). The scan and the end of the code
     happen outside any request, so the card posts the action `refresh` every five seconds while the status is
     `setting_up` (and once when it opens in that status): Qorqbot asks the handler for its status and stores it as any
     action's outcome is stored. `refresh` exists for set-up kind `pairing` only. A code that runs out sets the status back
     to `not_set_up` with a note that says so, and the extension's helper stops; nothing reconnects by itself. Ordubashy's
     `extensions_setup` starts a pairing and never receives the image.
7. Nothing of set-up that is secret (a key, a code image, its file path) appears in a tool result, a log, the action
   log or a stored plan. A key Ordubashy hands in is held in memory only, until it reaches `accept` or a minute has
   passed.

**Dormancy**

8. Being selected at start reads no key, starts no process and contacts nothing. Qorqbot loads the code by running
   only its factory. A fault in an extension's code at start leaves Qorqbot running: the extension shows as needing
   attention, and nothing of it is registered.
9. Background work runs only while the status is `ready` and the extension is on for at least one agent. An extension
   whose manifest says `runs: always` is the exception: its services run while it is loaded and `ready`, whatever the
   agents (its set-up kind is `none`, so it is `ready` at once). It declares no tool, so no agent has anything of it to
   switch.

**Storage**

10. Keys and data go under `private/extensions/<id>/`, written through Qorqbot's private-file helpers.
11. Database tables are allowed. Their names start with `<id>_`. An install or update only creates new tables; it never
    changes or drops an existing one. An extension's statements may create only tables, indexes and triggers named
    `<id>_...`; an index, a trigger or a foreign key may reach only the extension's own tables. A trigger body may only
    insert into, update, delete from and select from the extension's own tables, with SQLite's built-in scalar
    functions; table-valued functions such as `json_each`, other tables and `sqlite_master` are refused.
    - The code declares its tables with `tables()`, which returns storage contributions. `storage()` stays refused.
    - The tables are kept in the database's own record of what each extension made, so Qorqbot classifies them for the
      history export itself: they are private and never exported. An extension gives no `history()` of its own for them,
      which would name the same tables a second time.
    - Qorqbot makes them at the first start that loads the code, or, for an install or update, before the new folder is
      moved in. The new statements are first tried against the rows already there and undone again; statements that do
      not fit cost nothing. Then the database is copied, once for a start however many extensions it makes tables
      for, and once for an install or update; each extension's tables are made in one transaction, together with the
      database's own record of what that extension made.
    - An update may only add tables, indexes and triggers after its earlier statements, and every table it made keeps
      its settings. An update that changes them fails and the installed version stays.
    - Tables that cannot be made at a start leave the extension `needs_attention` and Qorqbot starts. What a person
      reads about it is one plain sentence; which statement and which rule is in the service log and in the checker's
      output.
12. Removing an extension keeps its private part unless the owner asks for it to be deleted. Its tables, their rows and
    the database's record of them stay either way. Whether "Remove and delete its data" also deletes the tables is not
    decided ([section 15](#15-decisions-and-open-points)).

**Dashboard**

13. The Connections card is drawn by Qorqbot from the manifest and the status. An extension ships dashboard files only
    for something the card cannot show, such as how its approval card looks.

**Packages**

14. Packages the code needs and Qorqbot does not carry come with the bundle as wheels, pinned in
    `code/constraints.txt` and given to the bundle builder; the folder itself holds none.
    - They must fit the Qorqbot they are installed into: its Python and computer, none of them a package Qorqbot itself
      has, and every requirement of the code (`code/pyproject.toml`) and of the wheels met, extras included. A version
      that is there counts, pre-release or not.
    - The bundle builder refuses a wheel built for another platform than the bundle's: the platform tag in its file
      name must name the bundle's system and processor, or be `any`. Which Python, which C library and which system
      version a wheel needs is judged at the install.
    - At an install or update they are judged and unpacked into `deps/site/`, and judged again at the start that applies
      the change. A wheel that does not fit fails the change. A folder with wheels that were never unpacked is refused.
      After an app update, packages that no longer fit make the extension `unsupported`.
    - On the import path every extension's `code/` comes before every extension's `deps/site/`, and both come after
      Qorqbot's own packages, which always win.
    - One Qorqbot holds one version of a package across all extensions. An extension that brings another version than a
      loaded extension is refused, with a sentence that names the package, both versions and the other extension.
    - A name inside a bundle or a wheel may not leave its folder on any computer: no root, no drive, no `..`, no colon,
      and no part that ends in a dot or a space. The writer checks each place again as it writes.
    - A fault while judging never stops a start: it becomes a sentence on that extension, and an unexpected one is
      logged.

**Files for the owner**

15. Rule 10 keeps an extension's own data private; a file meant for the owner, such as an export, is saved with
    `runtime.extension_exports(<id>).save(agent_id, name, data)`. It goes into the calling agent's own folder under
    `exports/<id>/`, never replaces a file, and the answer's `url` and `markdown` are a file-viewer link the agent can
    give the owner in chat.

**Routes**

16. **Owner routes.** The code part may declare `owner_routes()`: `OwnerRoute` values, as an extension of today's kind
    does, for `GET` and `POST` at `root/extensions/<id>/...`, handler `(api, request, actor, request_id)`. A folder whose
    routes are of any other form (another method, a path outside its own `root/extensions/<id>`, an empty or non-text
    segment, a handler that cannot be called, or one path and method declared twice) is refused when the code part is
    loaded. Qorqbot wraps every such handler: a request with an `Authorization` header is refused, the caller must be the
    human installation owner, and while the extension is not `ready` the answer is `operation_unavailable` with "This
    extension is not set up." The dispatch's Origin and CSRF checks apply to the route as to every owner route. Routes
    of today's extensions are not wrapped.

**Parts of the declaration**

17. **Parts of the declaration.** Besides its tools, the code part may give Qorqbot the members below, each as an extension
    of today's kind does. Each is checked against its guard when the code part is loaded, and a folder whose member breaks it
    is refused: it shows `needs_attention` with a sentence that names the member, and every other extension goes on as it
    was. An extension's *own operations* are the tools its `catalog()` declares, all of which start with `<id>_`. The last
    column says when what the member gives counts. Any member of the declaration that is not in this table is refused, as
    before.

    | Member | Guard at load | Counts |
    | --- | --- | --- |
    | `policy_rules()` | A map from own operations to rules that can be called | Always: a rule only restricts |
    | `global_discovery_operations()` | Own operations only | While the extension's tools are listed (as for every tool) |
    | `global_capabilities()` | Lowercase names, each once, none that Qorqbot or another extension has | Always |
    | `private_signoffs()` | A map from own operations to checks that can be called, so a check is asked only for the Signoffs of its own operations. `private_signoff_tables`, declared beside the hook, names the tables the checks read; `None` (the default) keeps no count of the Todo board | Always: an old Signoff stays private |
    | `signoff_outcomes()` | A map from own operations to readers that can be called | Always |
    | `operation_guidance()` | A map from own operations to texts that can be called | Always (the text reaches an agent only while its tool is available) |
    | `error_statuses()` | Each code starts with `<id>_`; each status is 400 to 599 | Always |
    | `assets()` | An `Assets` value whose folder is inside the extension's own folder. The files are served only at `/extensions/<id>/assets/<name>`, by name, never from outside that folder | Always, so the set-up card has them |
    | `sources()` | Each source and each typed reference is the id or starts with `<id>_` | Stored events stay visible always; `targets`, which makes new events, gives none until the extension is `ready` |
    | `mail_accounts()` | No account id, given or derived from the address, that another account of any extension has | Only while `ready` |
    | `calendar_providers()` | Each connection type is the id or starts with `<id>_`; `sends_invitations` is true, false or null (default `null`) saying whether the provider tells guests of changes | Only while `ready` |
    | `native_connections()` | Each `name` and `server` is the id or starts with `<id>-` or `<id>_` | Only while `ready` |
    | `owner_input_sources()` | Each input type is the id or starts with `<id>_`, and each source has `association`, `references`, `authorize`, `reconcile`, `record`, `evidence` and `owner_predicate` | Always: an owner input already stored stays readable, so a receipt, a piece of evidence or a wake that comes later still resolves |
    | `owner_notifications()` | `None`, or one transport with a `publish` method, and at most one extension may give one | Only while `ready`: a reminder for the owner stays pending and visible as it does without a transport |
    | `reply_notifications()` | `reply_notification_tables`, declared beside the hook, names only the extension's own tables or tables of Qorqbot, never another extension's; `None` follows every write | Only while `ready` |

    "Only while `ready`" is the status the Connections card shows: an extension that is not set up, is set up halfway,
    needs attention or cannot run here gives nothing, and it is asked again at each use, so a change of status needs no
    restart. Qorqbot reads `policy_rules()`, `global_capabilities()`, `operation_guidance()` and
    `global_discovery_operations()` into the operation registry together with the extension's tools, once its `install`
    has succeeded; an extension whose install is refused gives none of them.

    `history()` is not taken from an extension: its own tables are recorded tables, which Qorqbot already keeps out of the
    history export (rule 11), so a classification of its own would name them a second time.

**Contact times**

18. An extension's code asks when there was last contact with an email address, a phone number or a WhatsApp chat through
    `runtime.contact_times.latest(extension=..., addresses=..., since=...)` (`qorqut.extension_contacts`), from a tool's
    `external` phase or its own background service, outside any database transaction. The caller must be a loaded
    extension that is `ready`. It needs no `requires.extensions`: which channels are connected is up to the owner.
    - It answers, for each address the caller gave, the newest contact at or after `since`, in either direction, with the
      source that has it, and lists the sources that could not read in `unavailable` with a code. One source that fails
      never fails the others.
    - It never answers a text, a subject, a name, an id, a count or an address the caller did not give. Nothing about
      people or addresses is logged.
    - A source calls `runtime.contact_times.provide(<its extension id>, read)` in its `install` and is asked only while
      its extension is `ready`. Qorqbot's own calendars are the source `calendar`: an event that has ended and was not
      cancelled, has at most 20 attendees, and in which the owner took part (as its organizer or an attendee, without
      declining) is contact, at its end, with its organizer and each attendee who did not decline.
    - Addresses are made with `qorqut.extension_contacts.address(kind, value)`, of the kind `email`, `phone` or
      `whatsapp`. A phone number needs its country code, written with `+`. A `whatsapp` value is a chat id:
      `<digits>@lid` is a `whatsapp` address, `<digits>@s.whatsapp.net` is the `phone` address with those digits, and a
      group is none.

**Measured values**

19. **The quiet field write.** A value an extension's own background service measures, such as a date, is stored on a
    record of its own record type ([section 9](#9-record-types)) with
    `runtime.record_fields.set(extension=, project_id=, task_id=, values=)`; `project_id` is None for Global. It opens its
    own transaction and answers True when something changed; an equal value writes nothing. The value is checked and
    written as by any Task write, but it is not work: no inbox event, no thread entry, no wake-up of anyone and no end of a
    snooze. The extension is loaded and `ready`, the record is of a type it declares and each field is one that type
    declares (otherwise `forbidden`; `not_found` when there is no such record). A value of the wrong type is refused, None
    included, so a stored date cannot be cleared this way. What an agent or the owner should notice is a Task write, not
    this.

## 11. What Qorqbot provides for every extension

An extension author writes none of the following.

| Piece | What it does |
| --- | --- |
| `extensions_list` | Every extension with kind, version, status, note and which agents it is on for |
| `extensions_install`, `extensions_remove` | For downloadable extensions: Ordubashy's ask, held for the owner on an approval card. After approval Qorqbot downloads the bundle, restarts once and applies the change |
| Install, update and removal | The bundle check, the staged change, one restart for each change, a backup of the folder that is replaced or removed, and the result in one sentence |
| `extensions_setup` | Status, start, give, cancel. While the extension is not set up, status and start give the set-up guide and, for `key`, the fields to hand in. Give hands in the values of a `key` set-up. Start opens the set-up step on the owner's Connections card |
| `extensions_switch` | On or off for an agent |
| The Connections card | One card per extension in Settings > Connections: name, summary, status, the set-up step, on and off |
| Private storage | One private folder per extension and helpers to read and write it |
| Files for the owner | One save step (`runtime.extension_exports`) that puts an extension's file in the calling agent's folder under `exports/<id>/` and answers a file-viewer link. The owner previews and downloads it in the viewer |
| Paid lookups | One door (`runtime.paid_lookups`) through which an extension's code buys an outside lookup through another extension, such as treg, without ever holding its key. Its `params` is the tool's inputs as an object or a list, and the answer names `upstream_failed` when the provider refused the request. The answer also names `refused` and, in `error`, the provider's own short word for a refusal. The provider applies its ceiling and records every call. Its `state` answers whether a lookup can be bought now, the remaining balance and the most one lookup may cost, and buys nothing |
| Contact times | One door (`runtime.contact_times`) through which an extension's code asks when there was last contact with an address it already has, over the connected channels and Qorqbot's calendars. It answers who and when, nothing else ([section 10](#10-the-code-part), rule 18) |
| The index of downloadable extensions | One file next to the app, written for each app release: for each extension its id, version, name, summary, app versions, platforms, set-up kind and required extensions, and for each bundle its platform, address, checksum and size |
| Hooks and nudges | Reads every switched-on extension's `hooks.yaml` and delivers the texts at the five points |
| Record types | Reads every installed extension's `records.yaml` |
| The pane tab | Draws the `workspace` declaration's lists of the extension's own record types, by project, from `tasks_records_list` ([section 6](#6-the-manifest)). The extension ships no dashboard code |
| The checker | [Section 12](#12-the-checker) |

`extensions_setup` is Ordubashy's: the owner sets up on the Connections card, the only place to sign in or scan a code.
`extensions_list` and `extensions_switch` are Ordubashy's and the owner's, and the Learning Applier may read the list.
`extensions_install` and `extensions_remove` are Ordubashy's alone and are always held for the owner's approval; the
owner installs, updates and removes on the Connections card. None of the five reaches an agent while no extension is
installed and the index offers none. The list and the card show extensions under this contract only, with the index
entries that are not installed.

## 12. The checker

One checker reads an extension folder and refuses it when a rule is broken. It runs in CI, when a bundle is built, and in
the installer.

What exists of it today is `qorqut/extension_contract.py`. Reading files only, it checks rules 1 to 4, 6, 7 and 14, and
the workflow files. With `--load` it also loads the code part, in a process of its own that ends by itself and answers only
data, and checks rule 5 (the tool names), rule 8 and rule 10. Qorqbot runs it at start on every extension folder it
finds: a folder that breaks a rule is not loaded and shows in the list as `needs_attention` with the broken rule as its
note. The bundle builder runs it on the folder with `--load`, so a bundle whose code does not load is not built. Qorqbot
runs it again on a downloaded bundle before the change is staged, and on the staged folder before it is moved in, where
the new code is loaded in a process of its own; code that does not load fails the change. It is not yet run by CI.

Of the rules that need the loaded code or a built bundle:

- Rule 5: the start checks that every tool name starts with `<id>_`, and that every tool `setup.tools` names is one the code declares (the manifest check already holds each to `<id>_` and once). That each tool is covered by a skill's `read_for`
  is not checked.
- Rule 8: checked at start, when the code part is loaded.
- Rule 10: checked wherever the code part is loaded: at start, on a staged folder, by `--load` and by the bundle
  builder. The start and the staged change also compare the tables with what the database already holds.
- Rule 13: the bundle builder leaves `tests` folders out, and a bundle that holds one is refused.
- Rules 9, 11 and 12 are not checked.

To check a folder by hand:

```
python -m qorqut.extension_contract [--load] <folder> [<folder> ...]
```

It prints one line for each broken rule. A complete example folder that passes is
`qorqut-code/app/tests/fixtures/extension-contract/network`; `tablenote` beside it is an example with a table of its
own.

Three more rules keep the names of extension tables and of Qorqbot's own tables apart
(`qorqut-code/tools/distribution/extension_names.py`). They are rules for us at release time, not limits for an owner.

- (a) No table, index or trigger of Qorqbot, or of an extension that comes with it, has a name that starts with
  `<id>_` for an id ever published in an index.
- (b) A new id is refused when such a name already starts with `<id>_`. The bundle builder and `--load` check this.
- An id is refused when it is another published id, or the id of an extension that comes with Qorqbot, followed by
  `_` and more. The index builder checks this; the bundle builder and `--load` check it against the ids of the
  extensions that come with Qorqbot.

Rule (a) is a command that needs the released index files. No release keeps them yet, so nothing runs it. An installed
Qorqbot has no list of these names or of those ids, so `--load` there says that the id was not checked against them. A
copy of Qorqbot's source that leaves out the package of an extension that comes with it leaves that extension out of
these checks and says so in one line.

1. The folder name equals `id`, and the id has the allowed form.
2. The manifest has every required field and no unknown one.
3. `delivery`, `platforms`, `setup.kind`, `runs` and `agents` hold allowed values; a role is one of Qorqbot's role ids.
   `runs` is `always` only with set-up kind `none` and, once the code is loaded, only when the extension declares no tool.
4. Every skill has its three front-matter lines, its id starts with the extension id and is not the id of a skill that
   ships with Qorqbot, its `read_for` names no token that covers a tool Qorqbot ships itself, and its files pass the
   rules Qorqbot has for every skill.
5. Every tool name starts with `<id>_`, and every tool is covered by one skill's `read_for`.
6. Every `hooks.yaml` entry has a known point, a text file under `instructions/` that exists and is not empty, and
   only known conditions, given only where a condition is allowed ([section 8](#8-hooks-and-nudges)). `setup.guide` is
   given only with a set-up kind other than `none` and names such a text file too; no entry needs to name it.
7. Every record type has a known base type, known field types and a unique id.
8. The factory loads and returns a declaration whose id equals the manifest id.
9. A test shows the extension is dormant when selected: no key read, no process, no outside request.
10. Table names start with `<id>_`.
11. No file of the default download names a downloadable extension.
12. The version is higher than the last released one when any file changed.
13. A bundle holds no `tests` folder.
14. A `workspace` declaration has a `name` of 1 to 40 characters and one to four `lists`; each list has an `id` of
    lowercase letters, digits and underscores, once, a `label` of 1 to 40 characters, a known `icon`, and one to eight
    record type ids, each declared in the extension's own `plugin/records.yaml`.

Beyond the numbered rules it checks that a workflow's id equals its file name and refers only to its own extension, that
the plugin part loads as a package of the agentic layer, and that the folder holds no symbolic link. The code that reads
`hooks.yaml` and `records.yaml` for the checker is the same code Qorqbot reads them with while running; whatever the
files hold, it reports a problem and never fails.

## 13. What exists and what is to build

| Piece | State on `dev` |
| --- | --- |
| Code loaded at start through the `Extension` declaration | Exists |
| Built-in and dormant, set up by asking Ordubashy | Exists: for treg, OpenRouter, Slack, WhatsApp, Google, Fastmail and Telegram, all under this contract |
| Installer for a stopped installation (adds code, tables and the plugin text) | Exists; accepts no extension by name any more (every extension of today is a built-in folder), terminal only |
| Removing an extension | Exists for a downloadable extension under this contract. Not for today's extensions |
| App update on an installation with a downloaded extension | Goes ahead for an extension under this contract: one that no longer fits shows as `unsupported` and keeps its folder and data. No extension of today is installed from a bundle file any more |
| The agentic layer's `plugins` area, with history | Exists |
| Finding extension folders at start, with a status for each | Exists for folders that hold an `extension.yaml`. Index entries with no folder show as `not_installed`, or `unsupported` |
| The plugin part copied into the agentic layer, kept in its history | Exists |
| On and off per agent, with the session restart | Exists; switched by the owner or by Ordubashy |
| The code part of an extension loaded from its folder | Exists for tools, services, the set-up handler (a key set-up may have a sign-in), tables, owner routes and the members of rule 17, which include the three an extension needs for its owner's side: `owner_input_sources()` (the owner's messages of one input type), `owner_notifications()` (the one transport an owner reminder goes to) and `reply_notifications()` with `reply_notification_tables` (the reply cards of the attention queue); treg uses the tools, the key set-up, its private folder and its table of bought lookups, and offers the paid-lookup door. A code part that uses any other part of the declaration, `history()` among them, is refused until that is built |
| Packages an extension brings | Exist: judged against the running Qorqbot, unpacked at install, one version across extensions. A download over HTTP from the same computer is tested. Not tried yet with a download from another computer, nor on a Mac or Windows disk |
| Tables of an extension's own | Exist: declared by the code, made at a start or before a staged folder is moved in, recorded in the database, read wherever the database is opened (start, upgrade, app update, recovery), kept over a removal. Not built: deleting them, which waits for the owner's decision; changing or dropping a table in an update, which the contract forbids |
| Skill discovery line and the skill-read gate | Exist |
| Approved Learning Applier proposals being applied | To build; nothing is applied today |
| The manifest and the generated files | The manifest is read and checked. The agentic-layer package manifest is generated, the Connections card is drawn from it, and the bundle and the index entry are built from the folder |
| The `extensions_*` tools | Exist: list, set-up, switch, install and remove. The owner's Install, Update and Remove are on the Connections card |
| Ordubashy's hand-in of a key, and the set-up guide | Exist: `give` of `extensions_setup` for set-up kind `key`, and `setup.guide`, checked by the checker and at start, given with status and start |
| The Connections card drawn from the manifest | Exists for the set-up kinds `none`, `key` (a `key` extension may also offer a sign-in, `setup.sign_in`), `pairing` (the card shows the code, or the link an extension hands out instead of one, and refreshes it every five seconds, and offers Cancel while linking and Disconnect once linked) and `sign-in` (the status, the first paragraph of the set-up guide, Disconnect when ready or needing attention and Cancel while set up is under way; the sign-in itself is made through the extension's own tools); every extension that ships with Qorqbot has its card drawn from its manifest: treg, OpenRouter, Slack, WhatsApp, Google, Fastmail and Telegram |
| One private folder per extension | Exists for extensions under this contract; treg keeps its key set-up and its lookup ceiling there, Google its connection, its pending connect and its approval. Each of today's extensions picks its own files |
| Files for the owner | Exists: the save step. No extension uses it yet |
| Hooks and nudges list | Exists for extensions. Qorqbot's own points, about thirty, are still written separately |
| Record types | Exist. A record is a Task of the type's base with `record_type` set and its extra values as custom fields. The Type editor, the CRM row form, `tasks_create`, `tasks_update` and `crm_entries_add` take it, and `tasks_list` filters by it. No table |
| The index of downloadable extensions | Qorqbot reads the file next to the app. One command, `tools/distribution/extension_release.py`, builds the bundles of the given extension folders and writes the index of them. No release step runs it yet, so no release carries an index, and nothing puts the bundles where installations download them |
| The checker | Exists in part ([section 12](#12-the-checker)); Qorqbot runs it at start, at a bundle build and on a downloaded bundle |

## 14. Where today's extensions differ

Bringing these under the contract is a separate job.

| Extension | Difference |
| --- | --- |
| All but treg, OpenRouter, Slack, WhatsApp, Google, Fastmail and Telegram | No manifest. Each is named by hand in up to thirteen core files |
| Google | Under this contract since December 2026 (set-up kind `sign-in`, one built-in folder with a manifest, a plugin part and `code/`): Ordubashy's own tools make the connection (they are named in `setup.tools`, so he has them before Google is ready), and the status comes from the files of its private folder. Its seventeen Gmail tools were `gmail_*`; a table of retired names (`qorqut/retired_operations.py`) keeps an old name working where it is stored (a Signoff plan, a queued job, a call, a saved agent profile) |
| treg | Under this contract since 27 November 2026: one built-in folder with a manifest, a plugin part and `code/`, found at start. Its tools reach no agent before it is set up, which is accepted ([section 15](#15-decisions-and-open-points)) |
| WhatsApp | Under this contract since December 2026: one built-in folder with a manifest (set-up kind `pairing`), a plugin part and `code/`. Reading is the host's tool `whatsapp_read`, opening one received file is `whatsapp_media`, no tool server of its own. Its tools reach no agent before the phone is linked |
| iMessage | Under this contract from the start (December 2026): one built-in folder for `platforms: [mac]` with a manifest (set-up kind `pairing`, with no code to scan: `start` checks what macOS allows), a plugin part and `code/`. It imports WhatsApp's shared modules (`requires.extensions`) in `install`, because the code of one extension may be loaded before another's |
| All with agent text | The text is kept away from the code, in `qorqut-agentic/.../source-instructions/<name>` |
| OpenRouter | Under this contract, as treg is: one built-in folder, with a manifest, a plugin part and `code/`. Its key can still be set by Ordubashy through Global Settings (`settings_set`, setting `extension_key`), where agents can read it, and the owner signs in with OpenRouter on its card instead of typing a key |
| Slack | Under this contract, as treg is: one built-in folder, with a manifest, a plugin part and `code/`. Its set-up is the generic key set-up of two secret values (the Slack app token and user token), which Ordubashy makes in the agent browser and hands in with `extensions_setup`, or the owner types on its card. Reading and sending are its own operations on the central tool server; only direct messages and mentions wake Ordubashy, through a listener that runs only while Slack is ready and switched on for an agent |
| Email engine | Under this contract since December 2026 (`mail`, one built-in folder with `runs: always`, set-up kind `none` and no tool): its two services, `mail_engine` (the engine as a child of the service, restarted with a backoff) and `mail_arrivals` (the writer of the new-mail inbox note), run whenever it is loaded, and the new-mail inbox source `mail_arrivals` is its own. Its private files are in `private/extensions/mail/`. Google lists it in `requires.extensions` |
| Fastmail | Under this contract since December 2026: one built-in folder with a manifest (set-up kind `key`, one secret field, the API token), a plugin part and `code/`, which needs the email engine's package (`requires.extensions`). Its twenty `fastmail_*` tools reach no agent before the token is given; the account is handed to the built-in email engine through `mail_accounts()`, and its tools speak to the engine's `/accounts/<id>` routes. It has no arrival source of its own. Paper's sender routes still need an engine of its own: `route_client()` answers only when the optional private file `external-engine.json` names one |
| Telegram | Under this contract since December 2026: one built-in folder with a manifest (set-up kind `pairing`, one secret field, the bot token from @BotFather, and its own `telegram_setup` tool for Ordubashy), a plugin part and `code/`, and its nine `telegram_*` tables declared with `tables()`, which the host classifies itself and keeps out of the history export (before the adoption they are kept out by its frozen storage). A new installation is set up in one private chat with the bot, which carries Ordubashy, Signoffs and urgent notices; an older one keeps its forum group with three topics or its three separate chats. A store made while it was a host extension moves over once, offline (`python -m qorqut.migration.telegram_tables`), and a selection entry that still names it is carried over at the first start. Its tools reach no agent before it is set up |
| All public ones but treg, OpenRouter, Slack, WhatsApp, Google, the email engine, Fastmail and Telegram | The folders are in the main repository, under `qorqut-code/extensions/<id>`; there is no extensions repository. The code package sits directly in the folder, not under `code/`. Their tests are in `qorqut-code/app/tests/` |
| Paper | Outside this publication repository; installed by hand |

## 15. Decisions and open points

All dates are 26 November 2026, unless a point or a heading gives its own.

**Decided by the owner**

1. Words: an extension is the whole add-on; the plugin is its part in the agentic layer.
2. The aim is this contract and the foundation under it, not any single extension.
3. Extensions live in one repository, a folder each. Those kept outside this publication repository keep the same shape.
   The owner chose this over a repository per extension and over folders in the main repository.
4. There are two kinds, built in and downloadable. Which kind an extension is, is the owner's decision alone, for each
   extension. A restart to install, update or remove a downloadable one is acceptable.
5. Code comes only from us.
6. Ordubashy installs, sets up and switches extensions on the owner's request. He edits nothing in an extension and
   writes no extensions of his own.
7. An approval card comes before a downloadable extension is installed. Switching on or off has no card.
8. The Learning Applier has control of everything in the agentic layer, the plugin part included.
9. Hooks, nudges and notes on tool results go through one interface. On a tool that is not its own, an extension adds a
   note only.
10. An extension may add record types based on existing ones, without new code.
11. An update overwrites local changes to the plugin part.
12. The code folder is named `code`. Tests are not sent to users.
13. No size limit is made up for this contract. Draft 1 had limits on the length of hook and nudge texts and of
    `summary`, and a shortest `every`; they are removed. Limits that Qorqbot already applies are named as such.
14. Bringing today's extensions under the contract is a separate job.
15. An agent created later, of a role the extension is on for by default, has the extension from its first session.
16. A record type from an extension can be used in every project. There is no scoping.
17. Where the texts due at one point do not fit, the rest goes to a file and the agent is pointed to it.
18. A `stop` text holds only a turn that a message started.
19. A timed nudge wakes an agent that is asleep.
20. The approval card for an install or update is short: name, version, the one-line summary, and that Qorqbot restarts
    once.
21. The approval card for a removal has two buttons: "Remove", and "Remove and delete its data".
22. An app update goes ahead when an installed extension no longer fits the new version. That extension stays installed
    and shows as `unsupported`.
23. 27 November 2026: Ordubashy may hand in a key, and an extension may ship a set-up guide that reaches him before its
    set-up is done.
24. December 2026: Ordubashy may wire his own connections himself. An extension names the tools that set it up in
    `setup.tools`, and they are the coordinator's in every status ([section 10](#10-the-code-part), rule 5).
25. December 2026: the email engine package runs "Always while installed". Its manifest says `runs: always`
    ([section 6](#6-the-manifest)); its services need no agent ([section 10](#10-the-code-part), rule 9).

**Built and put to the owner, who has not answered yet**

1. The owner's own click on Install, Update or Remove on the Connections card makes no approval card.
2. A proposal the owner changes before approving it (here: "Remove and delete its data" on Ordubashy's removal card) is
   no longer told to its proposer as "conflicted". The proposer gets the result of the replacement. This holds for every
   proposal the owner changes, not only for extensions.
3. After a plain removal, installing again brings the kept set-up back without asking the owner again.
4. A removal forgets for which agents the extension was switched on or off.
5. Tables of an extension's own, four questions put to him. Built for now, each in one place: "Remove and delete its
   data" deletes the private part and keeps the tables; kept data is deleted by installing again and removing with
   "delete its data", which today still keeps the tables; a built-in extension gets its tables at the first start that
   has it, before it is set up; the database is copied in full before a start makes tables, and every copy stays.
6. 27 November 2026, built on decision 23, not chosen by the owner: Ordubashy hands in a key with the action `give` of
   `extensions_setup`.
7. 27 November 2026, likewise: the guide is named in the manifest by the field `setup.guide`.
8. 27 November 2026, likewise: a typed value is kept out of every record Qorqbot makes of the call. No plan, stored
   arguments, database table, action log, receipt, Signoff, tool result, note, error or log line holds it; only the
   extension's private folder keeps it.
9. 27 November 2026, likewise: signing in and scanning a code stay the owner's, on the Connections card. Ordubashy hands
   in only the values of a `key` set-up.
10. 27 November 2026, likewise: Ordubashy's hand-in of a key has no approval card.

**Written into the draft and shown to the owner, who did not object**

The owner's word changes any of these.

1. Connecting an account has no approval card of its own: the owner's step on the Connections card is the approval, as
   with WhatsApp today. The owner had earlier agreed to a card before connecting an account.
2. Removing a downloadable extension shows an approval card. Its private part and tables are kept unless the owner asks
   for them to be deleted.
3. Background work stops when the extension is off for every agent, and the connection is kept.
4. The Learning Applier may change `hooks.yaml` and `records.yaml` as well as texts, each change after the owner's
   approval.
5. On and off is for each agent.
6. Record types may be based on `task`, `story` or `customer`, not on `email`.
7. The four tools are named `extensions_list`, `extensions_install` / `extensions_remove`, `extensions_setup` and
   `extensions_switch`.
8. A downloadable bundle is trusted by a checksum taken from the index published with our release.
9. Switching an extension on or off for an agent restarts that agent's session. The conversation continues and the
   agent is told in one line what changed. Qorqbot keeps running.
10. A folder that breaks the contract shows in the list as needing attention, with the reason. Nothing of it reaches an
    agent.
11. A switch made before the extension is ready is kept. The agent gets nothing of the extension until it is ready.
12. A record of an extension's type can be created by hand in the dashboard and by agents, and its type can be changed
    afterwards. The extra values stay on the record.
13. The plural of a record type is carried for agents. The dashboard has no new list by type.
14. The list and the Connections card drawn from the manifest show extensions under this contract only. Today's
    extensions keep their own cards until they are brought under it.

**Written by the builder and not ruled by the owner, 27 November 2026**

1. treg's tools reach no agent before it is set up. Under the contract Qorqbot gives an extension's tools only while it is
   `ready`, so `treg_search` and `treg_tool_get` no longer work without a key. The builder accepted this rather than add a
   way round it.
2. treg's lookup ceiling moved from its selection entry in the installation configuration to the optional file
   `settings.json` in treg's private folder (`{"lookup_ceiling_usd": 0.25}`). The rules are the same but for the
   default, now 1.00 US dollars (it was 0.10): at most 1.00, an agent can only lower it for one call. The file is read
   when a call needs it, never at start; a missing file means the default and a file that cannot be read or holds a
   value outside the rules is refused with one fixed sentence at the call.
3. An installation made before treg came under the contract is carried over by its launcher. The key in `config/treg-key`
   becomes the set-up's saved value in treg's private folder when it can be read privately, an own ceiling in the old
   selection entry becomes `settings.json` there, and every selection entry that names the old factory leaves
   `config/extensions.json`. The new files are written first and keep the private-file rules (folders 0700, files 0600).
   The old key file is removed only once `setup.json` holds a key; otherwise it stays exactly as it is and the next start
   tries again. No key is printed, logged or put into an error or a note. The installation starts and updates without
   being refused for treg; treg shows as `ready` when a key was there and `not_set_up` otherwise, and nobody sets it up
   again. Nothing in the carry-over raises: a folder that is not private, a selection that cannot be read and a write
   that fails stop what they can and say so in one fixed line. The old `qorqut_treg` package of that download does not
   stay importable in place of the folder's code: the updater's switch (`native_update.main`) renames `runtime/` to
   `.previous-runtime/` and moves the staged runtime in, so the old environment, with any such package, is never on the
   new runtime's path, and a new preparation builds no treg wheel. The `qorqut_treg` name an old configuration entry uses
   is accepted by the update step only so that such an installation can update.
4. An extension buys an outside lookup only through the paid-lookup door (`runtime.paid_lookups`), and only under treg's
   ceiling. It never holds treg's key; the door hands its request to treg, which applies the ceiling and the key.
5. The door does not look at the per-agent switches of treg. The caller's own switch decides which agents reach the
   caller's tools, and treg's ceiling still limits every lookup the caller buys.
6. Every lookup bought through the door is recorded in treg's own table, `treg_calls`: the caller, the agent, the tool,
   the ceiling, the cost and the outcome, without the inputs or the answer. A record that cannot be written is logged by
   kind only, and the answer is still returned.
7. An extension buys from a tool's `external` phase or from its own background service (section 10, rule 9), never
   inside a database transaction. A service buys on behalf of the agent whose tool call started the work: the context it
   passes carries that agent's id in `agent_id`, and that is the agent `treg_calls` records. Several purchases may run
   at once; each is limited by the ceiling and recorded on its own.

**WhatsApp (December 2026)**

1. WhatsApp's tools reach no agent before the phone is linked, as for treg: `whatsapp_read`, `whatsapp_media` and `whatsapp_send`
   are listed only while WhatsApp is `ready`. Linking stays possible on the card and through `extensions_setup`.
2. A linked phone counts as `ready` while the app still finishes the setup by itself (the sending secret, the account
   reference, the send worker and Ordubashy's grant); until that is done a send is refused with the fixed sentence that
   says WhatsApp is not set up.
3. Disconnect stops the helper and moves the session, the message index, the binding, the sending secret and the setup
   marker into `disconnected-<UTC time>/` in WhatsApp's private folder. Nothing is deleted, a later link starts clean, and a
   send approved before is refused with nothing sent. The helper has no logout of its own, so the note tells the owner to
   remove the linked device on the phone (Settings, Linked devices).
4. An installation made before the contract is carried over by its launcher: the binding, the secret, the marker and the
   helper's data folder move into `private/extensions/whatsapp/` by one rename each, so they keep their modes and a linked
   phone stays linked; the old selection entry is removed. Nothing is moved while the helper still holds its lock.
5. The card's action `refresh` stores a pairing's end as it happens (the scan, an expired code). It is for set-up kind
   `pairing` only, and a card nobody has open does not store it: the status is then stored by the next action or the next
   refresh.

**Fastmail (December 2026)**

1. Fastmail's tools reach no agent before the API token is given, as for treg and WhatsApp. Accepting the token also registers the
   program's worker (made active again after a disconnect), gives the configured Ordubashy the `manage_fastmail` grant and hands the
   account to the email engine; disconnecting takes the account out of the engine, takes the grant back and sets the worker inactive.
2. The Fastmail API token lived only in an engine run on its own, so an installation made before the contract starts not set up. Its
   carry-over takes the old selection entry out, writes a marker so the agents that held `manage_fastmail` are switched on by name,
   and keeps the entry's `engine_url` and `admin_token_file` in `external-engine.json` for Paper's sender routes alone.
3. A queued send that names the account by its JMAP id is posted for the account that is connected now, once; one already dispatched
   to the other engine ends as unconfirmed, because that ledger is no longer read.
4. The tools name the account by the engine's own id (`f` and 16 hex characters of the SHA-256 of the JMAP account id); the codes
   `account_mismatch`, `request_conflict`, `sender_identity_denied` and `sender_identity_mismatch` became `fastmail_...`.
5. An instruction layer that recorded Fastmail as a selected extension keeps that selection. Its source is the `code/` folder of the
   folder in the host component of an export, as WhatsApp's is, and the separate component an older export carried is still read
   where a retained update names it. The package's three docs pages leave the layer's metadata copy at the first update.

**Contact times (December 2026)**

1. Any extension that is `ready` may ask the contact-times door about any address it gives. There is no per-agent switch,
   approval or `requires` entry: it learns a time and the source's name, nothing else (section 10, rule 18).
2. A calendar event is contact only when the owner took part, so a meeting in a calendar the owner can merely see is
   not; neither is one with more than 20 attendees.

**Not decided**

1. How the app build takes the built-in extensions from the extensions repository.
2. Which helpers of Qorqbot's code an extension may import.
