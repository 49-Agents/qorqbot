# Change log

What each pull request changes, newest version first. A change that a later pull request in the same version replaced is left out.

## 2.0.0

### Signoffs and Focus

**Telegram also posts WhatsApp, Slack and iMessage approval cards (#427)**
- If you decide Signoffs in Telegram, cards for WhatsApp, Slack and iMessage messages are posted there too.
- So the recipient and the text of those messages are sent to your Telegram chat. There is no setting to keep them out.

**Calendar Signoffs have their own button and list (#425)**
- Signoffs that invite guests to an event, or change or cancel an event with guests, have their own list in Focus.

**Preferences have their own list; chips show only icons (#420)**
- Preferences that wait for you have the brain icon and their own list.
- The chips above Focus show an icon and a count; the name is a tooltip.

**One quiet way back to a list (#419)**
- An item you opened from a list has one button that leads back to it. Tabs and icons sit closer together.

**Approve on hover for drafts and ordinary changes (#418)**
- Drafts and ordinary changes in the Signoffs list have an Approve button on hover. A draft goes out with the edits you saved.
- A draft that needs a choice shows its first choice. One that needs a note opens its card.

**Signoffs do not show who made them (#417)**
- Rows and cards no longer show who made them. The Later menu opens at its button at every text size.

**Drafts are answered with Approve or Reject (#399)**
- A draft has Approve and Reject in place of "Return draft". Both keep your edits and your note.
- For a public post in your name, your yes is an approved card or draft, or a standing permission. A chat message is a request.

**Every kind of Signoff stacks behind one icon (#388)**
- Approvals and requests share one icon with a count. After a decision the next one opens.
- A stack shows "Not saved" when a decision in it was refused.

**An opened card stays open (#387)**
- A Signoff opened right after the page loads no longer closes by itself.

**Earlier messages wait behind one line (#386)**
- On a message card, the earlier conversation waits behind "Earlier messages". Telegram cards leave it out.

**An Approve button on session rows (#385)**
- Session schedules have an Approve button on their row.

**Ask tomorrow in place of Talk first (#384)**
- "Ask tomorrow" takes a card out of the Focus queue, keeps what you typed and brings it back at 9:00 the next day.
- Any Signoff you put off stays out of the queue until its time.

### Ordubashy, sessions and agents

**Sessions need no Signoff from Ordubashy (#426)**
- Ordubashy can set up recurring sessions and save agent types at once, without a card.
- A public post in your name still needs your yes. Schedules that run a script keep their card.

**Helpers start with less text (#423)**
- Helper sessions start with less text and the same facts, so each start costs fewer tokens.
- `"tool_search": false` in `config/session-models.json` serves models whose program cannot load tools later.

**The agent menu goes; the Watcher is a fixed session (#413)**
- The menu with every agent is gone. The dashboard always opens Ordubashy.
- The Watcher is the first row under Sessions and shows when it runs next. You can read it and turn it on there.
- Settings is the gear at the top right, on a phone at the top left.
- The Weekly Report, the shortcut Alt+↑/↓ and the Walkthrough button are gone. The walkthrough is in Settings.

**Shorter answers for Ordubashy (#409)**
- Lists, browser answers and repeated texts reach Ordubashy in a shorter form with the same facts.

**Tool rules once, a short opening list (#408)**
- Ordubashy reads the same facts in fewer words, so its work costs fewer tokens.
- It starts with one line for each open Task and waiting card, not only the newest 40.

**A session always gets its first message (#401)**
- A session that Qorqbot opens gets its brief exactly once. Before, a fast start could lose it.

**Sessions use the newer default model (#400)**
- New installations start "sonnet" sessions on `claude-sonnet-5-6`. Context filing uses it too, unless you chose a model.

**Decisions, messages and projects stay together (#397)**
- A Task shows the decisions that hold for it. A new decision names older ones, cards and Tasks it may outdate.
- Messages of yours that Ordubashy left unanswered come back to it at the end of its turn.
- A Task can move to another project. A project's briefing is one page.
- An email can carry files, up to 20 MiB in all.
- A public post in your name needs your recorded yes.

**The agent helper recognises its own agent again (#394)**
- The `.qorqut/agentic` helper in an agent's workspace works again and takes short project identifiers.

**Ordubashy's work costs fewer tokens (#389)**
- Agents get shorter answers from Qorqbot's tools and can still ask for the full ones.
- A handover to a fresh conversation takes one step. Your messages are never held back for it.
- "Your messages", the Trace and the Watcher count only what you wrote yourself.

### Connections

**iMessage on a Mac (#405)**
- When Qorqbot runs on a Mac, Ordubashy can read the Messages app: chats, groups, search and attachments.
- A message goes out only after you approve its Signoff, and only once.
- You can hide a chat from agents, or allow only sending to it. After a restore, hide those chats again.
- It cannot send files, start a new conversation, reply in a thread or react.

**Cards say when the saved access is refused (#404)**
- When Google, Fastmail or Telegram no longer accepts the saved access, its card in Settings says so.

**Several Google accounts (#403)**
- You can connect several Google accounts, each with its own Google app, Gmail and calendar.

**WhatsApp can be linked again from its card (#402)**
- When WhatsApp drops the link to your phone, the card in Settings says so, and you link the phone again there.
- Qorqbot starts the WhatsApp helper again when it stops.

### Dashboard

**An open page is sent only what changed (#422)**
- New Signoffs, replies, reminders and Chat messages appear almost at once, without reading whole lists again.

**A screen opens with one small read (#421)**
- Focus, Chat and Tasks open sooner. A Task shows the newest entries of its timeline first.

**The dashboard reads less when the page opens (#416)**
- The page shows sooner on a slow connection.

**The server stops repeating background work (#415)**
- Pages open and Tasks save sooner, most of all when the service is busy.

**Phone: status dots, one-line sessions, no zoom on typing (#407)**
- On a phone a session is one line. On iPhone and iPad the page no longer zooms in when you tap a text field.
- A link to a table shows the table's name.

**A long paste is attached as a text file (#406)**
- A paste of more than 4,000 characters becomes `pasted-text.txt` in chats that take files.

**Screens keep what is typed and say what failed (#396)**
- Text in Chat, threads, On-call and the Journal survives a reload. Journal pages save by themselves.
- When something fails, a line beside the control says why and, where it helps, offers "Try again".
- New: a Task straight from Work, file search across folders, and search, sort and CSV export in tables.
- Every waiting card has "Later". The light theme and small text are easier to read.
- The old Tasks and Signoff drawers and the old Focus editor are gone.

**The Context graph as a map and a chart (#392)**
- One view maps every record; the other charts the 20 most linked ones. A click lists what is known about a record.

**Explorer as one chart (#391)**
- Every Project, subproject and Story in one chart, with search, drag and zoom. Shown only in Testing mode.

**Live browser view: type from a phone (#379)**
- On a phone or tablet, a Keyboard button lets you type into the page.

### Reliability and safety

**Bug fixes across the app (#393)**
- Schedules: a calendar alert returns when its event moves back, and reminders use the time zone from Settings.
- Backups: a backup is refused when a folder cannot be read. Before, those files were left out silently.
- Tasks: saving one field keeps unsaved edits to the others.
- Trace shows messages that Codex received and long tool calls.
- The service does less while idle, and the Work tab opens faster.

**Context filings are retried until they go through (#390)**
- After a passing failure, such as a usage limit, Qorqbot goes on trying, at last once a day.
- One blocked item no longer holds back other sources. The error gives the real reason.

**Every Python package locked by version and checksum (#382)**
- A changed or unlisted package is refused. Pillow, mcp and PyJWT move to versions without known security holes.

**Idle browser helpers end (#381)**
- The background program behind a browser session ends after 30 idle minutes. The tab and typed text stay.

**Chrome's warnings about dangerous sites (#380)**
- Chrome's "Dangerous site" warnings now work in the agents' shared browser.

### Code and tools

**Shorter code, same work (#395, #398, #410, #411, #412, #414, #424)**
- Seven pull requests rewrite most parts of Qorqbot in fewer lines. Nothing should change for you.
- An extension of your own that imports an internal name of Qorqbot may need a change.
- The Learning Applier sees all its open requests, not only the first 20 (#398).

**Mac build tools without known holes (#383)**
- The tools that build the Mac app move to versions without known security holes.

**Compaction harness takes its folders from settings (#378)**
- A developer script reads its folders from settings.

**Windows Edge sharing leaves (#377)**
- The unreleased sharing of Microsoft Edge tabs (#356) is gone. The agents' shared browser stays.

### Earlier in this version

**One preferences system, people, send later (#376)**
- Tell Ordubashy a lasting preference, for all agents or one skill, and approve the marked changes on a Signoff.
- Approve a message or email now and let it go out later.
- After a decision, the card says whether it was carried out, failed or could not be confirmed.
- When a usage limit is reached, Chat messages wait and are delivered afterwards.

**On-call: talk to a fast agent in the browser (#375)**
- Press Call and speak, or type, to a fast agent that knows your latest messages and Ordubashy's replies.
- It looks things up, writes to Ordubashy as you, and answers in text.

**An editor for the agents' instructions (#374)**
- The Agentic layer view, shown in Testing mode, edits skill files and your preferences. Role files are read-only.

**Chat holds your messages while a conversation is renewed (#373)**
- Messages you send meanwhile wait and arrive in order. One that cannot be delivered offers **Resend**.
- Reports open in one readable column. A draft for someone outside Qorqbot says **External**.
- When a restart cuts off a turn, the agent is told on resuming.

**Sessions replace permanent workers, and one scheduler (#372)**
- Ordubashy starts a session for each job. Eight are open at once; more wait.
- Reminders, recurring messages, routines and scheduled workflows share one scheduler, shown in the **Scheduled** tab.
- Gone: delegation, Task step plans, Viewbox, the Broadcast page and agents' control of terminals.

**Decisions reach the work; Expert sessions are saved (#371)**
- After Ordubashy records a decision, it checks for stale open work.
- Claude Code and Codex conversations run in `operations/expert-agents` or below are copied and kept.

**Requests don't get lost, and calendar events alert you in time (#370)**
- Ordubashy records each request of yours and what became of it. Unfinished ones come first in its inbox.
- An urgent reminder comes 15 and 5 minutes before each timed calendar event, also in Telegram when it is connected.
- A Signoff warns you when the same message was sent before and never confirmed.
- An agent whose conversation is full hands off to a new one.

**Back up and restore Qorqbot (#369)**
- `./qorqbot backup --to FOLDER` backs up a stopped Qorqbot and checks the backup.
- `./qorqbot restore` brings it back. All agents are off, and nothing goes out until `./qorqbot reopen`.
- Nightly backups can go to another disk. A failed one shows in the dashboard.
- An update keeps your tool, skill and connection changes in a role.

**Ordubashy without a separate supervisor (#368)**
- Server installations no longer need a supervisor process.
- Conversations are handed over at 400,000 tokens instead of 300,000, or earlier for smaller models.
- WhatsApp reads can search by text and time.

**Expert agents (#367)**
- Separate chats with their own work folder, in Testing mode only. No expert type is included.

**Registered notes and WhatsApp chat privacy (#366)**
- "Chat privacy" on the WhatsApp card sets each chat to Visible, Send-only or Hidden for agents.
- Notes stay in step with their files. Other files go into the project's `work` folder.

**Task outcomes, chat commands and a phone layout (#365)**
- A Task can hold required outcomes. Only you confirm or waive one, and the Task stays open until each is settled.
- `/compact` and `/clear` work in Chat.
- On a phone, Chat and Work are two full screens.

**A Watcher for dropped work (#364)**
- A new agent, on by default, looks every 4 hours for unrecorded requests, idle Tasks and stuck work, and tells Ordubashy.
- It runs on your own model account. `QORQUT_WATCHER_AT=off` switches it off.
- A Transcript checkbox marks an upload as a transcript.

**Short record ids, file editing and browser downloads (#363)**
- Agents see and type six-character ids for Tasks, Signoffs and projects. Old ids still work.
- You can edit text, Markdown and HTML files of a project in the file viewer.
- Agents can save a file from their browser.

**Built-in connections, calendar approval and flares (#362)**
- Google, Fastmail, Slack, WhatsApp, Telegram, OpenRouter and treg come with every download, off until set up.
- Calendar changes that invite or notify others need your Signoff on every connection.
- WhatsApp and Telegram can send files after your Signoff.
- Agents can flag a moment worth learning from. The Learning Applier reviews those daily.

**Signoffs in short queues, and a faster dashboard (#361)**
- Waiting Signoffs group into counted chips. A decision shows at once and the next of its kind opens.
- Only app updates pop up in the page. Desktop notifications remain.
- HTML files run their scripts in a sandbox that cannot read or act in Qorqbot.
- Focus notes are now Global Journal pages.

**Update Qorqbot from the dashboard (#360)**
- Settings > About downloads a newer release, installs it and restarts Qorqbot.
- An update carries your data forward: database, agent instructions, roles and settings. Your own edits are kept.
- If an update fails before the new version starts, your data and the old version are put back.

**A record of what agents did, and saved workflows (#359)**
- The Trace records what agents did. Agents can run saved workflows, now or on a schedule.
- Ordubashy creates Projects without asking you first.

**Agents start ready from one AGENTS.md (#358)**
- You no longer type `/role`. Claude Code and Codex agents start from the same `AGENTS.md`.
- Project `.env` secrets no longer appear on the command line that starts a terminal.

**File previews in the dashboard (#356), a new README (#357)**
- A click on a workspace file link in Chat opens the file in the right pane.
