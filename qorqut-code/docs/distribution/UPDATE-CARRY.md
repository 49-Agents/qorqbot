# Data carried by a native update

The new runtime checks the existing database against its ordered upgrade states and checks the installed instruction
layer against its exported sources. It refuses an unknown database, a conflicting instruction edit, a missing private
folder, an unsupported instruction layout or unfinished update, an agent package conflict, or a failed final check.
An edit in a file that the new release also changes is a conflict. The update does not merge it.

The updater checks free space before copying: twice the bytes being saved plus 512 MiB. It saves these instance paths:

| Path | Reason |
| --- | --- |
| `operations/.runtime/operations.sqlite3`, `-wal` and `-shm` | Database changes and agent pins. |
| `operations/agentic` | Instruction files, the Git index and history. |
| `operations/.runtime/agentic` | Instruction state, the change feed and its write-ahead files. |
| `operations/.runtime/agentic-verified` | Cached checks of saved instruction history. |
| `config` | The instruction record, its history and temporary files from publishing the record. |
| `operations/.runtime/artifacts` | Published agent roles and plugins. |
| `operations/context-graph`, `operations/.runtime/context` | The Context store, which the update creates when it is missing. |
| `private/mail-engine`, `private/slack`, `private/whatsapp`, `private/whatsapp-personal-send.key`, `private/whatsapp-setup.json` | The old places of extension files that the update moves. |
| `private/extensions/` with `treg`, `mail`, `openrouter`, `slack`, `telegram`, `google`, `fastmail`, and WhatsApp's `binding.json`, `send.key` and `linking.json` | The new places of these files. |
| `private/extensions/whatsapp/data` | Only while `private/whatsapp` still exists. The WhatsApp message index can be large, and no other update touches it. |

The lifetime lock and `operations/.runtime/locks` are excluded: they carry no data and the lifetime lock is held during
restore. Backup requests naming either lock or a parent folder are refused. A lock inside a saved folder is saved with
that folder. The updater records file sizes, hashes and modes, then reads the copy back before changing the instance.
Links inside saved folders are copied as links.

The backup and restore tool (`runtime/update_carry.py`) runs under the system Python with the standard library only,
while `runtime/` is being replaced. It makes no system-specific call of its own: it uses the system layer
(`qorqut-system`) from the source tree shipped in `runtime/src/qorqut-system/src`, imported when the tool loads. It
cannot use the layer installed in `runtime/venv`, and it refuses to load when the shipped source is missing.

With the service stopped, the new runtime takes instance ownership. It updates the database, updates the instruction
layer, adopts roles and plugins, then checks that both the database and instruction installation open. It passes its
already-held owner to the runtime used for adoption. That runtime closes its resources before releasing the owner; the
final checks take ownership again. If ownership cannot be taken again, the update fails before those checks write.

An uncommitted edit is committed first with the update version in its message. The product accepts editable paths in
`plugins/<id>/...` and `user-preferences/...`; edits in other areas are refused. An edit made outside the product is
scanned into the change feed first. An edit already committed in Git is scanned without another commit. If the
instruction state has a nonempty write-ahead file, the read-only check reports
that a checkpoint is needed without opening the instruction plan. After backup, the update checkpoints it, checks the
instructions, and then either continues or refuses and restores the backup.

On failure, the updater restores saved bytes and modes, removes files added inside saved folders, and keeps existing
folders in place. Restoration can be repeated after interruption. If the updater cannot regain the instance lock after
the new runtime exits, it leaves the saved update in place and does not restore data. `./qorqbot update --recover`
can restore it once the other program has stopped. The previous runtime is then restored by the updater. This path only
applies before the new version starts; it is not a way back after startup.

The release qualification runs these paths on real packages with `check_native.py --previous-archive` (see the release runbook).
