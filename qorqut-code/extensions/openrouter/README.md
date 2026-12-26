# OpenRouter

A Qorqbot extension for [OpenRouter](https://openrouter.ai), a hosted gateway to models from many providers behind one key.
It keeps the owner's own OpenRouter key and uses it for voice input: the owner speaks a Chat message, the recording goes to
OpenRouter and the text comes back into the message box.

Each owner connects their own OpenRouter account and pays OpenRouter directly. Nothing is resold and no account is shared:
OpenRouter's terms do not allow reselling API access, and this extension never routes one owner's use through another key.

The extension follows the [extension contract](../../docs/EXTENSION-CONTRACT.md). It is one built-in folder:

```
extension.yaml
plugin/skills/openrouter/SKILL.md
plugin/instructions/setup.md
code/pyproject.toml
code/qorqut_openrouter/
```

Qorqbot finds it at start, draws its card in Settings, Connections, and supplies the set-up tool, the private folder and the
checks every owner route gets. The factory, the load and `install` read no key and no settings file, start nothing and contact
nothing. A download carries the folder and builds no wheel for it.

- It gives one Global read for the configured Ordubashy, `openrouter_status`: whether OpenRouter is connected, what it is
  used for and how the owner connects it. Once connected it also reports the key's spending limit and use. It never returns
  the key. Under the contract the tool reaches an agent only while the extension is `ready` and switched on for that agent;
  the manifest allows and turns it on for Ordubashy alone.
- It gives one owner route, `POST /api/root/extensions/openrouter/transcribe`, which turns one recording into text. Qorqbot
  runs it only for the installation owner's own dashboard, with no `Authorization` header, once OpenRouter is `ready`, after
  the Origin and CSRF checks every owner route gets.

## Connecting

On the OpenRouter card the owner presses **Sign in**, or **Paste a key**. Ordubashy can also hand a key in with
`extensions_setup` (the guide `plugin/instructions/setup.md` comes with its `status` and `start`), or name a Global Settings
variable that holds one with `settings_set` (setting `extension_key`). Whichever way a key arrives, it is checked with
OpenRouter before it is saved, and a key OpenRouter refuses is not saved.

Signing in is the owner's alone. The card sends the browser to OpenRouter's own sign-in page with only a SHA-256 challenge of a
one-time secret that the service keeps in memory (PKCE, S256). The owner signs in or creates an account there and approves.
OpenRouter sends the browser back to the dashboard with a one-time code, and the service trades the code and the secret for
the owner's key. A code from any other sign-in fails at OpenRouter because its challenge does not match. A sign-in not finished
within 15 minutes, or interrupted by a service restart, is started again, and a key pasted or a disconnect meanwhile ends the
open sign-in, so a late return can never replace a key that was set another way.

OpenRouter can only send the browser back to a dashboard opened on this computer (`localhost`, `127.0.0.1`) or served over
https. On any other address Sign in is refused with that explanation and the owner presses **Paste a key** instead.

The key is kept in `private/extensions/openrouter/setup.json` with the installation's private-file rules (folders 0700, files
0600), as the owner typed it. It is read only for a call that needs OpenRouter and is never returned to the dashboard or an
agent. An installation made before the contract (an entry in `config/extensions.json`, a key in `config/openrouter-key`) is
carried over at the next start: the key moves into the private folder and the entry's model and provider move into
`settings.json`, both are read back, and only then do the old entry and key file leave. If the private folder already holds
a different key or different settings, those are kept and the old values stay where they were or are saved beside them as
`carried-over.json`; nothing is printed but one fixed line.

## Voice input

In Chat the owner presses the microphone beside Send, or Ctrl+Shift+Space, speaks, and presses again. Escape discards the
recording. The browser records up to 15 minutes and posts the recording to `transcribe`; the service uploads it to
OpenRouter's `/api/v1/audio/transcriptions` with the owner's key and the configured model, and returns the text and what
OpenRouter charged. The text is inserted at the cursor for the owner to check; nothing is sent as a message.

The default model is `openai/whisper-large-v3-turbo`, and OpenRouter is asked to run it on Groq first, chosen for speed
(DeepInfra is the cheapest provider for that model); it uses another provider when Groq cannot serve the request. To change
either, the owner puts `settings.json` in OpenRouter's private folder (`private/extensions/openrouter/settings.json`); an empty
`transcription_provider` leaves the choice to OpenRouter, and a missing key keeps its default:

    {"transcription_model": "openai/gpt-4o-mini-transcribe", "transcription_provider": "openai"}

The file is read when a call needs it, never at start. A missing file means the defaults; a file that cannot be read, names
another setting or holds a value that is not a model id or a provider is refused with one fixed sentence at the call.

A recording may be up to 20 MB. The microphone needs the dashboard opened on this computer or over https, the same as the
browser's own rule for microphone access.

## What it sends to OpenRouter

- Finishing a sign-in carries the one-time code and its secret, and no key.
- Reading the key's limit and use, and checking a key before it is saved, carry the owner's key.
- A transcription carries the owner's key, the recording and the model name.
- Redirects are never followed, so the key is sent to `openrouter.ai` only.

## What it does not do

It owns no database table, worker, job or schema, keeps no recording or transcript and records nothing in the host's
history. It does not run chat models, replace the command-line Context processing, give agents a model or an OpenRouter
tool, top up the balance or create the OpenRouter account.
