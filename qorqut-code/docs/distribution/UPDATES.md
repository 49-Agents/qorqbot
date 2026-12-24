# Updating Qorqbot

When a newer release is available, a supported folder installation shows **Update** in the dashboard. Click it to
download the release. When the download is ready, click **Restart and update**. The page shows each step while Qorqbot
is down. Qorqbot then starts again at the same address. Updates do not install without a click.

A source checkout or an installation started without the folder launcher keeps the download link. On the Mac app,
you can also use the update that comes with a newer app download.

The update keeps your data and moves it forward when the new version needs changes. This includes the database,
managed agent instructions and agent roles and settings. Your own instruction edits are kept. If an instruction file
was changed both by you and by the release, Qorqbot stops the update and names the file. See
[Update details](UPDATE-CARRY.md) for the full list and the checks.

An installation made before treg, OpenRouter, Slack, WhatsApp or Google became built-in extension folders is carried
over by the update itself once your data has been saved, and otherwise at its first start. An installation that still
selects the earlier treg has its key and ceiling moved into treg's private folder, and the old entry and key file are removed.
An installation that still selects the earlier OpenRouter is carried over the same way: its key and its model and
provider move into OpenRouter's private folder, are read back, and only then do the old entry and key file go. An
installation that still selects the earlier Slack is carried over the same way: its connection record is split into
Slack's private folder (the two keys in the set-up file, the rest beside it), read back, and only then do the old entry
and record go. An installation made before WhatsApp became an extension folder is carried over in the same way. An
older entry for the Google connection or for the retired Google Calendar extension is taken out of the selection.

The update cannot proceed when the package is for another platform, a separately selected extension is unsupported,
an agent is still running in a terminal, or another Qorqbot process remains open. It also stops if the data cannot be
opened by the new version, a needed private folder is missing, an instruction change conflicts, a check fails, or
there is not enough disk space. The page gives the reason. Close terminal agents or remaining processes and try again
when the reason calls for it.

The download needs free space of at least six times the archive size and at least 2 GiB. The saved copy of your data
needs twice its size plus 512 MiB of free space. After a completed update, the two newest saved update records stay in
`.updates/`. Downloads in `.updates/downloads/` are kept separately.

If the update cannot finish before the new version starts, Qorqbot puts back the saved data and the old version, then
starts the old version again. If you ask Qorqbot to stop during an update, it finishes the update or puts the old version
back, then stays stopped. There is no automatic return to the old version after the new version has started.

If Qorqbot says an update was interrupted and cannot start, open a terminal in the Qorqbot folder and run:

```sh
./qorqbot update --recover
```

This restores the saved data when needed, then restores the old version. Start Qorqbot normally after recovery.

You can also update from an archive you downloaded yourself. Stop Qorqbot first and verify the expected checksum
through the trusted distribution channel. Then run:

```sh
./qorqbot update /path/to/qorqbot-VERSION-ubuntu24-x86_64.tar.gz --sha256 EXPECTED_SHA256
```

The same checks and data updates apply to this command. Start Qorqbot normally when it finishes.
