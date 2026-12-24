# Full installation recovery

`FullRecoveryStore` creates one encrypted recovery generation of an installation.
It starts with a complete `BackupStore` generation (see [RECOVERY.md](RECOVERY.md)) and
adds, with a pinned
[restic 0.19.1](https://restic.readthedocs.io/en/stable/) snapshot, what that
generation leaves out because of its size: every registered project's `code/`
tree when it has one (including `.git` and worktrees) and a project's own `.git`. What a
`BackupStore` generation leaves out for another reason is not in a full backup either, above all the
sign-ins of connections; the result names it in `left_out`. A project without a `code/` folder is complete without it. Restic records symbolic links as links and
does not follow them, so a checkout link outside the project mount is preserved
without making that external location part of the backup.

## Make a full backup, step by step

Linux only. The packaged start does not know the recovery configuration, so the service is started by hand for the time
of the backup. Run everything in the Qorqbot folder, as the user who owns it. Close every open agent session in Chat
first: an open session refuses the backup (`recovery_not_quiescent`).

1. Once: make a private folder outside the Qorqbot folder, best on another disk. Put the program restic 0.19.1 there,
   from its official release, and write down its SHA-256 from the release's `SHA256SUMS`.

   ```sh
   umask 077
   FULL=/media/disk/qorqbot-full
   mkdir -p "$FULL/run"
   install -m 700 restic_0.19.1_linux_amd64 "$FULL/restic"
   head -c 32 /dev/urandom | base64 > "$FULL/password"
   ```

   Without the password nobody can read the backups. Keep a copy of `password` and of `recovery.json` in another safe
   place.

2. Once: write `$FULL/recovery.json`, with your own paths, the SHA-256 of restic and your user number (`id -u`).

   ```json
   {
     "schema_version": 1,
     "operations_root": "/home/anna/qorqbot/instance/operations",
     "socket_path": "/media/disk/qorqbot-full/run/recovery.sock",
     "repository": "/media/disk/qorqbot-full/repository",
     "password_file": "/media/disk/qorqbot-full/password",
     "authority_staging": "/media/disk/qorqbot-full/staging",
     "restic": {"executable": "/media/disk/qorqbot-full/restic", "sha256": "SHA-256 OF RESTIC", "command_timeout_seconds": 1800},
     "retention": {"daily": 7, "weekly": 4},
     "owner_uid": 1000,
     "initialize_repository": true
   }
   ```

   The disk must allow a socket and private rights. A disk with the FAT format does not.

3. Stop Qorqbot and start the service with the configuration:

   ```sh
   ./qorqbot stop
   umask 077
   LIST='import pathlib; from qorqut.bootstrap.initialize import load_prepared as load; '
   LIST+='print(*(f"--component={n}={p}" for n, p in load(pathlib.Path("runtime").resolve())[2].items()), sep="\n")'
   mapfile -t COMPONENTS < <(runtime/venv/bin/python -I -B -c "$LIST")
   runtime/venv/bin/python -I -B -m qorqut.service --workspace "$PWD/runtime/src" --instance-root "$PWD/instance" \
       "${COMPONENTS[@]}" --extensions-config "$PWD/instance/config/extensions.json" \
       --token-file "$PWD/instance/config/owner-token" --host 127.0.0.1 --port 1049 \
       --recovery-config "$FULL/recovery.json" &
   SERVICE=$!
   until [ -S "$FULL/run/recovery.sock" ]; do kill -0 $SERVICE || exit 1; sleep 1; done
   ```

   Use no agent while the service runs this way: it does not have the environment that `./qorqbot` gives it.

4. Make the backup, check it, and stop the service:

   ```sh
   ID=$(runtime/venv/bin/python -c 'import uuid; print(uuid.uuid4())')
   runtime/venv/bin/python -I -B -m qorqut.storage.recovery_admin --instance-root "$PWD/instance" \
       --config "$FULL/recovery.json" create "$ID" && echo "The backup $ID is complete."
   kill $SERVICE; wait $SERVICE
   ./qorqbot
   ```

   `create` already reads the whole backup back once. An answer without `"ok": true` is a failed backup, and
   its `code` names the kind of failure. The service writes its log in this terminal.

To bring it back, see [Backup and restore](../../../docs/BACKUP-AND-RESTORE.md#restore): `./qorqbot restore --full`
with the same `recovery.json`.

## How it works

The caller passes `create(generation_id, quiescence=...)` a trusted context
manager. Its `__enter__` must return only after the service, every project
writer, an explicit legacy-host inventory, and browser writer leases are drained.
The store deliberately has no boolean, PID check or claimed token that could
assert consistency without causing it. The scope remains entered while the SQLite
snapshot and encrypted filesystem snapshot are made. If either capture or verification fails, no retention runs and
the short-lived unencrypted authority staging copy is erased.

Provision restic outside the project mounts and construct `ResticBinary` with
the executable and its SHA-256 from the official release's `SHA256SUMS`; the
module verifies that digest and requires exactly version 0.19.1 before use. The
repository, password file and authority staging directory must each be outside the
project mount, must not overlap one another, and cannot cross symlinks. The
password is supplied only with restic's password-file option; command output is
captured and never logged by this module. A repository must already be initialized
unless the trusted caller sets `initialize_repository=True` for a newly created
empty path; that prevents capture from initializing an unrelated directory. Every
restic command re-hashes the pinned executable and has a configured bounded timeout.
Repository verification runs `restic check --read-data-subset=100%` before a new
generation can cause `forget --prune` retention. Only tagged full recovery snapshots
participate in the bounded daily/weekly retention policy; they use a stable
installation host grouping so each generation's unique staging path does not defeat
retention.

Nothing inside the project trees that restic captures is excluded. The recovery-administration config is
intentionally external: it references the repository, password file, staging and
local socket, so it must never be captured inside the generation it controls.

`restore(generation_id, destination)` rehearses into an empty directory outside
the live projects root. `restore_original_root(generation_id, quiescence=...)`
prepares an original-path restore after the trusted caller has retired that root:
the original root must be absent or empty, all installation writers must stay
quiesced, and the method refuses to merge or overwrite a nonempty root. Both
library paths close SQLite maintenance and file-authority gates, retain original
absolute database bindings, and start no service. They bring back the operations folder only. An owner uses
`./qorqbot restore --full`, which also places the other parts of the installation and checks that it starts. The API has no per-project
restore because SQLite is installation authority: restoring one project while
others continue would silently roll back their shared operational state.

`Runtime.recovery_quiescence()` supplies the in-process portion of the trusted
context. It closes mutation admission and waits for admitted applications, then
uses bounded `stop(timeout=...)` joins for signoffs and the attached background
service. Runtime integration registers a controller (or a verified known-zero
inventory) for every writer class, including the browser class. The
saved maintenance gate is closed only while every writer is proved stopped, and
it is opened again on every exit. This process accepts mutations again with it,
except when a writer is not proved stopped (it is asked again every few seconds
until it is), a service did not start again, or the database file was replaced
(both need a restart of Qorqbot). A process that ends inside the window leaves
the gate closed with a record of who closed it, and the next start opens it; see
`storage/maintenance_gate.py`. Live managed agent sessions refuse the window (`recovery_not_quiescent`); the owner ends them in Chat first.

The context manager yields the barrier's active proof (`qorqut_operations.storage.RecoveryBarrierProof`), issued only after
every drain and freeze succeeded, the boundary is closed, claims are clear and the exclusive installation lock is held. It
is the issuing window itself, not a flag: `verify_active()` refuses it outside that window, in another thread or process,
and after the frozen database file is replaced; `require_database(database)` also refuses any other database. It is
revoked before anything is thawed, resumed or unlocked, on every exit, and never valid in a later window. A second window
(for example recovery administration while the nightly capture holds one) is refused as retryable without touching the
running one. The nightly capture and recovery administration are recovery orchestrators: the barrier does not drain them,
and shutdown drains them first; one whose capture is still in flight keeps every service below it, write admission and
SQLite untouched and the shutdown incomplete. Shutdown's own refusal of new mutations (`begin_shutdown`) is independent of
the window's: a window thawing while the stop waits cannot reopen them, and no window starts once shutdown has begun.
See `docs/v1.2/RUNTIME_LIFETIME.md`.

## Local recovery administration

`RecoveryAdministration` is an inert library controller for the three safe online
operations: `create`, `verify`, and `list`. Composition supplies its real
`Runtime.recovery_quiescence` context factory and starts it only after the runtime
is fully composed. It does not accept a claimed-quiescent value, use application
mutation admission, or run as the background worker, so capture cannot wait for
itself. Restore is deliberately absent from this interface: it needs a stopped
installation and is the command `./qorqbot restore --full`.

The controller listens only on the absolute `socket_path` in a small mode-0600
private host configuration, outside the projects mount. It refuses symlinked,
FIFO, public-parent, or pre-existing socket paths, verifies Linux `SO_PEERCRED`
against the configured owner UID, and bounds each JSON line request and response.
It returns only generation, snapshot, and timestamp data and never returns command
output, repository paths, or password references. `python -m
qorqut.storage.recovery_admin --instance-root INSTANCE --config PRIVATE.json
create GENERATION_UUID` is a local UDS client; it is not an HTTP/MCP command. It ends
with an exit code other than 0 when the answer is not `"ok": true`.

The config has exact schema version 1 and references the pinned restic executable
and SHA-256, repository, password file, authority staging directory, retention,
owner UID, and the operations root of the installation. All recovery paths must be absolute,
non-overlapping, and outside the projects mount. Starting the controller creates
no repository implicitly beyond the explicit `initialize_repository` contract of
`FullRecoveryStore`; stopping waits a bounded time and reports an in-flight capture
instead of claiming it has stopped.
