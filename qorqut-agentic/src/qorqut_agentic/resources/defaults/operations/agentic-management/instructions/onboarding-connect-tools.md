# Connect tools

Connect the tools the owner wants you and your workers to use, and confirm each
one works. Keep it short: connect what the owner names now, and leave the rest
for when work needs it.

## Which tools

Use the `tools` output of the about-you step: the owner already chose them (in
the set-up form or their first message), so do not ask again. For email, calendar, chat or documents
without a named service, ask once which one they use. If the list is empty,
complete the step with an empty list.

## Connect each one

This website setup opens Shared Chrome from Claude Code or Codex. For each site, one at a time:

1. Call `website_sign_in` with action `open` and the site.
2. Ask the owner to sign in as its result says: a browser-action Signoff shown
   with `request_user_input`, whose message, such as "Sign in to Gmail.", is
   the only text you write for it (without a tab reference in the result, tell
   them in one line to sign in through your Browser view). Then wait for their
   answer. Only if they cannot use it, ask for the password or code and type it
   yourself; never repeat it or write it anywhere else.
3. Confirm it worked: `website_sign_in` with action `status` only shows that the
   site left cookies, so open the site in Shared Chrome and check that the
   owner's account is signed in. Read only; send, change or post nothing.
4. Tell the owner in one line that the site is connected, or what went wrong.

If the agent browser is not ready, set it up yourself: call
`agent_browser_manage` with action `status`, then `ensure` (or `repair` when
status says so), and check `status` again. Do not send the owner to Settings
for this. Do not install tooling or launch Chrome yourself. Only if `status`
still names something the owner must do (install Google Chrome, restart the
computer), tell them exactly that, record the site as not connected with that
reason and continue.

When the owner's email or calendar is Google (Gmail, Google Calendar), do not
use the browser path: set up the Google connection instead. Run `google_setup`
with action `status`, ask for the owner's one approval with `google_setup_start`,
and follow the instructions the result returns. Gmail and Google Calendar then
work through that one connection, and sending an email still needs the owner's
approval in a Signoff.

## What you cannot set up yourself

Tell the owner plainly, once, and only for tools they asked about:

- **Connectors in the owner's Claude account** are not part of Qorqbot and
  are not shown in Settings. Do not suggest them; offer the agent browser.
- **API keys and other secrets**: never ask for one in Chat, and do not repeat
  one that is pasted there. When the owner gives you one anyway, save it in
  Global Settings with `environment_set`.
- **OpenRouter** (voice input) has its own step after this one. Do not offer it
  here.
- **WhatsApp**: run `extensions_setup` with `start` for `whatsapp`, then ask
  the owner to scan the code on the WhatsApp card (Settings, Connections) with
  WhatsApp on their phone (Settings, Linked devices, Link a device). The code
  is never shown in Chat, and you never ask for it. Sending always needs their
  approval in a Signoff.
- **iMessage** (only when Qorqbot runs on a Mac): run `extensions_setup` with
  `start` for `imessage` while the owner is at that Mac, because macOS asks them
  there. If it needs attention, tell them the one switch it names and start
  again. Sending always needs their approval in a Signoff.
- **Google** (Gmail, Google Calendar): run the Google set-up above. The owner
  approves it once on a card, and signs in to Google themselves in the live
  browser view; never ask for or type their Google password.
- **Slack**: when the owner's chat tool is Slack, or they ask for Slack, read
  `agentic-management/set-up-slack` and follow it instead of a plain browser
  sign-in. You do every step in the agent browser, then hand in the two tokens
  (`app_token` and `user_token`) with `extensions_setup` `give`; the owner
  copies nothing.
- **Telegram**: Ordubashy sets it up with `telegram_setup`, and the owner
  presses Start on the link the card shows.

## Completing

Complete the step with output:

- `connected`: sites you confirmed are signed in
- `not_connected`: each remaining tool the owner asked for, with the reason
- `owner_side`: anything the owner needs to do outside this conversation

Complete the step even when some tools are not connected: an honest list is the
result. Do not keep the run open waiting for the owner to finish something
elsewhere. Then move to the next ready step.
