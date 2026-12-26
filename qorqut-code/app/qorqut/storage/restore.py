import argparse
from contextlib import closing, contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import sqlite3
import sys
import tarfile

from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.storage.database import Database
from qorqut_system import locks, private_files
from qorqut_system.errors import LayerError

from qorqut.agentic.copy_identity import RECEIPT, authorize_restored
from qorqut.agentic.provisioning import apply as provision
from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.composition.assembly import host_assembly
from qorqut.composition.extension_tables import recorded
from qorqut.extension_registry import app_version
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.migration.snapshots import _digest, set_folder_modes
from qorqut.service.changes import ChangeFeed
from qorqut.service.ownership import InstanceOwnership

from . import installation_parts, maintenance_gate, safe_start
from .plain_copy import PlainCopy
from .recovery import BackupStore, _identity
from .recovery_admin import RecoveryAdminConfig, configured_store, stored_generations
from .start_check import check_start

# Nothing opens while MARKER is there (``maintenance_gate.unfinished_restore``). A finished restore is only recorded without
# it, so it is PLACED for that moment. With either one the same command may begin again.
MARKER = maintenance_gate.INCOMPLETE + ".held-restore"
PLACED = "restore-placed.json"
ASIDE = "restore-replaced"
LOCK = "restore.lock"
OPTION = "--original-will-not-run-again"
# Of the lost installation: a start would go on with the first three, and the receipt names folders that are gone.
LEFT_BEHIND = ("config/extension-install.json", "config/extension-change.json", "config/.agentic-layer.pending",
               "config/" + RECEIPT)
BOTH = ("If the original Qorqbot also runs, messages and routines may be done twice, and the two records go apart. "
        "Qorqbot does not notice by itself that the original also runs. Do not start both.")
_PARTS = "installation-parts"  # in a rebuilt ``operations``: what belongs outside it
_HELD = [installation_parts.owner_name(part) for part in ("database", "context", "documents")]  # in backups of every format


def _same_release(release):
    here = app_version()
    if release != here:
        raise DomainError("restore_other_release", f"This was made by Qorqbot {release or 'without a version number'}. Here is "
                          f"{here or 'one without a version number'}. Put the same version in this folder, then restore.")


def _refuse_other(paths, saved, require_release):
    root = saved.get("source_root")
    if root != str(paths.operations):
        original = str(Path(str(root)).parent)
        raise DomainError("restore_other_root", f"This backup belongs to the folder {original}. It can only be restored there.",
                          details={"original": original})
    if saved.get("schema_version") != 3:
        absent = dict.fromkeys(part.owner for part in installation_parts.SAVED if part.owner not in _HELD)
        raise DomainError("restore_not_complete", "This backup was made by an older version of Qorqbot. It does not hold "
                          f"everything that a start needs, so it cannot bring this installation back. Not in it: {', '.join(absent)}.")
    require_release((saved.get("product") or {}).get("release"))


def _saved_selection(generation):
    try:
        with tarfile.open(generation / installation_parts.FOLDER / installation_parts._ARCHIVE, "r:") as archive:
            listed = archive.extractfile("config/extensions.json").read(65537)
    except (OSError, KeyError, AttributeError, tarfile.TarError):
        return NO_EXTENSIONS
    with private_files.temporary_folder(prefix="qorqut-restore-read-") as folder:
        private_files.write_private_file(Path(folder), "extensions.json", listed)
        return effective_selection(Path(folder) / "extensions.json")


def _store_database(paths, selection):
    """Not opened: its file is not there yet."""
    return Database(paths.database, assembly=host_assembly(ChangeFeed(), selection))


def _full_store(paths, config):
    return configured_store(_store_database(paths, NO_EXTENSIONS), RecoveryAdminConfig.load(config, paths=paths),
                            extensions=NO_EXTENSIONS)


# Both have what ``PlainCopy`` has: ``noun``, ``check``, then ``bytes``, and ``rebuild``.
class _Nightly:
    noun = "backup"

    def __init__(self, paths, folder, backup_id):
        self.paths, self.folder, self.id = paths, Path(os.path.realpath(folder)), _identity(backup_id)

    def check(self, require_release):
        generation = self.folder / self.id
        try:
            _refuse_other(self.paths, json.loads((generation / "generation.json").read_text(encoding="utf-8")), require_release)
        except (FileNotFoundError, NotADirectoryError):
            raise DomainError("not_found", f"There is no backup {self.id} in {self.folder}") from None
        except (ValueError, AttributeError) as error:
            raise DomainError("invalid_backup", f"The backup {self.id} cannot be read") from error
        selection = _saved_selection(generation)
        self.store = BackupStore(_store_database(self.paths, selection), self.paths, self.folder, extensions=selection)
        self.bytes = sum(os.lstat(os.path.join(parent, name)).st_size
                         for parent, _, names in os.walk(generation) for name in names)
        return self.store.verify(self.id)

    def rebuild(self, prepare):
        return self.store.restore_in_place(self.id, prepare)


class _Full:
    noun = "backup"
    bytes = 0  # restic does not tell the size; without enough space nothing is placed

    def __init__(self, paths, config, backup_id):
        self.paths, self.id = paths, _identity(backup_id)
        self.store = _full_store(paths, config)

    def check(self, require_release):
        _, saved = self.store._verified(self.id, self.store._snapshot(self.id))
        _refuse_other(self.paths, saved, require_release)
        return saved

    def rebuild(self, prepare):
        return self.store.restore_in_place(self.id, _saved_selection, prepare)


def _nightly_rows(folder):
    rows = []
    for path in sorted(Path(os.path.realpath(folder)).glob("*/generation.json")):
        if path.parent.name.startswith(maintenance_gate.UNFINISHED_COPY):
            continue
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            row = {"id": saved["generation_id"], "created_at": saved["created_at"], "complete": saved["schema_version"] == 3,
                   "release": (saved.get("product") or {}).get("release")}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            row = {"id": path.parent.name, "created_at": "", "complete": False, "release": None}
        rows.append(row)
    return sorted(rows, key=lambda row: (row["created_at"], row["id"]), reverse=True)


def _entries(folder):
    try:
        return sorted(os.listdir(folder))
    except FileNotFoundError:
        return []


def _real_folder(path):
    return path.is_dir() and not path.is_symlink()


def _cut_off(paths):
    """Whether ``operations`` was left by this command. Nobody has worked in such a folder."""
    try:
        return (any((paths.runtime / name).is_file() for name in (MARKER, PLACED))
                and maintenance_gate.known_reason(maintenance_gate._saved_row(paths.database)) == "restore")
    except DomainError:
        return False


def _refuse_place(paths):
    folder = str(paths.operations)
    if _entries(folder) and not _cut_off(paths):
        raise DomainError("restore_not_empty", f"The folder {folder} is not empty. Nothing was changed. Stop Qorqbot. If the "
                          "folder is damaged or old, move it away, then run the restore again:\n"
                          + shlex.join(["mv", folder, folder + ".damaged"]))


def _refuse_no_room(paths, needed):
    place = next(path for path in (paths.instance_root, *paths.instance_root.parents) if path.is_dir())
    if shutil.disk_usage(place).free < needed:
        raise DomainError("insufficient_storage", "There is not enough free space for the restore. It needs about "
                          f"{needed / 1e9:.1f} GB in {place}. Nothing was changed.")


def _remove(folder):
    for parent, folders, _ in os.walk(folder):
        for path in (Path(parent, name) for name in folders):
            if not path.is_symlink():
                private_files.reopen_folder(path)  # before ``os.walk`` goes into it
    installation_parts.empty_tree(folder)
    os.rmdir(folder)


@contextmanager
def _owned(paths):
    ownership = InstanceOwnership(paths).acquire()
    try:
        yield ownership
    finally:
        ownership.release()


@contextmanager
def _alone(paths):
    """Also clears what a cut-off restore left."""
    root = paths.instance_root
    private_files.make_private_folders(root / ASIDE)
    with closing(locks.open_lock(root / ASIDE, LOCK)) as lock:
        try:
            lock.acquire(exclusive=True, wait=False)
        except BlockingIOError:
            raise DomainError("recovery_in_progress", "Another restore of this installation is running.", retryable=True) from None
        _refuse_place(paths)
        if _entries(paths.operations):
            with _owned(paths):
                os.rename(paths.operations, root / f".restore-{secrets.token_hex(8)}")
        for name in _entries(root):
            if name.startswith((".restore-", ".full-recovery-")) and _real_folder(root / name):
                _remove(root / name)
        yield


def _same(first, second):
    """Below ``first``, a link to a folder only has to face something that is no real folder."""
    linked = first.is_symlink(), second.is_symlink()
    if any(linked):
        return all(linked) and private_files.read_link(first) == private_files.read_link(second)
    if not (first.is_dir() and second.is_dir()):
        return (first.is_file() and second.is_file() and first.stat().st_size == second.stat().st_size
                and _digest(first) == _digest(second))
    for parent, folders, names in os.walk(first):
        here = Path(parent)
        there = second / here.relative_to(first)
        if (_entries(here) != _entries(there) or not all(_same(here / name, there / name) for name in names)
                or any(_real_folder(here / name) != _real_folder(there / name) for name in folders)):
            return False
    return True


class _Placing:
    def __init__(self, paths, restore_id, whole_private):
        self.root, self.parts = paths.instance_root, paths.operations / _PARTS
        self.aside, self.whole_private, self.replaced = self.root / ASIDE / restore_id, whole_private, []

    def put_aside(self, relative, source=None):
        source, target, number = source or self.root / relative, self.aside / relative, 1
        while os.path.lexists(target):
            number += 1
            target = self.aside / f"{relative}-{number}"
        private_files.make_private_folders(target.parent)
        if _real_folder(source):
            private_files.reopen_folder(source)  # a folder without the right to write cannot be moved
        os.rename(source, target)
        return target

    def replace(self, relative):
        self.put_aside(relative)
        self.replaced.append(installation_parts.shown(relative))

    def place(self):
        """Returns ``(case for _privacy_text, where the backup's unused privacy file is)``."""
        for relative in LEFT_BEHIND:
            if os.path.lexists(self.root / relative):
                self.replace(relative)
        for name in _entries(self.parts):
            self._lay(name)
        return self._lay_privacy()

    def _by_entry(self, relative):
        """Other folders are placed whole, as one extension belongs together. A backup lacks the sign-ins in ``private``, so
        what is there must stay."""
        return _real_folder(self.parts / relative) and (
            "/" not in relative or relative in ("private/extensions", "private/extensions/whatsapp")
            or relative.startswith("private/") and not self.whole_private)

    def _lay(self, relative):
        source, target = self.parts / relative, self.root / relative
        if relative in (f"{ASIDE}/{LOCK}", installation_parts.PRIVACY):
            return
        if self._by_entry(relative):
            if os.path.lexists(target) and not _real_folder(target):
                self.replace(relative)
            private_files.make_private_folders(target)
            for name in _entries(source):
                self._lay(f"{relative}/{name}")
            return
        if os.path.lexists(target):
            if _same(source, target):
                return
            self.replace(relative)
        os.rename(source, target)

    def _lay_privacy(self):
        """Choices that are there always stay: a chat may have been hidden after the backup."""
        saved, target = (root / installation_parts.PRIVACY for root in (self.parts, self.root))
        held = os.path.lexists(saved)
        if not os.path.lexists(target):
            if not held:
                return None, None
            private_files.make_private_folders(target.parent)
            os.rename(saved, target)
        elif not (held and _same(saved, target)):
            if installation_parts._privacy(self.root)[2] is None:
                return "kept", None
            usable = held and installation_parts._privacy(self.parts)[2] is None
            return "damaged", self.put_aside(installation_parts.PRIVACY, saved) if usable else None
        return "from_backup", None


def _privacy_text(case, place, noun, date):
    if case == "kept":
        return "Your present WhatsApp chat privacy choices were kept."
    if case == "damaged":
        return ("Your WhatsApp chat privacy choices are damaged, so agents cannot read WhatsApp messages."
                + (f" The choices from the {noun} are in {place}." if place else ""))
    if case == "from_backup":
        return f"Your WhatsApp chat privacy choices are from the {noun} of {date}. Check them if you changed them later."


def restore(paths, source, saved):
    """``saved`` is what ``source.check`` returned."""
    restore_id = getattr(source, "id", None) or new_id()

    def prepare(folder):
        private_files.write_private_file(folder / ".runtime", MARKER,
                                         json.dumps({"schema_version": 1, "restore": restore_id}).encode())

    with _alone(paths):
        private_files.set_private(paths.instance_root, mode=0o700)
        _, modes = source.rebuild(prepare)
        with _owned(paths) as ownership:
            done = _finish(paths, source, saved, restore_id, modes)
            with maintenance_gate._with_recovery(paths, ownership) as held:
                os.rename(paths.runtime / MARKER, paths.runtime / PLACED)
                maintenance_gate.record_finished_restore(paths, backup_id=restore_id, original_root=paths.operations,
                                                         parts=done["back"], locks=held)
            private_files.remove_entry(paths.runtime, PLACED)
            private_files.sync_folder(paths.runtime)
    return {"state": "restored", **done}


@contextmanager
def _opening():
    try:
        yield
    except (DomainError, ValueError, OSError, sqlite3.Error, LayerError) as error:
        raise DomainError("restore_incomplete", f"The restored installation does not open: {getattr(error, 'message', error)} It "
                          "stays closed. Nothing that was there before was deleted. Try another backup or copy with the same "
                          "command.", details=getattr(error, "details", None)) from error


def _finish(paths, source, saved, restore_id, modes):
    date = datetime.fromisoformat(saved["created_at"]).date().isoformat()
    root, config, whole = paths.instance_root, paths.instance_root / "config", isinstance(source, PlainCopy)
    placing = _Placing(paths, restore_id, whole_private=whole)
    case, laid = placing.place()
    if os.path.lexists(placing.parts):
        _remove(placing.parts)
    kept_private = set_folder_modes(root, {
        path.removeprefix(_PARTS + "/") if path.startswith(_PARTS + "/") else "operations/" + path: mode
        for path, mode in modes.items() if path != _PARTS})
    if os.path.lexists(config / RECEIPT):  # one that a plain copy brought
        placing.replace("config/" + RECEIPT)
    with _opening():
        authorize_restored(paths)
        provision(paths)  # makes the folders of unfinished Overseer work, which no backup holds
    new_token = not os.path.lexists(config / "owner-token")
    if new_token:
        private_files.write_private_file(config, "owner-token", secrets.token_urlsafe(32).encode())
    with _opening():
        selection = effective_selection(config / "extensions.json")
        with closing(Database(paths.database, assembly=host_assembly(
                ChangeFeed(), selection, tables=recorded(paths.database)))) as database:
            check_start(paths, database, selection)
        facts = safe_start.settle(paths, date)
    if whole:
        back = ["Everything in the copy"]
    else:
        back = [*_HELD, *(part["name"] for part in saved["contents"].values() if part["state"] == "saved")]
        if isinstance(source, _Full):
            back.append(installation_parts.owner_name("project_code"))
    closed = case == "from_backup" and installation_parts.choices_lost(saved["not_saved"])
    return {"complete": saved["complete"], "date": date, "noun": source.noun, "back": list(dict.fromkeys(back)),
            "left_out": _missing(root, saved["left_out"]),
            **{key: saved[key] for key in ("not_recognised", "not_saved", "working")},
            "changed_documents": saved.get("changed_documents", []),
            "links_outside": (saved["contents"].get("expert_agents") or {}).get("links_outside", 0),
            "kept_private": kept_private, "replaced": placing.replaced, "replaced_folder": str(placing.aside),
            "new_owner_token": new_token, "privacy": None if closed else _privacy_text(case, laid, source.noun, date),
            "whatsapp_closed": installation_parts.closed_notice(root / installation_parts.PRIVACY) if closed else None, **facts}


def _missing(root, left_out):
    """The rows for the owner, without those of which something is still there."""
    def there(place):
        return any(not _real_folder(path) or any(Path(parent, name) != root / installation_parts.PRIVACY
                                                 for parent, _, names in os.walk(path) for name in names)
                   for path in root.glob(place))

    places = {part.name: [place for place in part.places if "{" not in place] for part in installation_parts.LEFT_OUT}
    return [row for row in installation_parts.for_the_owner(left_out) if not any(map(there, places.get(row["part"], ())))]


def _changed_text(titles):
    if not titles:
        return ""
    more = len(titles) - 1
    text = (f'The document "{titles[0]}" ' + (
        f"and {more} more in the copy differ from the versions that Qorqbot saved. They were changed outside Qorqbot, or they are "
        "damaged. Open each of them" if more else
        "in the copy differs from the version that Qorqbot saved. It was changed outside Qorqbot, or it is damaged. Open it")
        + " in Qorqbot and check it. If it is right, make a small change and save it. Until then no backup can be made.")
    return "\n- ".join([text + " All of them:", *titles]) if more else text


def _told(done, reopen):
    noun, date, kept, copy = done["noun"], done["date"], done["kept_private"], done["noun"] == "copy"
    stays = "" if not kept else (f" 1 folder stays private, without the rights it had: {kept[0]}." if len(kept) == 1 else
                                 f" {len(kept)} folders stay private, without the rights they had. The first is {kept[0]}.")
    lines = [
        f"The {noun} was restored.{stays}",
        f"It holds what Qorqbot had on {date}. Back: {', '.join(done['back'])}.",
        copy and "A copy has no checksums, so a damaged file in it cannot always be found.",
        copy and _changed_text(done["changed_documents"]),
        done["left_out"] and f"Not in the {noun}:", *(f"- {row['name']}. {row['what_to_do']}" for row in done["left_out"]),
        installation_parts.omissions_message(
            done["not_recognised"], [entry for entry in done["not_saved"] if entry["path"] != installation_parts.PRIVACY],
            "The list of the backup", done["working"]),
        done["links_outside"] and "Links in the work of expert sessions that point outside their folder: "
                                  f"{done['links_outside']}. They came back as they were.",
        done["replaced"] and f"These were there with other content and are now in {done['replaced_folder']}: "
                             f"{', '.join(done['replaced'])}.",
        done["new_owner_token"] and "A new owner token was written.",
        done["privacy"], done["whatsapp_closed"],
        "All agents are off. Write to an agent to turn it on again. The Watcher takes no message: press Turn on in its view.",
        done["agents_without_record"] and "These agents never had a session, so there was nothing to turn off: "
                                          f"{', '.join(done['agents_without_record'])}.",
        f"Approved actions that had not started and were stopped: {done['stopped_actions']}. Approvals that wait: "
        f"{done['waiting_approvals']}. You find both in Signoffs. Each may already be done."
        if done["stopped_actions"] or done["waiting_approvals"] else "No approved action was stopped, and no approval waits.",
        (done["active_schedules"] or done["due_reminders"])
        and f"Active routines and workflow schedules: {done['active_schedules']}. Due reminders: {done['due_reminders']}. "
            "Each one that was due runs once, soon after the start.",
        "Qorqbot stays closed until you open it. Do this in this order:", "1. Open it:", reopen, "2. Start Qorqbot.",
        f"3. Look through the waiting approvals and the stopped actions. They may be done since {date}.",
        "4. Pause the routines and schedules that should not run.", "5. Connect again what is not connected.",
        "6. Write to each agent that should work again, and press Turn on in the Watcher's view."]
    return "\n".join(line for line in lines if line)


def _listed_text(rows):
    return "\n".join(f"{row['id']}  {row['created_at']}" + (
        "" if row.get("complete", True) else "  (not complete, cannot bring an installation back)")
        for row in rows) or "There is no backup here."


def _same_command(options):
    """This call with OPTION, for the owner to copy."""
    origins = ("--from", options.backups), ("--full", options.full), ("--copy", options.copy)
    flag, place = next(origin for origin in origins if origin[1])
    chosen = [flag, str(place), *(["--backup", options.backup] if options.backup else []), OPTION]
    if launcher := os.environ.get(maintenance_gate.LAUNCHER):
        return f"{launcher} restore {shlex.join(chosen)}"
    own = ["--instance-root", str(options.instance_root)]
    if options.prepared_root:
        own += ["--prepared-root", str(options.prepared_root)]
    for pair in options.component:
        own += ["--component", pair]
    return shlex.join([sys.executable, "-B", "-m", "qorqut.storage.restore", *own, *chosen])


def add_place_arguments(parser):
    from qorqut.service.instance_arguments import add_instance_arguments
    add_instance_arguments(parser)
    parser.add_argument("--prepared-root", type=Path, help="the prepared package, in place of --component")


def paths_of(options, required=("app",)):
    if options.prepared_root is None:
        from qorqut.service.instance_arguments import instance_paths_from_arguments
        return instance_paths_from_arguments(options, required=required)
    from qorqut.bootstrap.initialize import load_prepared
    return InstancePaths(options.instance_root, load_prepared(options.prepared_root.resolve())[2])


def _run(options):
    paths = paths_of(options, () if options.list else ("app",))
    if options.list:
        rows = _nightly_rows(options.backups) if options.backups else [
            {"id": row["generation_id"], "created_at": row["created_at"]}
            for row in stored_generations(_full_store(paths, options.full))]
        return {"state": "listed", "backups": rows, "text": _listed_text(rows)}
    if options.copy:
        source = PlainCopy(paths, options.copy)
    else:
        source = (_Nightly if options.backups else _Full)(paths, options.backups or options.full, options.backup)
    if not options.check_only:
        _refuse_place(paths)
    saved = source.check(_same_release)
    changed = _changed_text(saved.get("changed_documents"))
    good = f"The {source.noun} {'can be restored' if changed else 'is good'}. Nothing was changed."
    if changed:
        good += "\n" + changed
    if options.check_only:
        return {"state": "checked", "complete": saved["complete"], "text": good}
    _refuse_no_room(paths, source.bytes)
    if not options.alone:
        return {"state": "not_restored",
                "text": f"{good}\n{BOTH}\nIf the original will not run again, run:\n{_same_command(options)}"}
    done = restore(paths, source, saved)
    return {**done, "text": _told(done, maintenance_gate.open_command(paths))}


def answer(noun, work, refused=DomainError.to_dict):
    """Prints ``work()`` or its failure as the command's line of JSON and returns the exit status."""
    try:
        with private_files.private_umask():
            said = {"ok": True, "result": work()}
    except DomainError as error:
        said = {"ok": False, "error": refused(error)}
    except (OSError, ValueError, LayerError, sqlite3.Error) as error:
        said = {"ok": False, "error": {"code": noun + "_failed", "message": f"The {noun} did not finish: {error}"}}
    print(json.dumps(said))
    return 0 if said["ok"] else 1


def _absolute(value):
    return Path(os.path.abspath(value))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="restore", allow_abbrev=False,
                                     description="Bring a lost Qorqbot installation back at its own path.")
    add_place_arguments(parser)
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument("--from", dest="backups", type=_absolute, metavar="BACKUPS", help="the folder that holds the backups")
    origin.add_argument("--full", type=_absolute, metavar="CONFIG", help="the configuration of the full backup")
    origin.add_argument("--copy", type=_absolute, metavar="FOLDER", help="a copy of the whole stopped Qorqbot folder")
    parser.add_argument("--list", action="store_true", help="show the backups")
    parser.add_argument("--backup", metavar="ID", help="the backup to restore")
    parser.add_argument("--check-only", action="store_true", help="check it and change nothing")
    parser.add_argument(OPTION, dest="alone", action="store_true", help="you say that the original Qorqbot will not run again")
    options = parser.parse_args(argv)
    if options.instance_root is None:
        parser.error("--instance-root is needed")
    if options.copy and (options.list or options.backup):
        parser.error("--copy needs no --list and no --backup")
    if not options.copy and options.list == bool(options.backup):
        parser.error("Use --list to see the backups, then --backup ID")
    return answer("restore", lambda: _run(options))


if __name__ == "__main__":
    raise SystemExit(main())
