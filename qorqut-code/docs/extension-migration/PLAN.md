# Bringing today's extensions under the extension contract: plan

Written 28 November 2026 on the owner's word: "can we start planning out how to migrate existing extensions onto the
new system properly" and "just make a comprehensive plan, outline all qs to me". Nothing is built yet. Nothing here is
decided by the owner unless a line says so.

- Facts behind every line: `facts/1` to `facts/6` in this folder (six inventories, each statement marked read or
  inferred, with `path:line`). Brief the inventories followed: `BRIEF-INVENTORY.md`.
- Code read: `dev` at `a2da9f62` (tree `~/qorqbot-public/worktrees/extension-migration-ref`, read-only), the
  other session's branch `feature/extensions-joined` at `5a05f3ab`, the add-on sources kept outside this repository, and the owner's live
  installation (read-only).
- Tokens = characters / 4.

## 1. Where things stand

| Thing | State |
| --- | --- |
| The foundation (steps 1 to 6, tables) | On `dev` and live since 27 November. No extension uses it on live |
| treg | Converted to a built-in extension under the contract on a local branch of another session (`feature/extensions-joined`, 30 commits, not pushed). The same branch adds: Ordubashy hands in a key, a set-up guide, a paid-lookup door, one command that builds bundles and the index, a wheel platform check, approval above 1.00 US dollars |
| The other eight | Loaded the old way, through `config/extensions.json`. The new registry does not see them |

### The nine add-ons

| Add-on | What it is | On the owner's live installation | In downloads today | Tools | What it uses that the new loader refuses |
| --- | --- | --- | --- | --- | --- |
| treg | Paid lookups with the owner's key | Not installed at all (the deploy script's hand-written list leaves it out) | Inside the app, idle until a key | 4 | Nothing (on the other session's branch) |
| OpenRouter | Voice input and a key status tool | Key set | Inside the app, idle until a key | 1 | Owner routes (voice input calls one), policy rule, error statuses; two set-up ways on one card |
| Cloudflare helper | Three Cloudflare tools for Ordubashy | Selected; **Ordubashy's calls fail since 3 November** (see section 7) | Not in any download | 3 | Nothing; its names do not fit (id `cloudflare_compat`, tools `cloudflare_*`) |
| Google Calendar | The Google connection for the app's own calendar tools | Selected, no Google account connected (retired 23 October) | Inside the app, not selected until a terminal command | 0 of its own | Calendar connection type; sign-in by a terminal helper |
| WhatsApp | Read and send through the owner's phone link | Connected, Ordubashy only | Inside the app, dormant until Ordubashy sets it up | 3 | Tool server of its own (reading), own set-up tool, own approval card files, private approval, policy rule, set-up routes |
| Fastmail | Mail through the email engine | 20 tools; six agents hold the grant | Separate bundle file, installed from a terminal, Linux only | 20 | Nine parts: calendar type, grant, send rule, discovery, card stage, start text, card files, mail reader routes, error statuses. Factory needs settings |
| Email engine | Separate mail service with its own user, port, database and backup | System service on the server | In no download | 0 | Not an extension. Also serves Paper |
| Telegram | Owner's messages, Signoffs and urgent notices in Telegram | On, Ordubashy only | Separate bundle file, Linux only | 7 | Nine tables through `storage()`, tied to core tables; owner reminders, replies, owner input source, policy rule, start text, routes |
| Paper | Bridge to the Paper service | Tool server on ten agents | Not in any download | 4, plus 196 operations of the Paper service | Ten tables named `outreach_*` and `integration_*`, tool server, inbox source, workspace type, card files, routes, an embedded web app |
| Content | Content sessions, a gallery page, eight channel packages | Switched off since 25 November | Not in any download | 14 | Gallery page on its own route, agent file route, inbox source, package validators, one table tied to core tables |

## 2. The main finding

The new loader takes five parts from an extension's code: its tools, its start-up, its background services, its set-up
and its own tables (`CONTRACT_PARTS`, `qorqut/extension_registry.py:179`; the same on the other session's branch).
Today's extensions use about thirty parts. treg shows the path only for an extension that is tools and a key.

So the work has three layers:

1. **Missing pieces** in the foundation, each needed by more than one extension.
2. **Converting** each extension, by one recipe.
3. **Carrying over** installations that already run the old form: the owner's server and people's downloaded apps.

## 3. The missing pieces

"Forbidden" = the contract text says no. "Not built" = the contract allows it or is silent, and the code refuses it.

| # | Piece | Who needs it | State |
| --- | --- | --- | --- |
| P1 | A carry-over that runs at service start, on every kind of installation: old selection entry out, keys and data into `private/extensions/<id>/`, status rebuilt, app update not refused | All nine | Not built. treg's carry-over runs only in the downloaded app's launcher; the owner's server never runs that launcher |
| P2 | Agent text moved out of core into each extension's plugin part | WhatsApp (about 320 tokens), Telegram (about 5,100), Fastmail (about 2,000), OpenRouter (a skill of 640 and an onboarding step of 430), 53 tool-description entries | Not built. The old `imported-<id>` packages in the agentic layer have to give way to `plugins/<id>/` |
| P3 | "Who has it" carried from today's grants to the contract's per-agent switch | Fastmail (`manage_fastmail`, six agents), Google Calendar (`manage_calendar`), WhatsApp and Telegram (Ordubashy only), Paper (role list and a token file), Content (a plugin pin on Atlas) | Not built |
| P4 | The loader takes more parts from a contract extension, each only while the extension is ready | | |
| P4a | Owner routes and error statuses | OpenRouter, Fastmail, Telegram, Paper | Not built |
| P4b | Dashboard files for an approval card: its look, its send stage, and an approval only the owner and one agent see | WhatsApp, Fastmail; Paper's campaign review | Allowed (rule 13), not built |
| P4c | A rule that a tool is always held and no override lifts it; a tool for one role only | WhatsApp, Fastmail, Telegram | Not built. The contract says "held by default" |
| P4d | A connection type for the app's calendar | Google Calendar, Fastmail | Not built |
| P4e | An owner channel: reminders to the owner, replies in the attention queue, the owner's messages as input | Telegram | Not built. Core names Telegram by hand in about thirty places |
| P4f | Inbox sources, item kinds, workspace types, note links, history classes, package validators, guards | Paper, Content | Not built |
| P4g | Routes for agents and for outside programs, and pages | Paper, Content | Not built; a page of its own is forbidden (rule 13) |
| P5 | Set-up cards for `pairing` and `sign-in`, with in-between states and Disconnect | WhatsApp (pairing); OpenRouter, Google Calendar (sign-in) | Half built: the picture route exists, the card says "not available yet" |
| P6 | Tables that already hold data become the extension's own | Telegram (9 tables, about 8,000 rows), Paper (10 tables, about 52,000 rows), Content (1) | Not built, and partly forbidden: links to core tables and one table function are refused, and Paper's names do not start with `paper_` |
| P7 | A tool server of its own attached to agents | WhatsApp (reading), Paper | Forbidden (section 10, rule 2) |
| P8 | Helper programs and outside services | WhatsApp's helper (Linux x86-64 and Mac arm64 only), the email engine, the Paper service, the Outlook browser | The loader does not refuse a helper; nothing installs or runs an outside service |
| P9 | Background jobs an extension registers | Fastmail, WhatsApp | Passes through unchecked today; no rule and no test |
| P10 | Repository and build: the extensions repository, how the app build takes built-in extensions from it, private extensions, the release step that writes the index, where tests live, which Qorqbot modules an extension may import | All | Two of these are the contract's own "Not decided" points. The lists of shipped extensions are written by hand in at least eight places |
| P11 | Data folders already at `<instance>/extensions/<id>/` | Telegram (its working folder, with the lock the live service holds), Paper (empty) | An install of that id would move the folder into a backup |
| P12 | Background work only while the extension is ready and on for an agent | WhatsApp receiver, Telegram poller, Paper worker, Content workers | Built for contract extensions; a change from today, where each runs whenever it is linked |

## 4. Order (proposed by me; owner approved 2026-11-29, "Yes, this order"; changed by his later answers as marked)

**Changes from his 29 November answers:** the work uses the new private repository `49-Agents/qorqbot-extensions`
from the start (A3, A9, A10); the email engine becomes an extension of its own, ahead of Fastmail (A11); built by
DeepSeek workers through ACLA (A8); stage 0 waits for the SEO session's branch only for work that needs its pieces
(A13); Content is left out for now (A15); this is planning only, nothing starts without his go.

| Stage | What | Why here |
| --- | --- | --- |
| 0 | The other session's branch reaches `dev`: treg under the contract and the newer contract. **Owner: wait for it to land, for the work that needs its pieces only** (key hand-in, set-up guide, release tool); other groundwork does not wait | Every conversion copies treg's pattern and edits the same files (92 files changed on that branch) |
| 1 | Groundwork: P1, P2, P3, the mechanism of P4 with P4a, and the decisions of P10 | Every conversion needs them |
| 2 | OpenRouter, then the Cloudflare helper | Smallest. OpenRouter proves the carry-over of a real key on the owner's server and the first extra part (routes). The Cloudflare helper proves the path for an extension kept outside the public repository, and its fault gets repaired |
| 3 | WhatsApp and Google Calendar | P5 (pairing, sign-in), P4b, P4c, P4d, P7, P8 |
| 4 | The email engine as its own extension (A11), then Fastmail | Needs P4b, P4c, P4d from stage 3, plus P8 and P9. Paper depends on both |
| 5 | Telegram | P6, P4e, P11. The owner has said it becomes a separate plugin that mirrors urgent notices and leaves core |
| 6 | Paper. **Content left out for now** (owner 2026-11-29: "lets forget abt content crteation entirely for now") | Largest: P6 with other names, P4f, P4g, outside service; its 196 operations become Qorqbot tools (A4), its web app goes (A5), its sends become app records (A14). Needs the email engine and Fastmail converted first |
| 7 | The old path is removed | `config/extensions.json` selection, the old terminal installer for bundle files, the hand-written cards and lists, `source-instructions/`, section 14 of the contract |

Each missing piece is one pull request. Each extension is one pull request, then one deploy to the owner's server on his
word, with the usual way back.

## 5. One conversion, step by step

From treg's conversion (`facts/1`, part C), with the steps treg did not need added.

1. The owner says built in or downloadable.
2. Folder reshaped: `extension.yaml`, `README.md`, `plugin/`, `code/qorqut_<id>/`, `tests/`.
3. Declaration cut to what the loader takes at that point; role rules become `agents.allowed`.
4. Texts moved into `plugin/`: one skill that covers every tool, the set-up guide, hooks and nudges.
5. Set-up through a handler that writes only under `private/extensions/<id>/`.
6. Tables declared with `tables()`; existing ones taken over (P6).
7. The id taken out of every hand-written list in core, the dashboard, the build tools and the deploy scripts.
8. Carry-over written for that extension (P1): what moves, from where, to where. `facts/*`, heading 10, lists it per
   extension.
9. The app update accepts the old form, so an installation is not refused.
10. A walk on a throwaway installation: fresh, and one prepared in the old form and carried over. In a real browser.
11. Pull request; merge on the owner's word.
12. Deploy to the owner's server on his word: rehearsal on a copy of live data first, then the switch, then checks that
    the extension still works for the agents that had it.

### What the owner's server must carry over (short form)

| Extension | Moves into `private/extensions/<id>/` | Stays, taken over |
| --- | --- | --- |
| OpenRouter | `config/openrouter-key`; own model choice from the selection entry | — |
| Cloudflare helper | Two token files (`.secrets/`, private-files); the saved account id and token | — |
| Google Calendar | Nothing in use; an old client file and a retired connection are left over | Connection names |
| WhatsApp | Binding, send secret, phone link (8 MB), message index (8 MB), helper copy | 159 approvals, 82 jobs, Ordubashy's grant |
| Fastmail | Engine address, engine token, calendar app password (today inline in `config/calendar.json`) | Six agents' grants, 1,149 jobs, 417 approvals, 506 note links |
| Telegram | Config, bot token and gateway socket (today under the home folder), working folder | Nine tables, 261 owner inputs typed `telegram` in core tables, Ordubashy's four grants |
| Paper | Signing key, integration secret, ten agent token files (today under the home folder) | Ten tables, 318 handoffs tied to Tasks |
| Content | Sessions and datasets (today in `~/content-creation`) | One table, Atlas's pins |

## 6. Questions for the owner

Each names what happens today. None has a default built yet.

### A. Needed before work starts

| # | Question | Options |
| --- | --- | --- |
| A1 | Does the order in section 4 work? | Yes / another order. **Ruled 2026-11-29: "Yes, this order"** |
| A2 | Does the other session's branch (treg under the contract) go to `dev` first? It is not pushed and has no push word | Land it first / build beside it. **Ruled 2026-11-29: build beside it** (conversions start from today's `dev`; that branch lands whenever it is ready, so stage 0 drops out of the order) |
| A3 | Where do converted folders live while we work? Your earlier answer: a separate extensions repository, created on your word | Convert in the main repository, move all at the end / create the repository now. **Ruled 2026-11-29: create the repository now** (name and public or private still to ask) |
| A4 | A tool server of its own (WhatsApp reading; Paper's 196 operations on ten agents). The contract forbids it | Allow it in the contract / rewrite as Qorqbot tools. **Ruled 2026-11-29: rewrite as Qorqbot tools** |
| A5 | A page of its own (Content's gallery; Paper's web app inside the dashboard). The contract does not allow it | Allow it / those two stay outside the contract / drop the pages. **Ruled 2026-11-29: drop the pages** (facts for those stages: Content's gallery skill and Paper's email-creation plugin work through the gallery; a standalone gallery still runs as a user unit since 25 October) |
| A6 | Tables with data that are tied to core tables (Telegram, Paper, Content); Paper's are named `outreach_*` | Take them over as they are / rename and copy into new tables. **Ruled 2026-11-29: split by kind** ("Yes, this split"): data a person or agent looks at becomes the app's own records, the extension brings only the template (a record type); what the extension needs to run stays in its own tables, renamed and copied by the rules. Today's Telegram, Paper and Content tables are machinery, so all three are renamed and copied; Paper's sends are A14 |
| A7 | The email engine, the Paper service and the Outlook browser run as separate services on your server | Stay separate, the extension points to them / become part of the extension, Qorqbot installs and runs them. **Ruled 2026-11-29: part of the extension** |
| A8 | Who builds | Opus agents with my review, as for the foundation / DeepSeek workers through ACLA, as the SEO build. **Ruled 2026-11-29: DeepSeek workers through ACLA** |

### A, follow-ups from the 29 November answers (open)

| # | Question | Where it comes from |
| --- | --- | --- |
| A6 | Ruled, see A6 above | A6 |
| A9 | Name of the new extensions repository in 49-Agents (no such repository exists yet). **Ruled 2026-11-29: `qorqbot-extensions`** | A3 |
| A10 | Public or private (Paper, Content and the Cloudflare helper stay in the add-on sources kept outside this repository either way). **Ruled 2026-11-29: "for now private"** | A3 |
| A11 | The email engine serves Fastmail and Paper: Fastmail carries it, an extension of its own, or Paper carries it. **Ruled 2026-11-29: its own extension.** Owner: "on top of that we will want to add something like Gmail connector as well maybe I'm not yet sure I need to figure that out" (not decided) | A7 |
| A12 | How the app build takes the built-in extensions from the new repository (contract, "Not decided" 1). **Ruled 2026-11-29: same bundles as downloads** (the private repository publishes every extension as a bundle; the app build takes the built-in ones by version and checks them) | A3 |
| A13 | Pieces the groundwork needs that are already on the SEO session's branch (key hand-in, set-up guide, release tool): take them from that branch or build them again. **Ruled 2026-11-29: "lets just wait for that branch to land then"** (this brings stage 0 back as waiting for it; whether all work waits or only what needs those pieces was asked next) | A2 |
| A14 | With Paper's web app dropped, where you see Paper's 1,775 sends, if anywhere. **Ruled 2026-11-29: app records** (a sent-email record type in the project, shown in CRM and Focus) | A5 |
| A15 | With Content's gallery dropped, how Content's drafts are reviewed (its gallery skill and Paper's email-creation plugin work through it). **Ruled 2026-11-29: "lets forget abt content crteation entirely for now"**; Content is out of the migration for now, B34 to B37 parked. Paper's email-creation use of the gallery is asked at Paper's stage (B38) | A5 |

### B. For each extension, needed when its stage starts

**Every extension**

| # | Question | Today |
| --- | --- | --- |
| B1 | Built in or downloadable? For Paper, Content and the Cloudflare helper: only in your build, a private index, or left installed by hand | WhatsApp, OpenRouter, treg, Google Calendar are inside the app; Telegram and Fastmail are separate bundle files; the other three are yours only |
| B2 | Which roles may have it, and for which is it on after set-up? | Given by hand per agent (section 3, P3) |

**treg**

| # | Question | Today |
| --- | --- | --- |
| B3 | Should treg be on your own server? | Not installed there |

**OpenRouter**

| # | Question | Today |
| --- | --- | --- |
| B4 | One set-up way or both on one card? | Both: sign in with OpenRouter, or paste a key |
| B5 | May Ordubashy still set the key from a Global Settings variable (agents can read it there), or only by the hand-in? | From Global Settings |
| B6 | Delete the `OPENROUTER_API_KEY` in your Global Settings after the carry-over? | It is there |
| B7 | Voice input: core dashboard code that works when OpenRouter is ready, or files of the extension? | Core code that calls the extension's route |
| B8 | Keep the tool `openrouter_status` (it shows spend)? | Ordubashy has it |

**Cloudflare helper**

| # | Question | Today |
| --- | --- | --- |
| B9 | An extension (id `cloudflare`), part of core, or removed? | A small private package |
| B10 | Repair Ordubashy's failing calls now as its own small fix, or inside the conversion? | Failing since 3 November |
| B11 | Held for your approval (the contract's default) or without? | Without. `cloudflare_api_request` makes any change at once with the full-access token |

**Google Calendar**

| # | Question | Today |
| --- | --- | --- |
| B12 | Do the calendar tools stay the app's own, with Google as a connection type? | Yes; Fastmail's calendar uses the same |
| B13 | Does each owner bring their own Google OAuth client? | Yes, typed in a terminal helper |
| B14 | One Google account or several named ones? | Several |
| B15 | The old Google client file and the retired connection on your server: keep, move or delete? | Left over since 23 October |

**WhatsApp**

| # | Question | Today |
| --- | --- | --- |
| B16 | `whatsapp_setup` replaced by the general `extensions_setup` and the card? | Its own tool; the contract says no tool for setting itself up |
| B17 | Offer Disconnect (unlink the phone)? The contract requires one | None exists |
| B18 | The old link folder `private/whatsapp-personal/` (24 MB, three old code pictures): keep, move or delete? | Unused |
| B19 | Computers it cannot run on (it ships for Linux x86-64 and Mac arm64): "unsupported on this computer", or add architectures to the manifest? | Not said anywhere |

**Fastmail and the email engine**

| # | Question | Today |
| --- | --- | --- |
| B20 | Mac and Windows: no download carries the engine | Linux only / ship the engine for all three / reach an engine elsewhere |
| B21 | Which values are typed at set-up (engine address, engine token, calendar login and app password), and may Ordubashy hand them in? | All by hand in files |
| B22 | Do the six agents that hold the grant keep it, with Harbor's read-only limit? | Ordubashy, Atlas, Scout, Sentinel, Folio, Harbor |
| B23 | Fastmail's calendar connection: with the extension or the app's calendar settings? | The app's `config/calendar.json` |
| B24 | Should new mail reach agents by itself (a background check and a timed nudge), or stay as now? | Agents search when a reminder tells them |
| B25 | "No override can skip the send review" stays? | Yes |
| B26 | The offline export of the old mail tables: keep or delete? | Unused on your server |

**Telegram**

| # | Question | Today |
| --- | --- | --- |
| B27 | Which of its three parts stay: urgent notices and your reminders; the Signoffs topic (approve by reaction); the two-way Ordubashy topic | All three |
| B28 | Messages to your own Telegram held for approval (the contract's default) or not? | Not held |
| B29 | The local gateway (the email engine's watchdog posts urgent notices through it): Telegram extension, core, or dropped? | In Telegram |
| B30 | Your messages from outside the app: a general "owner channel" any extension can feed, or `telegram` stays named in core tables? | Named in core |
| B31 | The Telegram skill (about 4,400 tokens): ship, shorten or leave out? | Given to no agent |
| B32 | Its files under your home folder (token, socket): move into the installation? | Outside |

**Paper**

| # | Question | Today |
| --- | --- | --- |
| B33 | The empty folder `extensions/paper/agents` on your server: keep, move or delete? | Would be moved to a backup by an install of `paper` |
| B38 | Paper's email-creation part reviews drafts in Content's gallery, which goes (A5). How are its drafts reviewed? | Through the gallery |

**Content**

| # | Question | Today |
| --- | --- | --- |
| B34 | Convert Content now although it is switched off, or last, or not at all? | Off since 25 November; Ordubashy and Atlas still list its tools |
| B35 | One extension with the eight channels as its skills, or one extension per channel? | Nine separate packages |
| B36 | Its data in `~/content-creation` (six open sessions, datasets): move in, stay or delete? | Outside the installation |
| B37 | Six old `bazarlyk-plugin-*` skill links in the live Claude configuration folder: keep, remove or replace? | They point at older source trees (that they reach every agent is inferred, not seen) |

### C. Asked before, still open (foundation)

Four tables questions, the card button wording, the panel heading on a Connection, and the points built without a
ruling. They stand on their defaults and block nothing here. Record: contract section 15.

## 7. Found on the way

- **Cloudflare tools fail for Ordubashy.** The helper calls `configured_ordubashy(uow, require_codex=False)`; core's
  function has taken only `uow` since 3 November. The live log has the error on 12, 13, 14, 23, 24 and 27 November (17
  times in 30 days; checked by me). The last successful call was 30 October.
- **treg is not on the owner's server.** No package, no selection entry, no key file.
- **Keys sit in about a dozen places**, some outside the installation folder: Telegram and Paper under the home folder,
  the email engine under `/var/lib`, the Fastmail calendar app password and two email tokens inline in configuration
  files. Paper's 603 MB database file has mode 644.
- **Content is off, yet** its routes, 14 operations and table still load; only its workers stop.
- **Two starting points in the contract text are wrong**: OpenRouter does have agent text (in core); Google Calendar has
  no Connections card (the three hand-written cards are OpenRouter, treg, WhatsApp).

## 8. Not checked

- Mac and Windows behaviour of anything here. No test was run; this pass only read.
- Whether a contract tool that is held for approval runs end to end (no example exists).
- Whether background jobs registered by a contract extension work (read, not run).
- The email engine's database and environment files (not readable), the Paper service's internals.
- Which programs use Telegram's gateway besides the email engine's watchdog.
- Live agents' tool lists after the 27 November deploy, beyond process arguments.
