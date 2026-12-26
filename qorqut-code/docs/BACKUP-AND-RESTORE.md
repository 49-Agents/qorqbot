# Backup and restore

This guide is for the owner of a Qorqbot installation. It says how to make a
backup, how to check it, and how to bring Qorqbot back after a loss.

You can read it without Qorqbot: in the Linux and Mac packages it is
`runtime/BACKUP-AND-RESTORE.txt`, in the Windows ZIP it is beside `README.txt`.

Run every command in the Qorqbot folder, the one that holds the file `qorqbot`.
The commands were run on Linux. They were not run on macOS or on Windows.

## Before you need it

Write down two things and keep them outside the computer:

1. **The folder of Qorqbot**, for example `/home/anna/qorqbot`. A backup can only
   be restored in the same folder. A new computer therefore needs the same user
   name, or use a folder outside your home folder from the start.
2. **The version of Qorqbot.** A backup is restored with the version that made it.
   Update Qorqbot after the restore. Keep the package file of your version beside
   your backups.

## Make a backup

Choose a folder outside the Qorqbot folder, best on another disk. Name a folder on
the disk, not the disk itself. Then Qorqbot notices when the disk is not connected.
The folder must hold only backups: Qorqbot makes it private, and refuses one that
holds anything else. A new folder is made if the folder above it is there.

```sh
./qorqbot stop
./qorqbot backup --to /media/disk/qorqbot-backups
./qorqbot
```

The command makes one backup, checks it, and prints what is not in it.

- **The folder holds secrets and is not encrypted.** It also holds the names of
  WhatsApp chats that you hid. Keep it in a place that only you can read.
- **Project code is not in it**, because it can be very large. Keep the code in its
  own repository, or copy the stopped folder as described below.
- A backup is larger than the one of an older version, because it now holds
  everything that a start needs: about 8 MB in place of 3.5 MB for a small
  installation, and about 330 MB in place of 80 MB for a large one.

### The backup of every night

Qorqbot can also make a backup each night while it runs. It keeps the last 7 days
and the last 4 weeks. After an update from an older version it keeps the old and
the new backups side by side for some weeks. A large installation can then need
about 4.5 GB for them.

These backups lie **inside** the Qorqbot folder, in
`instance/operations/.runtime/backups`. They do not help when that folder or the
disk is lost. `./qorqbot status` says so. To keep them elsewhere:

1. Make a folder for them on another disk, for example
   `/media/disk/qorqbot-nightly`. It must hold only backups. Qorqbot does not make
   this folder, so that no backup lands in the wrong place when the disk is not
   connected.
2. Write the file `instance/config/backup.json`:

   ```json
   {"folder": "/media/disk/qorqbot-nightly"}
   ```

3. Restart Qorqbot. It reads the file only when it starts. Backups made before stay
   where they are.

If the file is not right, or the folder is not there, Qorqbot makes no nightly backup
and shows a card that says what to correct.

Use another folder than for `backup --to`. In a shared folder the rule of 7 days and 4
weeks also removes the backups that you made yourself. If the computer stops during a
nightly backup, a folder whose name starts with `.incomplete-` can stay on the other
disk. You can delete it while Qorqbot is stopped.

### Copy the stopped folder

A copy of the whole Qorqbot folder is a backup too. It holds everything, also the
project code, the sign-ins and the other secrets. Stop Qorqbot first. After a
crash, restart the computer first, and if Qorqbot started by itself, stop it with
its command before you copy.

```sh
./qorqbot stop
cp -a /home/anna/qorqbot /media/disk/qorqbot-copy
```

The copy alone is not enough when the original folder is gone: to put it back, use
`./qorqbot restore --copy`, as described below. A copy has no checksums, so a
damaged file in it cannot always be found.

### The full backup

A full backup is like a nightly one, and it also holds the project code. It is
encrypted. It is meant for people who run servers: it needs the program restic
0.19.1, a settings file written by hand, and a Qorqbot that was started with that
file. The steps are in `FULL-RECOVERY.md`, beside the source of Qorqbot, in
`runtime/src/qorqut-code/app/qorqut/storage/`.

## If a backup fails

Qorqbot shows a card, and `./qorqbot status` says the same. The text names what was
wrong and what to do. Four cases:

- **Something changed during the backup, or a change was not finished yet.** Make
  the backup again in a few minutes.
- **A part cannot be saved.** The text names the part. Repair or remove what it
  names, then make the backup again.
- **A document was changed outside Qorqbot.** The text names it. Open it in Qorqbot,
  check it, make a small change and save it.
- **There is not enough free space.** Free some space. Qorqbot does not delete a
  complete backup to make room.

No failed backup replaces a good one.

## Restore

The commands first check everything. Nothing is placed before all checks have
passed. Nothing that was there is deleted: a file with other content moves to
`instance/restore-replaced`, and the command names it.

### 1. Put Qorqbot there

**The whole folder is lost.** Unpack the same version in the same place:

```sh
tar -xzf qorqbot-VERSION-ubuntu24-x86_64.tar.gz -C /home/anna
cd /home/anna/qorqbot
```

Do not start Qorqbot now. A start would set up a new, empty installation.

**Only `instance/operations` is lost or damaged, or the database file was
replaced.** Stop Qorqbot and move what is left of the folder away:

```sh
./qorqbot stop
mv instance/operations instance/operations.damaged
```

### 2. Choose the backup

```sh
./qorqbot restore --from /media/disk/qorqbot-backups --list
```

### 3. Restore it

```sh
./qorqbot restore --from /media/disk/qorqbot-backups --backup ID --original-will-not-run-again
```

`ID` is the long name from the list. Without the last option the command only
checks the backup and changes nothing.

**What the last option means.** You say that the old installation will not run
again, for example because its disk is lost. Qorqbot does not notice by itself that
the original also runs. Do not start both. Two running copies could both send
messages and answer you, and their records go apart.

For a copy of the stopped folder:

```sh
./qorqbot restore --copy /media/disk/qorqbot-copy --original-will-not-run-again
```

The command only reads the copy. It needs the same space once more. A document that
was changed outside Qorqbot, or that is damaged, comes back as it is in the copy. The
command names it, and no backup can be made until you have checked and saved it.

For a full backup:

```sh
./qorqbot restore --full /path/to/recovery.json --list
./qorqbot restore --full /path/to/recovery.json --backup ID --original-will-not-run-again
```

If the command stops in the middle, for example after a power failure, run the same
command again.

### 4. Open Qorqbot and look before you connect

Do this in this order. After a restore, Qorqbot knows nothing of what happened
after the day of the backup.

1. Open it and start it:

   ```sh
   ./qorqbot reopen
   ./qorqbot
   ```

2. **Look through the waiting approvals, and the actions that the restore
   stopped.** You find both in Signoffs. An approved action that had not started is
   stopped by the restore, because it may already be done. For each one, look in
   the mailbox, in Slack or in the calendar whether it was done. Reject what was
   done. Propose again what was not.
3. **Pause the routines and schedules that should not run.** Each schedule and each
   reminder that was due runs once, soon after the start.
4. **Connect again** what is not connected. See the list below.
5. **Write to each agent that should work again.** All agents are off after a
   restore. A message from you turns one on. An agent can then repeat work of its
   own that it did after the day of the backup. The Watcher takes no message: turn
   it on with **Turn on** in its view.

Two routines run without an agent and so are not off: the one that extracts
learnings, which can cost money, and the download of a project's own backups.

The command also prints the names of agents that never had a session. There was
nothing to turn off for them. After a nightly or a full backup they cannot work
before you sign in to Claude Code or Codex again. So sign in last.

## What is not in a backup

A nightly and a full backup leave these out on purpose. A copy of the stopped
folder holds them all.

| Not saved | What to do after a restore |
|---|---|
| Sign-ins of your connections: mail, calendar, Slack, WhatsApp, Telegram, treg, OpenRouter | Connect each one again. |
| Sign-ins of Claude Code, Codex and your Qorqbot account | Sign in again. |
| Web sign-ins in the agents' browsers | Sign in again. |
| Received WhatsApp messages | Most of them are normally still on your phone. Link WhatsApp again. Qorqbot may then get only a part of the older messages. |
| Records of mail changes made by agents, and WhatsApp files that wait for your approval | Sent mails and drafts are in your mailbox. If a mail change was unfinished, check it there. Propose a waiting file again. |
| Your price limit for treg lookups | Set it again right after you connect treg. Until then it is 1.00 US dollar for one lookup. |
| Waiting Telegram messages | Send the message again. |
| Unfinished work of the Overseer | What the Overseer was applying is gone. Let it run again. |
| Owner token | The restore writes a new one if there is none. |
| Project code (only the full backup holds it) | Get it from its own repository. |
| Logs, search indexes, downloaded programs | Nothing. Qorqbot makes them again. |

Files that an agent opened from WhatsApp or Telegram are saved.

**Hidden WhatsApp chats.** Both kinds of backup save your choices. If the choices
of the present installation are still there, the restore keeps them. Otherwise they
are those of the day of the backup: a chat that you hid after that day is visible
again until you hide it again. So check the list directly after you link WhatsApp.
If you link another WhatsApp account, the choices do not fit it. If the choices
were damaged on the day of the backup, WhatsApp stays off after the restore, and the
command names the file to move away. A backup by an older version does not hold
the choices.

**Telegram.** A Telegram message that arrived just before the backup can still turn
its agent on once Telegram is connected again.

**Expert agents.** Expert sessions come back with their files. Their conversations
do not; each starts a new one. If an expert was working during the backup, the
backup names it. Look through its folder, or use the backup of the night before.

**A lost or stolen computer.** Access keys of expert agents from before the restore
stop working when you open the session again. If the old computer was lost or
stolen, open each expert session once after the restore, or archive the sessions
you no longer need. Change the passwords of your connections as well.

## If changes stay paused

**Qorqbot runs and shows a card that changes are paused.** Restart Qorqbot.

**Qorqbot does not start and says that it is closed.** It stays closed after a
restore, and after a backup by an older version that did not finish. Make sure that
Qorqbot is stopped, then run:

```sh
./qorqbot reopen
```

After that, start Qorqbot again. `reopen` may first ask you about the database file;
its message says what to do. If it cannot open Qorqbot, it says why and changes
nothing. `./qorqbot status` says why Qorqbot is closed.

**The database file was replaced or copied by hand.** `reopen` then refuses. Move the
folder `instance/operations` away and restore a backup, as described above.

**Qorqbot does not start for another reason.** The part "If Qorqbot does not start" in
`README.txt` of the package has the steps.
