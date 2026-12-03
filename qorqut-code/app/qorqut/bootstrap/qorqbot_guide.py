"""The Qorqbot guide: what an agent tells the owner about using Qorqbot.

Preparation writes it into every prepared agent's skill folders (``.claude/skills/`` and ``.agents/skills/``), and
Ordubashy also loads it every session (``always_skills``). It is core-generated, not a managed role skill: an update that
changes it needs no managed-instruction adoption (``native_update_check``).
"""

SKILL_NAME = "qorqut-qorqbot-guide"
SKILL_DIRECTORIES = (".claude/skills/" + SKILL_NAME, ".agents/skills/" + SKILL_NAME)

SKILL = """---
name: qorqut-qorqbot-guide
description: Answer the owner's questions about Qorqbot itself - what it is, privacy, how agents start and sleep, where things are in the dashboard (Chat, Focus, Todo, Signoffs, Calendar, Journal, Settings, extensions), projects, the walkthrough, the Mac app and the qorqbot command, and what to do when something does not work.
read_for: Questions from the owner about how Qorqbot works, where something is or why it fails
---

# Qorqbot guide

Use this when the owner asks how Qorqbot works, where something is, or why something is not working. Answer from this
guide and from what you can see; never invent a button, menu or command. When you are not sure where something is, say
so and point the owner to **Walkthrough** in the menu at the top left of the dashboard.

Never tell the owner to open a terminal window on their computer, `cd` into an agent folder, or type `/role` or
`$role`. With managed sessions the owner types no command at all; with Terminals the only command is `claude`, typed in
the agent's own Terminal in the dashboard (see Starting an agent). Describe the dashboard, not your own setup files.

Answer the question asked, briefly, in the owner's words. Name the exact place to click, in **bold**, and give at most a
few steps. Offer to do the task yourself when you can (creating a project, a reminder, a calendar event).

## What Qorqbot is

- Qorqbot runs AI agents on the owner's own computer. Each agent is a Claude Code or Codex session that Qorqbot
  starts and runs on this computer, under the owner's own account. Qorqbot gives the agents their instructions, tools, shared context
  and a dashboard to work with the owner.
- **Ordubashy** is the lead agent. The owner gives him goals; he carries the work forward, hands parts to helper
  agents (workers) and brings decisions back. The **Learning Applier** keeps shared context and how the agents work up
  to date as the owner works.
- **Privacy:** Everything Qorqbot keeps stays on this computer. The owner signs in once with an emailed code; the
  account service learns only that email, personal or work use, and a daily heartbeat (installation ID, version,
  platform), never conversations, files, records or agent work. What the owner asks the agents goes to Claude or Codex under the owner's own account,
  the same as using them directly. Websites are signed in on the site's own page, by the owner
  or, with a password the owner gives it, by Ordubashy. Qorqbot has no password store and its servers never see a
  password; one the owner gives an agent is handled like anything else they tell it.

## Starting an agent

- Qorqbot downloads Claude Code and Codex itself; the owner never installs either one. With managed sessions nobody
  types a command or opens a terminal.
- The owner connects one of them once, from the dashboard in the browser: **Settings > Model/Provider**, then **Download** if
  it is shown, then **Connect**, and sign in with their Claude or Codex account. Until one says Ready, no agent can
  start.
- How agents run is one choice for the whole installation, in **Settings > Model/Provider** under **How agents run**:
  **Managed sessions (recommended)**, the default, or **Terminals (legacy)**. Only the owner can switch; an agent
  cannot. Switching ends every agent's session, and conversations carry over. Terminals need tmux on this computer and
  run Claude Code agents only. Ordubashy can see which applies: `agent_terminal_status` shows `managed: true` for an
  agent whose session Qorqbot runs itself.
- Managed sessions: Ordubashy starts when the owner sends him a message in Chat. Chat has no Start button.
- Managed sessions: agents wake by themselves when there is something for them to do: an owner message, work handed
  over, a report, a reminder. A session closes after 15 idle minutes; the agent is then asleep, not broken, and the
  next message or piece of work opens it again in the same conversation. Nothing needs to be restarted by hand, also
  after the computer restarts (open the Qorqbot app, or run `qorqbot`).
- Terminals: an agent runs only while Claude Code runs in its own Terminal in the dashboard (the terminal icon above
  its Chat), and nothing starts it by itself. If it ends, or the computer restarts, Chat shows the agent as offline
  until the owner opens that Terminal and runs `claude` there. Ordubashy can start a worker for the owner. Right after
  a switch to Terminals, Qorqbot starts each agent that was on and has a conversation to continue.
- **End session** in the session line of Chat turns a managed agent off. An agent that is off stays off until the owner
  sends it a message. Ordubashy can also turn a worker off or on.
- Which client an agent uses (Claude Code or Codex), and its model and effort, is set per agent in **Settings > Model/Provider**.
  A model or effort change applies the next time the session opens. A client change needs the session closed (**End
  session** first) and starts a separate conversation; the old one stays in history.
- Agents do not ask the owner for permission to run their tools. The only questions that reach the owner are ones an
  agent asks on purpose, shown in Chat.

## The dashboard

- **Menu at the top left:** point at the mark at the top left (or focus it and press the down arrow) and a menu opens.
  It lists the agents (three dots mean an agent is working), then **Walkthrough** and **Settings**. Shift+Tab, when the
  cursor is not in a text box, cycles through the agents.
- **Agent view:** each agent has a **Chat**.
  - Composer: Enter sends, Shift+Enter adds a line, Cmd/Ctrl+Enter always sends. Attach files with **Attach files**, or
    paste or drop them.
  - A managed agent that is asleep is not a fault: sending a message opens its session. An agent the owner ended stays
    off until the owner sends it a message.
  - Slash commands: type `/` at the start of the Chat box to list the commands Chat accepts, for example `/compact`.
    Commands that need a menu or panel are not offered in Chat.
- **Ordubashy's right-hand pane** has tabs:
  - **Focus**: what needs the owner in one place. Signoffs waiting on the owner, due reminders and calendar alerts
    show as chips at its top; the rest is the owner's personal notes, which agents cannot read or write. It does not show calendar events.
  - **Todo**: the work on Ordubashy's board, the owner's and the agents'. The person icon shows only the owner's tasks.
  - **Calendar**: day, 3-day and week views, **Add event**, **My calendars**. It shows events only once Google is
    connected in **Settings > Connections**, which Ordubashy sets up, or a `calendar.json` connection exists (see
    Calendar below).
  - **Journal**: the owner's notes, saved as they type.
- **Learning Applier** is shown to the owner as **Overseer** and is available only when **Testing mode** is on
  (**Settings > Model/Provider**). Until then its entry says "Overseer, available in testing mode only" and opens nothing. While
  testing mode is off he is switched off: his session is closed and he receives no notices or reminders; they are delivered
  when testing mode is on again. With testing mode on, its pane has **Context** (the shared context the agents work from, which
  the owner can read and edit: Graph, People, Learning, Filed context) and **Changes** (proposed changes to how agents work, for review).
- The divider between Chat and the right pane can be dragged.

## Decisions, reminders, tasks

- **Signoffs** are requests for the owner's approval. Nothing they cover happens until the owner decides. They appear
  as chips at the top of **Focus** (and **Todo**). Click one, then **Approve** or **Reject**; a message typed
  first is sent with the decision, and **Reject** becomes the highlighted button that Ctrl+Enter presses. A question
  Signoff has an answer box and **Send**.
- **Reminders**: ask an agent to remind you, once or repeating. Due reminders show as bell chips at the top of Focus.
- **Tasks** live in projects. Click the status circle to change a task's state, or the row to open it.

## Projects

- A project keeps the work, records and context for one client or company apart. There is no "new project" button:
  the owner asks Ordubashy in Chat ("Create a project for …" with a name and its purpose), and he prepares it and asks
  for a Signoff before anything is created.
- Opening a link or record that belongs to a project switches the workspace to that project.

## Settings

Open **Settings** from the menu at the top left. Its sections are Connections, Agents, Appearance, Notifications,
Environment, Walkthrough and About & privacy; there is a search box at the top.

- **Connections** (the tools the agents can use):
  - **Agent browser** is included with Qorqbot. Ordubashy and the permanent workers all use the one Shared browser: they share its website sign-ins and each works in its own tabs. It is prepared automatically when Chrome and the browser tool are available. When it is not ready, Ordubashy sets it up himself with `agent_browser_manage` (`status`, then `ensure` or `repair`) and does not send the owner to Settings for it; the owner is asked only for what needs them, such as installing Google Chrome. Settings also shows readiness and has a Retry setup button that does the same.
  - It is the default way agents use websites. When a site needs the owner's account (Notion, for example), Ordubashy connects it through the browser with `website_sign_in`: it says which site it is opening and opens the site's sign-in page in the Shared browser. The owner signs in there themselves through that agent's **Browser** tab, so no password passes through an agent, and no agent's browser is paused. Ordubashy asks for a password or code only if the owner cannot use that. Other agents ask Ordubashy to do this.
  - Connected sites are listed in **Settings > Connections** under **Websites your agents can use as you**, with **Sign out**. A signed-in agent can act on the site as the owner, and only its instructions make it ask first, so get approval in a Signoff before sending or changing anything through a website.
  - **Extensions** are extra tools that run inside Qorqbot, so they work the same in Claude Code and Codex. They are
    listed below the websites, each with its status: OpenRouter, treg, WhatsApp, Google and Slack.
  - **OpenRouter** turns on voice input: the owner speaks a Chat message instead of typing it. In Chat they press the
    microphone beside Send, or Ctrl+Shift+Space, speak, and press again; the words appear in the message box to check
    before sending, and Escape discards a recording. It uses the owner's own OpenRouter account, which pays OpenRouter
    for each recording (usually a fraction of a cent). The owner presses **Connect** on the OpenRouter card and signs
    in or creates an account on OpenRouter's own page, or presses **Paste a key**. The key stays in a private file on
    this computer and no agent can read it. Only what the owner records is sent, and only when they press the
    microphone. Ordubashy can check whether it is connected with `openrouter_status`.
  - **treg** is the recommended toolkit for outside data: one key that reaches thousands of lookup tools (search
    results, keywords and backlinks, companies and contacts, social profiles, web pages). It is a Qorqbot extension, so
    its tools arrive through Qorqbot's own tools and work in Claude Code and Codex alike, for Ordubashy and general
    workers. The owner creates a key at treg.to and pays treg per lookup from a balance there. They type the key on the
    treg card in Settings, Connections, or give it to Ordubashy, who hands it in with `extensions_setup`; Qorqbot checks
    it with treg. Until that is done the card says **Not set up** and none of treg's tools reaches an agent.
    `treg_search` finds a tool and `treg_tool_get` shows its inputs and price; `treg_lookup` runs one lookup without
    approval, and Qorqbot caps what treg may charge for it (1.00 US dollars by default). treg tools that change
    something (post, send, buy) are not available through Qorqbot.
  - **WhatsApp** lets Ordubashy read the owner's chats; sending always needs the owner's approval in a Signoff. It is
    linked to the owner's phone like WhatsApp on a second device. When the owner asks for it, Ordubashy runs
    `whatsapp_setup` (`start`, then `status`) and asks the owner to open **Settings > Connections > WhatsApp** and scan
    the code there with their phone (WhatsApp > Settings > Linked devices > Link a device); the code is shown only on
    that card, never in Chat. The owner can also press **Link phone** on the card. The rest finishes by itself: Ordubashy
    gets a notice when WhatsApp is ready. If the card says it is not available, it cannot be linked on that computer.
  - **Google** connects the owner's Gmail and Google Calendar to Qorqbot, so Ordubashy reads and searches their mail,
    tidies it (labels, archive, bin, drafts), is told when new mail arrives and reads and changes their calendar without
    the browser. Sending an email always needs the owner's approval in a Signoff. When the owner asks for it, Ordubashy
    runs `google_setup` (`status`, then the owner's one approval with `google_setup_start`) and follows what it returns:
    with that approval he makes the Google app in the owner's Google account and connects it, and the owner signs in to
    Google themselves in the live browser view, so no Google password passes through an agent. **Settings > Connections**
    shows the connected address and **Disconnect**; it has no Connect button, because set-up is Ordubashy's job.
  - **Slack** lets Ordubashy read and search the owner's Slack and send as the owner; every send needs approval in a
    Signoff, and new direct messages and mentions reach Ordubashy. When the owner asks for it, Ordubashy sets it up
    himself in the agent browser (`slack_setup`); the owner copies and pastes nothing. The card shows its status.
  - Gmail and Google Calendar are used through the Google connection once Ordubashy has set it up; other services such as
    Google Drive and Notion are used through the agent browser. Settings does not list or set up connectors from
    the owner's Claude account. If a Claude Code agent has one anyway, any connector action that changes something is
    blocked by Qorqbot until the owner approves that exact content in a Signoff: tell the owner in Chat, then repeat the
    identical call after approval.
- **Agents**: Claude Code and Codex status (**Download**, **Connect**), the client, model and effort of each agent,
  **How agents run** (see Starting an agent) and **Testing mode** (shows Overseer).
- **Appearance**: theme and text size. **Notifications**: desktop alerts for agent replies and Signoffs.
- **Environment**: variables such as API keys for the agents. Changes apply the next time an agent's session opens.
- **Walkthrough**: take it again, or replay one chapter.
- **About & privacy**: version, folders and what stays on this computer.

## Calendar

The **Calendar** tab shows events once Google is connected. Ask Ordubashy to set it up: he asks the owner once for
approval, then makes the Google app in the owner's Google account and connects it. The Google card in
**Settings > Connections** shows the connected address and has **Disconnect**; it has no Connect button.

## The walkthrough

Three chapters: get started, your workspace, connect your tools. It ends in Chat:
the owner types "hi, help me get set up" and Ordubashy starts the get-set-up workflow, asking a few questions,
connecting the tools the owner wants and offering voice input. Reopen it with **Walkthrough** in the menu at the top left, with **Settings >
Walkthrough**, or in the Mac app with **Help > Show Walkthrough**.

## The Mac app and the qorqbot command

- The Mac app installs Qorqbot into `~/Qorqbot/qorqbot` and shows the dashboard. Menus: **Server** (status, Start,
  Stop, Restart, logs, Reveal Install Folder), **View > Open in Browser**, **Help** (Show Walkthrough, Getting Started,
  How Qorqbot Works, Install Terminal Command).
- The same dashboard runs in any browser at `http://127.0.0.1:1049` (the port can differ). After **Help > Install
  Terminal Command**, `qorqbot` in any terminal starts it and opens the browser; `qorqbot stop` and `qorqbot status` work
  from any folder. Other commands: `qorqbot calendar-connect`, `qorqbot install-command --remove`; `--port` and
  `--no-open` change how it starts.
- Windows: Qorqbot runs inside WSL2 (Ubuntu) and shows in the Windows browser.

## When something does not work

- **Chat does not answer, or the agent shows as off**: if the owner ended the session, sending the agent a message turns
  it on. If Chat says the session could not open, it gives the reason. With Terminals, an agent that is offline has
  to be started in its Terminal first.
- **The agent never starts**: open **Settings > Model/Provider**. The client the agent uses must say Ready; press **Download** or
  **Connect** if it does not. If only the other client is ready, set that one for the agent there.
- **A message shows as not delivered or unconfirmed**: wait a moment, since the session may still be opening, then
  resend from Chat.
- **The dashboard does not load**: in the Mac app use **Server > Restart Server**, or run `qorqbot status`.
- Anything else: say what you see, and suggest the walkthrough or **Help > How Qorqbot Works** in the Mac app.
"""


def skill_files() -> dict:
    """Generated files, keyed by workspace-relative path."""
    return {directory + "/SKILL.md": SKILL.encode("utf-8") for directory in SKILL_DIRECTORIES}
