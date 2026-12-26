# WhatsApp

Ordubashy reads the owner's personal WhatsApp to catch them up, and proposes messages that are sent only after the owner
approves each one in a Signoff. WhatsApp is a built-in extension under the extension contract
([EXTENSION-CONTRACT.md](../../docs/EXTENSION-CONTRACT.md)): this folder holds its manifest (`extension.yaml`), its plugin
part (`plugin/`), its code (`code/qorqut_whatsapp`) and the source of its helper program (`native/`).

## What it does

- `whatsapp_read` reads the helper's message index: status, chats, messages and changes. It reads only; it does not mark a
  chat read and sends nothing.
- `whatsapp_send` proposes one exact plain-text message to an existing chat. Nothing is sent until the owner approves it. The
  approval queues one durable job; the helper submits it once under a request id derived from the job and never resends a
  recorded one. A send whose outcome stays unknown is never sent again.
- `whatsapp_send_file` proposes one file with an optional caption in the same way: an image, a video, an audio file, a
  voice note or any other document. It is copied once into the component's private outbox, frozen under its SHA-256, and
  sent by the same job once the owner approves exactly that file.
- `whatsapp_media` opens one received image, voice note, audio file, video or document, as described below. It reads only
  and needs no Signoff.
- All four tools are for the one Global Ordubashy the phone was linked for. A policy override cannot widen that.

## Contact times

While WhatsApp is ready, another extension may ask Qorqbot when there was last contact with a phone number or a
chat id without one (`<digits>@lid`)
([EXTENSION-CONTRACT.md](../../docs/EXTENSION-CONTRACT.md), section 10). WhatsApp answers from the helper's chat list
alone: the time of the newest message, received or sent, in the chat of that number or id. No message is read, and no group,
broadcast or status chat counts. A hidden chat and a send-only chat answer nothing.

## Sending a file

Ordubashy proposes one file to an existing chat with `whatsapp_send_file`. The source is a file below `exports/` or
`downloads/` of his own workspace (or a registered document) and `expected_sha256` is its exact SHA-256. The limits are the
owner's and live in `code/qorqut_whatsapp/media_send.py`: image 16 MiB, video 64 MiB, audio and voice 16 MiB, document
100 MiB, caption 1024 characters. An image must be a JPEG, PNG or WebP file; a voice note must be OGG/Opus, otherwise it
is sent as audio. The file is copied into `private/extensions/whatsapp/data/outbox/<sha256>` (mode 600 in a 700 folder)
and frozen in the Signoff with its name, kind, type, size, digest, the caption and a small thumbnail for an image. The
helper opens it there by that name alone, checks the size and digest itself and uploads it; nothing crosses the socket but
the digest. A job never deletes the copy: one file may be proposed to more than one chat, and every proposal names the same
copy. Each new proposal removes files older than 14 days and dates a copy it seals again from that proposal. A changed file,
chat or caption needs a new proposal; the owner may edit the caption only.

## Opening a file

Ordubashy opens one image, voice note, audio file, video or document with the `whatsapp_media` read (a `chat_id` and a `message_id` from `whatsapp_read`). It needs no Signoff and works on any version of the binding. Nothing is downloaded when a message arrives: the helper keeps each ordinary media message's download details privately and downloads only when a message is opened. The file is saved in Ordubashy's own downloads, `downloads/whatsapp/<chat>/<message>.<extension>` (a document keeps its own sanitised name), and reused on the next open when a file of the indexed size is already there. An audio message is also turned into text once, with the owner's OpenRouter connection when it is connected, and the text is saved beside the file; without it the file still opens and the answer says why there is no text. Files over 25 MiB are not downloaded. A view-once or disappearing message is never opened; Ordubashy is told it exists and that it can only be seen on the phone. A message that arrived before this was added, or whose file WhatsApp no longer has, can only be seen on the phone.

## Setting up

The owner presses Link a phone on the WhatsApp card in Settings > Connections, or Ordubashy starts it with
`extensions_setup`. The card shows a code and refreshes it every few seconds; the owner scans it in WhatsApp, Settings,
Linked devices, Link a device. After the scan Qorqbot finishes by itself: the managed-send secret, the account reference,
the trusted `whatsapp.send` worker and Ordubashy's grant to propose messages for approval. A code that runs out is not
reconnected: the card says so and the owner starts again. Disconnect stops the helper and moves the session, the message
index, the binding and the secret into a `disconnected-<time>` folder of the private folder, so nothing is deleted and a later
link starts clean; the helper cannot log the device out with WhatsApp itself, so the owner also removes it on the phone
(Settings, Linked devices).

Ordubashy never sees the code, its image or its path.

## What it sends to outside services

Only the helper talks to WhatsApp, through the unofficial linked-device protocol (the helper is built on whatsmeow). It
connects while the extension is ready and Ordubashy has it on, and while pairing. The Python code never contacts WhatsApp.
A media file is downloaded only when Ordubashy opens that message with `whatsapp_media`; nothing is downloaded when a
message arrives. While a file is proposed and its job runs, the file sits in the component's private outbox; the helper sends it to
WhatsApp only after the owner's approval. Nothing else is sent anywhere.

## What it stores

Everything private is in the installation's folder `private/extensions/whatsapp/`: `binding.json` (the agent, the helper's
path and digest, the sockets and the account reference), `send.key` (the managed-send secret), `linking.json` (present only
while a setup is unfinished) and `data/` (the linked-device session, the message index with its receipts, the pairing files
and the `outbox/` of a proposed file, which later proposals clean up after 14 days).
The helper's copy runs from `runtime/connectors/whatsapp-personal/`, its sockets are in `run/wa/`, its log is
`logs/whatsapp/receiver.log`. Signoffs and send jobs are in the installation's store. Uninstalling or removing the extension
keeps all of it; do not remove it while send jobs are pending.

## The helper

The Go helper in `native/` ships compiled inside every download for Linux x86-64 (Windows runs it through WSL2) and Apple
silicon Macs; users do not need Go. The helper is built by `python tools/build.py --work /absolute/private/build-directory`
(the pinned official Go container on Linux, the local Go toolchain with `--target macos-arm64`, optionally
`--sign-identity`). The build verifies module checksums, runs the race tests and packages the helper with its dependency
notices and its corresponding-source archive. Release preparation puts the built helper into `code/qorqut_whatsapp/` of the
shipped copy of this folder. A computer with no helper for its platform shows the card as needing attention and starts
nothing. The helper is GPL-3.0-only; see `LICENSE-SCOPE.md` and `SOURCE-AVAILABILITY.md`. The wire protocol between Qorqbot and
the helper is in [native/README.md](native/README.md).

A linked installation runs its own copy of the helper, below `runtime/connectors/whatsapp-personal/`. When a later version
brings another helper, WhatsApp's next start copies it beside the old one and points `binding.json` at it; the phone stays
linked. The old copy stays, so the version before can be started again. When there is no helper it can start, the card needs
attention and says why; the helper is never started without the chat privacy rules.

## Installations made before the contract

The launcher carries an older installation over once, before anything starts (`qorqut.bootstrap.whatsapp_carry_over`): the
binding, the secret, the marker and the data folder move into `private/extensions/whatsapp/` with their modes, the old
selection entry is removed, and a phone that was linked stays linked.
