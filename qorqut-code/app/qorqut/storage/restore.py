"""Bring a lost installation back at its own path, from a nightly backup, a full backup or a plain copy of the stopped folder.

    python -m qorqut.storage.restore --instance-root ROOT --prepared-root RUNTIME --from BACKUPS --list
    python -m qorqut.storage.restore ... --from BACKUPS --backup ID [--check-only | --original-will-not-run-again]
    python -m qorqut.storage.restore ... --full CONFIG --backup ID ...
    python -m qorqut.storage.restore ... --copy FOLDER ...

Everything is checked before anything is placed. The new ``operations`` folder is built beside its place, with writes closed
and with ``MARKER`` in it, and gets its name in one rename. Then the parts outside it are placed, the folder identity is
written, the installation is opened as a start opens it, and what could act by itself is ended (``safe_start``). Only then is
the restore recorded as finished (``maintenance_gate.record_finished_restore``). It opens nothing: the owner does that with a
second command. After a stop at any point the marker is still there, and the same command begins again. No file that was
there is deleted: it moves to ``restore-replaced``.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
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

# ``maintenance_gate.unfinished_restore`` counts this name as a restore that did not reach its end, so nothing opens while it is
# there. It becomes ``PLACED`` just before the restore is recorded as finished, and goes after that.
MARKER = maintenance_gate.INCOMPLETE + ".held-restore"
PLACED = "restore-placed.json"
ASIDE = "restore-replaced"
LOCK = "restore.lock"
OPTION = "--original-will-not-run-again"
# Left in ``config`` by the installation that was lost. A start would go on with the first three, and the receipt names
# folders that are gone.
LEFT_BEHIND = ("config/extension-install.json", "config/extension-change.json", "config/.agentic-layer.pending",
               "config/" + RECEIPT)
WHATSAPP = "private/extensions/whatsapp"
BOTH = ("If the original Qorqbot also runs, messages and routines may be done twice, and the two records go apart. "
        "Qorqbot does not notice by itself that the original also runs. Do not start both.")


# -- what can be restored ------------------------------------------------------------------------------------------------------

def _same_release(release):
    if release != app_version():
        raise DomainError("restore_other_release", f"This was made by Qorqbot {release or 'without a version number'}. Here is "
                          f"{app_version() or 'one without a version number'}. Put the same version in this folder, then restore.")


def _refuse_other(paths, saved):
    if saved.get("source_root") != str(paths.operations):
        original = Path(str(saved.get("source_root"))).parent
        raise DomainError("restore_other_root", f"This backup belongs to the folder {original}. It can only be restored there.",
                          details={"original": str(original)})
    if saved.get("schema_version") != 3:
        held = installation_parts.OUTSIDE.values()
        absent = ", ".join(dict.fromkeys(part.owner for part in installation_parts.SAVED if part.owner not in held))
        raise DomainError("restore_not_complete", "This backup was made by an older version of Qorqbot. It does not hold "
                          f"everything that a start needs, so it cannot bring this installation back. Not in it: {absent}.")
    _same_release((saved.get("product") or {}).get("release"))


def _saved_selection(generation):
    """The extension selection that a backup holds, or none. ``verify`` proves the bytes it is read from."""
    try:
        with tarfile.open(generation / installation_parts.FOLDER / installation_parts._ARCHIVE, "r:") as archive:
            held = archive.extractfile("config/extensions.json").read(65537)
    except (OSError, KeyError, AttributeError, tarfile.TarError):
        return NO_EXTENSIONS
    with private_files.temporary_folder(prefix="qorqut-restore-read-") as folder:
        private_files.write_private_file(Path(folder), "extensions.json", held)
        return effective_selection(Path(folder) / "extensions.json")


def _store_database(paths, selection):
    """The lost database's description. It is only opened once the restored file is there."""
    return Database(paths.database, assembly=host_assembly(ChangeFeed(), selection))


def _size(folder):
    return sum(os.lstat(os.path.join(parent, name)).st_size for parent, _, names in os.walk(folder) for name in names)


class Nightly:
    """One backup in the folder that ``./qorqbot backup`` and the nightly backup write to."""

    noun = "backup"

    def __init__(self, paths, folder, backup_id):
        self.paths, self.folder, self.id = paths, Path(os.path.realpath(folder)), _identity(backup_id)

    @staticmethod
    def listed(folder):
        rows = []
        for path in sorted(Path(os.path.realpath(folder)).glob("*/generation.json")):
            if path.parent.name.startswith(maintenance_gate.UNFINISHED_COPY):
                continue
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                rows.append({"id": saved["generation_id"], "created_at": saved["created_at"],
                             "complete": saved["schema_version"] == 3, "release": (saved.get("product") or {}).get("release")})
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                rows.append({"id": path.parent.name, "created_at": "", "complete": False, "release": None})
        return sorted(rows, key=lambda row: (row["created_at"], row["id"]), reverse=True)

    def check(self):
        generation = self.folder / self.id
        try:
            saved = json.loads((generation / "generation.json").read_text(encoding="utf-8"))
            _refuse_other(self.paths, saved)
        except (FileNotFoundError, NotADirectoryError):
            raise DomainError("not_found", f"There is no backup {self.id} in {self.folder}") from None
        except (ValueError, AttributeError) as error:
            raise DomainError("invalid_backup", f"The backup {self.id} cannot be read") from error
        self.selection = _saved_selection(generation)
        self.store = BackupStore(_store_database(self.paths, self.selection), self.paths, self.folder, extensions=self.selection)
        self.bytes = _size(generation)
        return self.store.verify(self.id)

    def rebuild(self, prepare):
        return self.store.restore_in_place(self.id, prepare)


class Full:
    """One full backup in the encrypted store that the recovery configuration names."""

    noun = "backup"
    bytes = 0       # restic does not say how much a snapshot needs; a restore that finds no space places nothing

    def __init__(self, paths, config, backup_id):
        self.paths, self.id = paths, _identity(backup_id)
        self.store = self._opened(paths, config)

    @staticmethod
    def _opened(paths, config):
        return configured_store(_store_database(paths, NO_EXTENSIONS), RecoveryAdminConfig.load(config, paths=paths),
                                extensions=NO_EXTENSIONS)

    @classmethod
    def listed(cls, paths, config):
        return [{"id": row["generation_id"], "created_at": row["created_at"]}
                for row in stored_generations(cls._opened(paths, config))]

    def check(self):
        _, saved = self.store._verified(self.id, self.store._snapshot(self.id))
        _refuse_other(self.paths, saved)
        return saved

    def rebuild(self, prepare):
        return self.store.restore_in_place(self.id, _saved_selection, prepare)


# -- the place -----------------------------------------------------------------------------------------------------------------

def _entries(folder):
    try:
        return sorted(os.listdir(folder))
    except FileNotFoundError:
        return []


def _real_folder(path):
    return path.is_dir() and not path.is_symlink()


def _unfinished_own(paths):
    """Whether ``operations`` is what an earlier call of this command left: its marker, and writes that only a restore closed.
    Nobody has worked in such a folder."""
    if not any((paths.runtime / name).is_file() for name in (MARKER, PLACED)):
        return False
    try:
        return maintenance_gate.known_reason(maintenance_gate._saved_row(paths.database)) == "restore"
    except DomainError:
        return False


def _refuse_place(paths):
    if _entries(paths.operations) and not _unfinished_own(paths):
        there = shlex.quote(str(paths.operations))
        raise DomainError("restore_not_empty", f"The folder {paths.operations} is not empty. Nothing was changed. Stop Qorqbot. If "
                          f"the folder is damaged or old, move it away, then run the restore again:\n"
                          f"mv {there} {shlex.quote(str(paths.operations) + '.damaged')}")


def _refuse_no_room(paths, needed):
    place = next(path for path in (paths.instance_root, *paths.instance_root.parents) if path.is_dir())
    if shutil.disk_usage(place).free < needed:
        raise DomainError("insufficient_storage", f"There is not enough free space for the restore. It needs about "
                          f"{needed / 1e9:.1f} GB in {place}. Nothing was changed.")


def _remove(folder):
    """Remove a folder of this command's own, also one with closed folders in it."""
    for parent, folders, _ in os.walk(folder):
        for name in folders:
            path = os.path.join(parent, name)
            if not os.path.islink(path):
                private_files.reopen_folder(path)
    installation_parts.empty_tree(folder)
    os.rmdir(folder)


@contextmanager
def _alone(paths):
    """One restore of this installation at a time. Clears what a stopped one left."""
    private_files.make_private_folders(paths.instance_root / ASIDE)
    lock = locks.open_lock(paths.instance_root / ASIDE, LOCK)
    try:
        try:
            lock.acquire(exclusive=True, wait=False)
        except BlockingIOError:
            raise DomainError("recovery_in_progress", "Another restore of this installation is running.", retryable=True) from None
        _refuse_place(paths)
        if _entries(paths.operations):
            ownership = InstanceOwnership(paths).acquire()
            try:
                os.rename(paths.operations, paths.instance_root / f".restore-{secrets.token_hex(8)}")
            finally:
                ownership.release()
        for name in _entries(paths.instance_root):
            path = paths.instance_root / name
            if name.startswith((".restore-", ".full-recovery-")) and _real_folder(path):
                _remove(path)
        yield
    finally:
        lock.close()


# -- the parts outside operations ----------------------------------------------------------------------------------------------

def _same(first, second):
    if first.is_symlink() or second.is_symlink():
        return first.is_symlink() and second.is_symlink() and (
            private_files.read_link(first) == private_files.read_link(second))
    if first.is_dir() and second.is_dir():
        return all(_entries(Path(parent)) == _entries(second / Path(parent).relative_to(first))
                   and all(_same(Path(parent) / name, second / Path(parent).relative_to(first) / name) for name in names)
                   and all(_real_folder(Path(parent) / name) == _real_folder(second / Path(parent).relative_to(first) / name)
                           for name in folders)
                   for parent, folders, names in os.walk(first))
    return (first.is_file() and second.is_file() and first.stat().st_size == second.stat().st_size
            and _digest(first) == _digest(second))


class _Placing:
    """Moves the restored parts from ``parts`` to their places below the installation folder."""

    def __init__(self, paths, restore_id, whole_private):
        self.root, self.parts = paths.instance_root, paths.operations / "installation-parts"
        self.aside, self.whole_private, self.replaced = self.root / ASIDE / restore_id, whole_private, []

    def put_aside(self, relative, source=None):
        source = source or self.root / relative
        target, number = self.aside / relative, 1
        while os.path.lexists(target):
            number += 1
            target = self.aside / f"{relative}-{number}"
        private_files.make_private_folders(target.parent)
        if _real_folder(source):
            private_files.reopen_folder(source)     # a folder that its owner may not write in cannot be moved
        os.rename(source, target)
        return target

    def replace(self, relative):
        self.put_aside(relative)
        self.replaced.append(installation_parts.shown(relative))

    def _opens(self, relative):
        """Whether the entries of this folder are placed one by one. What is below one of them belongs together: one
        extension, one history of updates. The sign-ins in ``private`` that a backup does not hold must stay."""
        if not _real_folder(self.parts / relative):
            return False
        return ("/" not in relative or relative in ("private/extensions", WHATSAPP)
                or relative.startswith("private/") and not self.whole_private)

    def place(self):
        for relative in LEFT_BEHIND:
            if os.path.lexists(self.root / relative):
                self.replace(relative)
        waiting = _entries(self.parts)
        while waiting:
            relative = waiting.pop(0)
            source, target = self.parts / relative, self.root / relative
            if relative in (f"{ASIDE}/{LOCK}", installation_parts.PRIVACY):
                continue
            if self._opens(relative):
                if os.path.lexists(target) and not _real_folder(target):
                    self.replace(relative)
                private_files.make_private_folders(target)
                waiting[:0] = [f"{relative}/{name}" for name in _entries(source)]
                continue
            if os.path.lexists(target):
                if _same(source, target):
                    continue
                self.replace(relative)
            os.rename(source, target)
        return self._privacy()

    def _privacy(self):
        """``(case, where the backup's file is)``. An exception to the rule above: choices of WhatsApp chats that are there
        always stay, because the owner may have hidden a chat after the backup, and the sign-in of WhatsApp may be there too."""
        saved, target = self.parts / installation_parts.PRIVACY, self.root / installation_parts.PRIVACY
        if not os.path.lexists(target):
            if not os.path.lexists(saved):
                return None, None
            private_files.make_private_folders(target.parent)
            os.rename(saved, target)
            return "from_backup", None
        if os.path.lexists(saved) and _same(saved, target):
            return "from_backup", None
        if installation_parts._privacy(self.root)[2] is None:
            return "kept", None
        usable = os.path.lexists(saved) and installation_parts._privacy(self.parts)[2] is None
        return "damaged", self.put_aside(installation_parts.PRIVACY, saved) if usable else None


def _privacy_text(case, place, noun, date):
    return {
        "kept": "Your present WhatsApp chat privacy choices were kept.",
        "damaged": "Your WhatsApp chat privacy choices are damaged, so agents cannot read WhatsApp messages."
                   + (f" The choices from the {noun} are in {place}." if place else ""),
        "from_backup": f"Your WhatsApp chat privacy choices are from the {noun} of {date}. Check them if you changed them later.",
    }.get(case)


# -- the restore ---------------------------------------------------------------------------------------------------------------

def restore(paths, source, saved):
    """Place the checked ``source``, finish and record it. Returns what the owner reads (``_told``)."""
    restore_id = getattr(source, "id", None) or new_id()
    with _alone(paths):
        def prepare(folder):
            private_files.write_private_file(folder / ".runtime", MARKER, json.dumps({"schema_version": 1, "restore": restore_id}).encode())

        private_files.set_private(paths.instance_root, mode=0o700)
        _, modes = source.rebuild(prepare)
        ownership = InstanceOwnership(paths).acquire()
        try:
            done = _finish(paths, source, saved, restore_id, modes)
            with maintenance_gate._with_recovery(paths, ownership) as held:
                os.rename(paths.runtime / MARKER, paths.runtime / PLACED)
                maintenance_gate.record_finished_restore(paths, backup_id=restore_id, original_root=paths.operations,
                                                         parts=done["back"], locks=held)
            private_files.remove_entry(paths.runtime, PLACED)
            private_files.sync_folder(paths.runtime)
        finally:
            ownership.release()
    return {"state": "restored", **done}


def _finish(paths, source, saved, restore_id, modes):
    date = source.date if isinstance(source, PlainCopy) else datetime.fromisoformat(saved["created_at"]).date().isoformat()
    placing = _Placing(paths, restore_id, whole_private=isinstance(source, PlainCopy))
    case, laid = placing.place()
    if os.path.lexists(placing.parts):
        _remove(placing.parts)
    kept_private = set_folder_modes(paths.instance_root, {
        path.removeprefix("installation-parts/") if path.startswith("installation-parts/") else f"operations/{path}": mode
        for path, mode in modes.items() if path != "installation-parts"})
    if os.path.lexists(paths.instance_root / "config" / RECEIPT):       # one that a plain copy brought
        placing.replace("config/" + RECEIPT)
    with _opening():
        authorize_restored(paths)
        provision(paths)        # the folders of unfinished Overseer work are left out, and only a set-up makes them
    new_token = not os.path.lexists(paths.instance_root / "config/owner-token")
    if new_token:
        private_files.write_private_file(paths.instance_root / "config", "owner-token", secrets.token_urlsafe(32).encode())
    with _opening():
        selection = effective_selection(paths.instance_root / "config/extensions.json")
        database = Database(paths.database, assembly=host_assembly(ChangeFeed(), selection, tables=recorded(paths.database)))
        try:
            check_start(paths, database, selection)
        finally:
            database.close()
        facts = safe_start.settle(paths, date)
    closed = case == "from_backup" and installation_parts.choices_lost(saved["not_saved"])
    return {"complete": saved["complete"], "date": date, "noun": source.noun, "back": _back(source, saved),
            "left_out": _missing(paths, saved),
            "not_recognised": saved["not_recognised"], "not_saved": saved["not_saved"], "working": saved["working"],
            "changed_documents": saved.get("changed_documents", []),
            "links_outside": (saved["contents"].get("expert_agents") or {}).get("links_outside", 0),
            "kept_private": kept_private, "replaced": placing.replaced, "replaced_folder": str(placing.aside),
            "new_owner_token": new_token, "privacy": None if closed else _privacy_text(case, laid, source.noun, date),
            "whatsapp_closed": (installation_parts.closed_notice(paths.instance_root / installation_parts.PRIVACY)
                                if closed else None), **facts}


@contextmanager
def _opening():
    """A part that does not open keeps the installation closed and says which one."""
    try:
        yield
    except (DomainError, ValueError, OSError, sqlite3.Error, LayerError) as error:
        raise DomainError("restore_incomplete", f"The restored installation does not open: {getattr(error, 'message', error)} It stays closed. Nothing that was "
                          "there before was deleted. Try another backup or copy with the same command.",
                          details=getattr(error, "details", None)) from error


def _back(source, saved):
    if isinstance(source, PlainCopy):
        return ["Everything in the copy"]
    names = [*installation_parts.OUTSIDE.values()][:3]
    names += [part["name"] for part in saved["contents"].values() if part["state"] == "saved"]
    return list(dict.fromkeys(names + (["Project code"] if isinstance(source, Full) else [])))


def _missing(paths, saved):
    """What was left out on purpose and needs the owner, without what is still there."""
    def there(pattern):
        for path in paths.instance_root.glob(pattern):
            if not _real_folder(path) or any(Path(parent, name) != paths.instance_root / installation_parts.PRIVACY
                                             for parent, _, names in os.walk(path) for name in names):
                return True
        return False

    still = {part.name for part in installation_parts.LEFT_OUT if any("{" not in place and there(place) for place in part.places)}
    return [row for row in installation_parts.for_the_owner(saved["left_out"]) if row["part"] not in still]


def _changed_text(titles):
    """What the owner does about documents in a copy that are not as Qorqbot saved them, or nothing."""
    if not titles:
        return ""
    if len(titles) == 1:
        return (f'The document "{titles[0]}" in the copy differs from the version that Qorqbot saved. It was changed outside Qorqbot, '
                "or it is damaged. Open it in Qorqbot and check it. If it is right, make a small change and save it. Until then no "
                "backup can be made.")
    return "\n".join((f'The document "{titles[0]}" and {len(titles) - 1} more in the copy differ from the versions that Qorqbot saved. '
                      "They were changed outside Qorqbot, or they are damaged. Open each of them in Qorqbot and check it. If it is "
                      "right, make a small change and save it. Until then no backup can be made. All of them:",
                      *(f"- {title}" for title in titles)))


def _told(done, reopen):
    """The answer for the owner, in the order in which it matters."""
    noun, date, lines = done["noun"], done["date"], []
    kept = done["kept_private"]
    lines.append(f"The {noun} was restored." + (
        "" if not kept else f" 1 folder stays private, without the rights it had: {kept[0]}." if len(kept) == 1 else
        f" {len(kept)} folders stay private, without the rights they had. The first is {kept[0]}."))
    lines.append(f"It holds what Qorqbot had on {date}. Back: {', '.join(done['back'])}.")
    if noun == "copy":
        lines.append("A copy has no checksums, so a damaged file in it cannot always be found.")
        lines.append(_changed_text(done["changed_documents"]))
    if done["left_out"]:
        lines += [f"Not in the {noun}:", *(f"- {row['name']}. {row['what_to_do']}" for row in done["left_out"])]
    others = [entry for entry in done["not_saved"] if entry["path"] != installation_parts.PRIVACY]
    lines.append(installation_parts.omissions_message(done["not_recognised"], others, "The list of the backup", done["working"]))
    if done["links_outside"]:
        lines.append(f"Links in the work of expert sessions that point outside their folder: {done['links_outside']}. They came "
                     "back as they were.")
    if done["replaced"]:
        lines.append(f"These were there with other content and are now in {done['replaced_folder']}: {', '.join(done['replaced'])}.")
    if done["new_owner_token"]:
        lines.append("A new owner token was written.")
    lines += [done["privacy"], done["whatsapp_closed"], "All agents are off. Write to an agent to turn it on again."]
    if done["agents_without_record"]:
        lines.append("These agents never had a session, so there was nothing to turn off: "
                     + ", ".join(done["agents_without_record"]) + ".")
    if done["stopped_actions"] or done["waiting_approvals"]:
        lines.append(f"Approved actions that had not started and were stopped: {done['stopped_actions']}. Approvals that wait: "
                     f"{done['waiting_approvals']}. You find both in Signoffs. Each may already be done.")
    else:
        lines.append("No approved action was stopped, and no approval waits.")
    if done["active_schedules"] or done["due_reminders"]:
        lines.append(f"Active routines and workflow schedules: {done['active_schedules']}. Due reminders: {done['due_reminders']}. "
                     "Each one that was due runs once, soon after the start.")
    lines += ["Qorqbot stays closed until you open it. Do this in this order:", "1. Open it:", reopen, "2. Start Qorqbot.",
              f"3. Look through the waiting approvals and the stopped actions. They may be done since {date}.",
              "4. Pause the routines and schedules that should not run.", "5. Connect again what is not connected.",
              "6. Write to each agent that should work again."]
    return "\n".join(line for line in lines if line)


# -- the command ---------------------------------------------------------------------------------------------------------------

def _command(paths, arguments):
    """This call with the owner's statement, for the owner to copy."""
    if launcher := os.environ.get(maintenance_gate.LAUNCHER):
        return f"{launcher} restore {shlex.join([*arguments, OPTION])}"
    return shlex.join([sys.executable, "-B", "-m", "qorqut.storage.restore", *paths, *arguments, OPTION])


def _listed_text(rows):
    if not rows:
        return "There is no backup here."
    return "\n".join(f"{row['id']}  {row['created_at']}" + ("" if row.get("complete", True) else "  (not complete, cannot bring an "
                     "installation back)") for row in rows)


def add_place_arguments(parser):
    from qorqut.service.instance_arguments import add_instance_arguments
    add_instance_arguments(parser)
    parser.add_argument("--prepared-root", type=Path, help="the prepared package, in place of --component")


def paths_of(options, required=("app",)):
    from qorqut.service.instance_arguments import instance_paths_from_arguments
    if options.prepared_root is None:
        return instance_paths_from_arguments(options, required=required)
    from qorqut.bootstrap.initialize import load_prepared
    return InstancePaths(options.instance_root, load_prepared(options.prepared_root.resolve())[2])


def run(options, argv):
    paths = paths_of(options, () if options.list else ("app",))
    if options.list:
        rows = Nightly.listed(options.backups) if options.backups else Full.listed(paths, options.full)
        return {"state": "listed", "backups": rows, "text": _listed_text(rows)}
    source = (PlainCopy(paths, options.copy) if options.copy else Nightly(paths, options.backups, options.backup) if options.backups
              else Full(paths, options.full, options.backup))
    if not options.check_only:
        _refuse_place(paths)
    saved = source.check(_same_release) if options.copy else source.check()
    changed = _changed_text(saved.get("changed_documents"))
    good = (f"The {source.noun} can be restored. Nothing was changed.\n{changed}" if changed else
            f"The {source.noun} is good. Nothing was changed.")
    if options.check_only:
        return {"state": "checked", "complete": saved["complete"], "text": good}
    _refuse_no_room(paths, source.bytes)
    if not options.alone:
        own = ["--instance-root", str(options.instance_root), *(["--prepared-root", str(options.prepared_root)]
               if options.prepared_root else []), *(item for pair in options.component for item in ("--component", pair))]
        chosen = (["--copy", str(options.copy)] if options.copy else
                  [*(["--from", str(options.backups)] if options.backups else ["--full", str(options.full)]), "--backup", options.backup])
        return {"state": "not_restored", "text": f"{good}\n{BOTH}\nIf the original will not "
                f"run again, run:\n{_command(own, chosen)}"}
    done = restore(paths, source, saved)
    return {**done, "text": _told(done, maintenance_gate.open_command(paths))}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="restore", allow_abbrev=False,
                                     description="Bring a lost Qorqbot installation back at its own path.")
    add_place_arguments(parser)
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument("--from", dest="backups", type=Path, metavar="BACKUPS", help="the folder that holds the backups")
    origin.add_argument("--full", type=Path, metavar="CONFIG", help="the configuration of the full backup")
    origin.add_argument("--copy", type=Path, metavar="FOLDER", help="a copy of the whole stopped Qorqbot folder")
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
    for name in ("backups", "full", "copy"):
        if getattr(options, name):
            setattr(options, name, Path(os.path.abspath(getattr(options, name))))
    try:
        with private_files.private_umask():
            answer, status = {"ok": True, "result": run(options, argv)}, 0
    except DomainError as error:
        answer, status = {"ok": False, "error": error.to_dict()}, 1
    except (OSError, ValueError, LayerError, sqlite3.Error) as error:
        answer, status = {"ok": False, "error": {"code": "restore_failed", "message": f"The restore did not finish: {error}"}}, 1
    json.dump(answer, sys.stdout)
    sys.stdout.write("\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
