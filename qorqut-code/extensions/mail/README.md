# Email engine

The email engine of a Qorqbot installation, as one built-in extension. The engine is a small program (`python -m engine_email`)
that the service runs as a child on a loopback port. The Google extension hands it the owner's Gmail account, and Ordubashy's
Gmail tools read and send through it. The same extension runs the writer of the new-mail note: about every ten minutes it asks the
engine whether mail has arrived and, when it has, writes one inbox note for the configured Ordubashy. The note names the
mailbox, the sender and the subject, never the text.

The extension follows the [extension contract](../../docs/EXTENSION-CONTRACT.md). It is one built-in folder:

```
extension.yaml
code/pyproject.toml
code/qorqut_mail/
```

Its manifest says `runs: always`: the set-up kind is `none`, it declares no tool and no agent has anything of it to switch, so
its two services start with the service whenever the extension is loaded and stop with it. They are `mail_engine` (the engine
as a child process, started again after a stop and handed the accounts of the extensions that list one) and `mail_arrivals`
(the note writer). The code of both stays in the host package `qorqut.mail_engine`, which the Google extension also uses for its
engine client. The extension adds the inbox source `mail_arrivals`, whose stored events stay readable.

## Files

The engine's database, its endpoint file and the arrival cursors are in `private/extensions/mail/` of the installation (folder
0700, files 0600). An installation made before this extension kept them in `private/mail-engine/`; the carry-over
`qorqut.bootstrap.mail_carry_over` moves that folder by one rename while no engine runs, so the cursors are kept and no mail is
noted twice. The engine's log is `logs/mail-engine/engine.log`. The running engine's `owner.json` beside the
endpoint file says which installation, start and process it belongs to, so that after a crash only this installation's own engine
is stopped and replaced ([what to do when mail stays unavailable](../../docs/INSTALLATION.md)).

## What it does not do

It reads no key, contacts no provider and has no tool. The engine holds an account's credentials in memory only, handed over by
the extension that owns the connection after each start of the engine.
