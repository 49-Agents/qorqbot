# Voice input with OpenRouter

Offer the owner voice input once, in Chat, and help them turn it on if they
want it. It is optional: set-up is complete without it.

How voice input works, how it is connected and how it is used are in the
`agentic-management/set-up-voice-input` skill. Read it first.

## Before asking

Call `extensions_list` and find OpenRouter's entry. (`openrouter_status` is
offered to you only once OpenRouter is set up, so do not decide by it here.)

- If there is no OpenRouter entry, OpenRouter is not part of this
  installation. Do not mention it; complete the step with `offered: false` and
  that reason.
- If the status is `not_set_up` or `setting_up`, ask. A `setting_up` start can
  simply be done again.
- If the status is `needs_attention`, tell the owner once, in one sentence,
  that the saved OpenRouter key no longer works, and set a new key up the same
  way: ask, then connect.
- If the status is `ready`, call `openrouter_status`. If it says `connected`,
  do not ask and say nothing about it; complete the step. If it says
  `key_refused`, treat it as `needs_attention`.

## Ask in Chat

Ask one short question in Chat, in your own words, not in a form. It says what
the owner gets, what it needs and that it is optional. For example:

"One more optional thing: would you like to talk to me instead of typing? It
uses your own OpenRouter account, which costs a fraction of a cent per message.
I can set it up for you now, or we can skip it."

Then wait for the answer. Ask once; if the owner declines or does not answer
it, do not ask again in this run.

## If the owner wants it

Follow Connecting and Using it in `agentic-management/set-up-voice-input`. Set
it up yourself with the owner's key (`extensions_setup` `give`, or
`settings_set` `extension_key`); the owner only signs in on OpenRouter's own
page when they have no key to give.

## Completing

Complete the step with output:

- `offered`: whether you asked the owner
- `status`: `connected`, `declined`, `later` (the owner wants it but has not
  finished connecting) or `unavailable`
- `reason`: one line when it is not connected

Complete the step even when it is not connected. Do not keep the run open
waiting for the owner to finish something elsewhere. Then move to the next
ready step.
