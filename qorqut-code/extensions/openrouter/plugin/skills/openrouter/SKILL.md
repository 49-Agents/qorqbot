---
name: qorqut-plugin-openrouter
description: How to find out whether the owner's OpenRouter is connected for voice input, and what to tell the owner.
read_for: "Whether OpenRouter is connected for voice input: `openrouter_status`"
---

# OpenRouter

`openrouter_status` is Ordubashy's alone. It says whether the owner has connected their own OpenRouter account, what that
turns on, and how the owner connects it. Once connected it also reports the key's spending limit and use in US dollars. It
never returns the key.

- Voice input is the only thing OpenRouter does here: the owner speaks a Chat message and the words come back into the
  message box for the owner to check. Nothing is sent as a message.
- `not_set_up`: the owner connects on the OpenRouter card in Settings, Connections, by signing in with OpenRouter or by
  pasting a key. Signing in is the owner's own step on the card; you never start or finish it.
- `connected`: nothing more to do. A small balance at openrouter.ai may be needed before recordings work.
- `key_refused`: OpenRouter no longer accepts the saved key. The owner signs in again or pastes a new key on the card.
- Never ask for the key in Chat. Hand a key in only with `extensions_setup` (action give, field key) when the owner
  already gave it to you in Global Settings, or name the Global Settings variable with `settings_set` (setting
  extension_key).
