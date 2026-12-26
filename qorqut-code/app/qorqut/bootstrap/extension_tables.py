"""Make the tables extensions declare, at start, before the store is opened: one transaction per extension.

A staged folder's code is loaded in a process of its own, so nothing of it is imported into the service.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

LOGGER = logging.getLogger(__name__)
BACKUPS = "extension-backups"
AT_START = "tables"
ADOPT = ("Its tables are kept as the frozen storage of an older selection and are not in the store's record yet; stop "
         "Qorqbot and run {command} inspect, then {command} apply.")
ADOPT_WITHOUT_COMMAND = ("Its tables are kept as the frozen storage of an older selection and are not in the store's "
                         "record yet; its offline adoption command must put them there first.")
KEPT = "The tables it has in the database stay."
# Fault kinds the child answers besides those of ``extension_registry.LOAD_FAULTS``.
TABLES_FAULT, TABLES_FORM, MANIFEST = "tables_fault", "tables_form", "manifest"
NO_ANSWER = "the process that loads it ended without an answer"
NO_INTERPRETER = "Qorqbot knows no Python to load it with"
_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
# argv: this process's sys.path, staged folder, other extensions' path entries, answer file.
_CHILD = ("import json,sys; sys.path[:0]=json.loads(sys.argv[1]); "
          "from qorqut.bootstrap.extension_tables import _declare; _declare(sys.argv[2], sys.argv[3], sys.argv[4])")


def due(loaded) -> dict:
    """``{id: row}`` of the loaded extensions whose declaration adds to the store's record."""
    return {ext_id: item.tables for ext_id, item in sorted(loaded.items()) if item.tables is not None}


def copy_for(paths, attempt):
    """A callable giving the path for the attempt's one store copy, then None. Every copy stays."""
    made = []

    def wanted():
        if made and made[-1].exists():
            return None
        folder = paths.instance_root / BACKUPS / attempt
        for part in (folder.parent, folder):
            private_files.make_folder_path(part, mode=0o700)
        made.append(folder / f"{uuid.uuid4().hex}.sqlite3")
        return made[-1]
    return wanted


def _not_made(ext_id, exc) -> str:
    from qorqut.extension_registry import tables_refused
    return tables_refused(ext_id, exc, logger=LOGGER, event="extension_tables_not_made")


def make_one(paths, selection, ext_id, row, *, attempt=AT_START, copy=None, ownership=None):
    """Make one row's tables; ``DomainError`` or ``OSError`` leaves the store as it was."""
    from qorqut.bootstrap import agentic_migration as storage
    from qorqut.composition.extension_tables import recorded
    transition, inside, readback = storage.tables_transition(selection, recorded(paths.database), (row,))
    phases = {}
    report = storage.apply_tables(paths, transition, inside=inside, readback=readback,
                                  backup=copy or copy_for(paths, attempt), ownership=ownership, phases=phases)
    LOGGER.warning("extension_tables_made extension=%s version=%s applied=%s %s", ext_id, row["version"],
                   "yes" if report["applied"] else "no",
                   " ".join(f"{name}_seconds={seconds}" for name, seconds in phases.items()))
    return report


def _adoption(ext_id) -> str:
    """These tables were made under an older selection and must be adopted by the extension's offline command."""
    from qorqut.composition import retired_storage
    LOGGER.warning("extension_tables_not_adopted extension=%s", ext_id)
    command = retired_storage.adoption(ext_id)
    return ADOPT.format(command=command) if command else ADOPT_WITHOUT_COMMAND


def make(paths, selection, loaded) -> dict:
    """``{id: note}`` of the extensions whose tables could not be made; nothing due touches nothing."""
    wanted = due(loaded)
    refused, copy = {}, copy_for(paths, AT_START)
    unadopted = set()
    if wanted:
        from qorqut.composition.extension_tables import unadopted as frozen_ids
        unadopted = set(frozen_ids(paths.database))
    for ext_id, row in wanted.items():
        if ext_id in unadopted:
            refused[ext_id] = _adoption(ext_id)
            continue
        try:
            make_one(paths, selection, ext_id, row, copy=copy)
        except (DomainError, OSError) as exc:
            refused[ext_id] = _not_made(ext_id, exc)
    return refused


def _declare(folder, others, answer_path) -> None:
    """In the child: write ``{"row": ...}`` or ``{"fault": kind, "detail": ...}`` (data only, never exception text) to
    ``answer_path``, then end at once so that nothing of the loaded code keeps running."""
    me = os.getpid()
    answer = {"fault": "fault", "detail": None}
    try:
        from qorqut import extension_contract as contract
        from qorqut.bootstrap.extension_deps import is_site
        from qorqut.extension_registry import CODE_FOLDER

        def of_an_extension(entry):
            entry = Path(entry)
            return (entry.name == CODE_FOLDER and (entry.parent / contract.MANIFEST).is_file()
                    or is_site(entry) and (entry.parent.parent / contract.MANIFEST).is_file())
        sys.path[:] = [entry for entry in sys.path if not of_an_extension(entry)]
        sys.path.extend(json.loads(others))
        answer = _answer(Path(folder).resolve())
    except BaseException as exc:  # noqa: BLE001
        answer = {"fault": "fault", "detail": type(exc).__name__}
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:  # noqa: BLE001 - the answer is written whatever the streams do
            pass
        if os.getpid() == me:  # a fork of the loaded code writes nothing
            part = f"{answer_path}.{me}.part"
            try:
                with open(part, "x", encoding="utf-8") as stream:
                    json.dump(answer, stream)
                os.link(part, answer_path)  # written whole; only the first writer gets the name
            except OSError:
                pass
        os._exit(0)


def _answer(folder) -> dict:
    from qorqut import extension_contract as contract
    from qorqut.composition.extension_tables import row_of
    from qorqut.extension_registry import Found, _loaded
    try:
        manifest = contract.load_manifest(folder)
    except contract.ContractError:
        return {"fault": MANIFEST, "detail": None}
    made, problem = _loaded(Found(manifest.id, folder, manifest.delivery, manifest))
    if made is None:
        return {"fault": problem[0], "detail": problem[1]}
    try:
        tables = tuple(made.extension.tables())
    except Exception as exc:  # noqa: BLE001
        return {"fault": TABLES_FAULT, "detail": type(exc).__name__}
    if not tables:
        return {"row": None}
    try:
        return {"row": row_of(manifest.id, manifest.version, tables)}
    except DomainError:
        return {"fault": TABLES_FORM, "detail": None}


def _start_path(paths, ext_id, own=None) -> list[str]:
    """The path entries a start has for the other extensions: every ``code/`` before every ``deps/site/``, with ``own``
    (the staged code folder) where a start would find it among the downloaded ones."""
    from qorqut.bootstrap import extension_deps
    from qorqut import extension_registry as registry
    found = registry.discover(paths, app_version=registry.app_version(), platform=registry.current_platform())
    chosen = [item for item in found if item.fine and item.manifest.factory is not None and item.id != ext_id]
    codes = []
    for item in chosen:
        if own is not None and item.delivery == registry.DOWNLOADABLE and item.id > ext_id:
            codes.append(str(own))
            own = None
        codes.append(str(item.folder / registry.CODE_FOLDER))
    if own is not None:
        codes.append(str(own))
    return codes + [str(path) for item in chosen if (path := extension_deps.site(item.folder)).is_dir()]


def _type_name(detail):
    return detail if isinstance(detail, str) and _TYPE_NAME.fullmatch(detail) else None


def _sentence(answer, manifest) -> tuple[str | None, str | None]:
    """``(kind, finding)`` of a fault answer; ``(None, None)`` when the child cannot have written it."""
    from qorqut.extensions import Extension
    from qorqut.extension_registry import LOAD_FAULTS, NOT_LOADED, TABLES_FORM as FORM_SENTENCE, load_finding
    kind, detail = answer.get("fault"), answer.get("detail")
    finding = None
    if set(answer) == {"fault", "detail"} and isinstance(kind, str):
        if kind in ("fault", TABLES_FAULT):
            finding = NOT_LOADED.format(_type_name(detail) or "an error")
        elif kind == "parts":
            known = {name for name in vars(Extension) if not name.startswith("_")}
            if isinstance(detail, list) and detail and all(isinstance(name, str) and name in known for name in detail):
                finding = load_finding(kind, manifest.id, sorted(detail))
        elif kind == "other_module":
            finding = load_finding(kind, manifest.id, manifest.factory.partition(":")[0])
        elif detail is None:
            if kind in LOAD_FAULTS:
                finding = load_finding(kind, manifest.id)
            elif kind == TABLES_FORM:
                finding = FORM_SENTENCE
            elif kind == MANIFEST:
                finding = NOT_LOADED.format("its manifest could not be read")
    return (None, None) if finding is None else (kind, finding)


def declared(folder, *, others=()) -> tuple[dict | None, str | None]:
    """``(row or None, finding or None)`` of the folder's code, loaded in a child process that answers in a private
    file; its streams go nowhere, so nothing it starts can hold this process."""
    from qorqut import extension_contract as contract
    from qorqut.extension_registry import NOT_LOADED
    manifest = contract.load_manifest(folder)

    def failed(kind, finding, detail=""):
        LOGGER.warning("extension_code_not_loaded extension=%s kind=%s error=%s", manifest.id, kind, detail)
        return None, finding
    if not sys.executable:
        return failed("no_interpreter", NOT_LOADED.format(NO_INTERPRETER))
    answer = None
    try:
        with private_files.temporary_folder(prefix="qorqbot-tables-") as private:
            path = Path(private) / "answer.json"
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", _CHILD, json.dumps(sys.path), str(folder), json.dumps(list(others)),
                 str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            child.wait()
            received = path.read_bytes() if child.returncode == 0 and path.is_file() else None
        answer = json.loads(received) if received else None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    kind = finding = None
    if isinstance(answer, dict):
        if set(answer) == {"row"} and (answer["row"] is None or isinstance(answer["row"], dict)):
            return answer["row"], None
        kind, finding = _sentence(answer, manifest)
    if finding is None:
        return failed("no_answer", NOT_LOADED.format(NO_ANSWER))
    return failed(kind, finding, (kind in ("fault", TABLES_FAULT) and _type_name(answer["detail"])) or "")


def holds_tables(paths, ext_id) -> bool:
    from qorqut.composition.extension_tables import owner_of, recorded
    return any(getattr(item, "owner", None) == owner_of(ext_id) for item in recorded(paths.database))


def make_staged(paths, selection, change_id, folder, ext_id, version, *, ownership=None) -> str | None:
    """Make a staged folder's tables; None, or the note the change fails with. ``selection`` is called only when tables
    are made, and its failure stops the start so that the change stays pending."""
    from qorqut import extension_contract as contract
    from qorqut.composition.extension_tables import ADDS, contribution_of, judge, recorded
    from qorqut.extension_registry import CODE_FOLDER
    if contract.load_manifest(folder).factory is None:
        return None

    def failed(note):
        return f"{note} {KEPT}" if holds_tables(paths, ext_id) else note
    row, finding = declared(folder, others=_start_path(paths, ext_id, Path(folder).resolve() / CODE_FOLDER))
    if finding is not None:
        return failed(finding)
    if row is None:
        return None
    try:
        if row.get("id") != ext_id:
            raise DomainError("invalid_installation", f"its code declares tables for {row.get('id')!r}")
        verdict, row = judge(ext_id, version, (contribution_of(row),), recorded(paths.database))
    except DomainError as exc:
        return failed(_not_made(ext_id, exc))
    if verdict != ADDS:
        return None
    chosen = selection()
    try:
        make_one(paths, chosen, ext_id, row, attempt=change_id, ownership=ownership)
    except (DomainError, OSError) as exc:
        return failed(_not_made(ext_id, exc))
    return None
