"""A seeded instance built once per checkout revision and copied to every test class.

The runtime tests pay for an export of the repository, ``initialize_installation`` and
``seed_instance`` in every class that needs a new instance (``RuntimeCase`` and the files that
seed one directly): tens of seconds per class, spent again by the next file. This module builds
the export once per commit and one seeded instance per (commit, arguments) under
``~/.cache/qorqut-tests/``, behind a file lock so parallel workers build it once, and hands every
class its own copy at a fresh root.

What a seeded instance embeds was measured before this was written (one export, two seeds at two
different instance roots, compared file by file, cell by cell). The export path is embedded and
digested: the binding record's inventory names it as the ``root`` of every committed-export
source, the imported package manifests the installer writes repeat it as text, the agentic
layer's git commit contains those manifests, and the import manifest digests the files they
appear in. The instance's own root is different: only the binding record's ``root`` and
``state`` name it, and the databases store it in rows (workspaces, the agentic store's root);
neither is covered by a digest.

So every class reads the one stable export of the commit (or of the deliberate variant a test
builds) and a copy only rebinds the instance root: ordinary files and symlink targets are
rewritten and the databases are updated through SQL, with their immutability triggers taken down
and put back with their exact stored definitions. ``_rebind`` then scans every file, symlink
target and stored cell and fails if the template root remains. Per-seed randomness — the instance
id, the history repositories' commit ids, UUIDs, timestamps, the attention key and the empty lock
files with random names — differs between two fresh seeds too, so a copy keeps the template's
values and stays internally consistent. Setting ``QORQUT_TEST_NO_TEMPLATE=1`` builds each
instance afresh at its own root from the same stable export.

The rights of the folders do not depend on the caller's umask: the seeding runs under the private one, as the installer's does.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat

FORMAT = 3  # the template layout and the copy's rebind rules; raise to rebuild every cache
RECORD = "created.json"
READY = "ready"

_EXPORTERS: dict[str, object] = {}


def disabled() -> bool:
    """``QORQUT_TEST_NO_TEMPLATE=1`` turns the template and the shared export off."""
    return bool(os.environ.get("QORQUT_TEST_NO_TEMPLATE"))


def cache_root() -> Path:
    """The scratch caches of the test suite (see the repository's test documentation)."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "qorqut-tests"


def shared_export(repository, commit) -> Path:
    """This checkout's export of ``commit``, built once and shared by every test file.

    The export is a pure function of the commit, so one copy serves every worktree at that
    revision. Never write into it: call ``export_copy`` for a copy a test can mutate. A build
    writes a private staging tree and renames it into place, so a worker that dies mid-export
    can never leave a half export that the next one trusts."""
    repository, commit = Path(repository), str(commit)
    exports = cache_root() / "exports"
    final = exports / commit
    if final.is_dir():
        return final
    with _exclusive(exports / (commit + ".lock")):
        if not final.is_dir():
            staging = exports / f"{commit}.building-{os.getpid()}"
            if staging.exists():
                _remove_tree(staging)
            try:
                _exporter(repository).export(repository, commit, staging)
                os.replace(staging, final)
            finally:
                if staging.exists():
                    _remove_tree(staging)
    return final


def export_copy(repository, commit, destination, *, source_export=None) -> Path:
    """A private copy of the shared export at ``destination``, as the exporter itself writes it.

    Tests that mutate an export (retirements, native updates) get their own copy; the shared
    export in the cache stays pristine for every other file. ``source_export`` is for tests that
    first make a deliberately modified export; its manifest digest gives it a separate stable
    cache entry."""
    repository, destination = Path(repository), Path(destination)
    if disabled():
        if source_export is None:
            _exporter(repository).export(repository, commit, destination)
        elif Path(source_export).resolve() != destination.resolve():
            copy_tree(Path(source_export), destination)
        return destination
    cached = _cached_export(repository, str(commit), source_export)
    if Path(cached).resolve() != destination.resolve():
        copy_tree(cached, destination)
    return destination


def seeded_instance(instance_root, export_root=None, *, repository, commit, removed=(),
                    selected_extensions=(), extensions=None, owner_name="Owner", source_export=None,
                    seed_variant=()):
    """The instance one test class needs, copied from the shared template.

    ``instance_root`` is an absolute destination whose parents exist and that does not exist yet.
    ``export_root``, when given, is where the class gets its own copy of the export to read (and
    modify): the seeding itself always reads the one stable export of this commit, because a
    seeded instance records that path and every digest derived from it. ``removed`` names the
    built-in extension folders the class keeps out of its copy (``RuntimeCase.KEEP``), and the
    other arguments are the seeding's own. Returns the ``InstancePaths`` (components from the
    class's export copy) and the ``seed_instance`` result. ``source_export`` supplies a
    deliberately modified export; ``seed_variant`` distinguishes caller-controlled seed behavior
    such as scoped patches to installation constants. With the template off, the instance is built
    afresh at its root from the same stable export."""
    from qorqut.extensions import NO_EXTENSIONS

    instance_root = Path(os.path.realpath(instance_root))
    selection = NO_EXTENSIONS if extensions is None else extensions
    export = _cached_export(Path(repository), str(commit), source_export)
    if disabled():
        instance_root.mkdir(mode=0o700)
        created = _seed(instance_root, export, selected_extensions, selection, owner_name)
        roots = _class_export(export, export_root, removed)
        return _paths(instance_root, roots), created
    template = _template(Path(repository), str(commit), export, selected_extensions, selection,
                         owner_name, seed_variant)
    copy_tree(template / "instance", instance_root)
    _rebind(instance_root, template / "instance")
    created = json.loads((template / RECORD).read_text())
    roots = _class_export(export, export_root, removed)
    return _paths(instance_root, roots), created


def _class_export(seed_export, export_root, removed):
    """The export copy a class reads: the stable one itself when no destination is asked for."""
    if export_root is None:
        return Path(seed_export)
    export_root = Path(os.path.realpath(export_root))
    if not export_root.exists():
        copy_tree(seed_export, export_root)
    if removed:
        manifest = json.loads((export_root / "SOURCE-MANIFEST.json").read_text())
        code = {component["name"]: component["destination"] for component in manifest["components"]}["qorqut-code"]
        for name in removed:
            folder = export_root / code / "extensions" / name
            if folder.is_dir():
                shutil.rmtree(folder)
    return export_root


# --------------------------------------------------------------------------- building


def _seed(instance_root, export_root, selected_extensions, selection, owner_name):
    """The original per-class seeding: prepare and initialize the instruction layer, then seed, with the installer's umask."""
    from qorqut.agentic.installation import initialize_installation, prepare_installation
    from qorqut.bootstrap.initialize import seed_instance
    from qorqut_system import private_files

    paths = _paths(instance_root, export_root)
    with private_files.private_umask():
        initialize_installation(paths, prepare_installation(export_root, selected_extensions))
        return seed_instance(paths, export_root, selection, owner_name)


def _kept(final, marker) -> bool:
    """Whether a complete template is in place and its private root is private; any other is built again."""
    root = final / "instance" / "operations"
    return marker.is_file() and root.is_dir() and not stat.S_IMODE(root.stat().st_mode) & 0o077


def _cached_export(repository, commit, source_export=None) -> Path:
    """Return the stable export tree used by a template build.

    Canonical exports are shared by commit. A test-modified export is shared only with another
    identical manifest, which includes component digests for its files.
    """
    if source_export is None:
        return shared_export(repository, commit)
    source = Path(source_export).resolve()
    manifest = source / "SOURCE-MANIFEST.json"
    if not manifest.is_file():
        raise RuntimeError(f"the source export has no manifest: {manifest}")
    manifest_bytes = manifest.read_bytes()
    canonical = shared_export(repository, commit)
    if (canonical / "SOURCE-MANIFEST.json").read_bytes() == manifest_bytes:
        return canonical
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    root = cache_root() / "exports" / "variants"
    final = root / f"{commit}-{manifest_digest}"
    if final.is_dir() and hashlib.sha256((final / "SOURCE-MANIFEST.json").read_bytes()).hexdigest() == manifest_digest:
        return final
    with _exclusive(root / (final.name + ".lock")):
        if final.is_dir() and hashlib.sha256((final / "SOURCE-MANIFEST.json").read_bytes()).hexdigest() == manifest_digest:
            return final
        if final.exists():
            _remove_tree(final)
        # A private staging tree renamed into place: an interrupted copy must never look complete.
        staging = root / f"{final.name}.building-{os.getpid()}"
        if staging.exists():
            _remove_tree(staging)
        try:
            copy_tree(source, staging)
            if hashlib.sha256((staging / "SOURCE-MANIFEST.json").read_bytes()).hexdigest() != manifest_digest:
                raise RuntimeError("the source export changed while it was copied")
            os.replace(staging, final)
        finally:
            if staging.exists():
                _remove_tree(staging)
    return final


def _template(repository, commit, export, selected_extensions, selection, owner_name, seed_variant) -> Path:
    """The cached template for one seeding, built once under a file lock.

    The template seeds against the stable export itself (never a copy): the binding it seals names
    that path, and it has to stay the same one every class and every fresh build reads.
    ``<key>.ready`` is the marker that a complete template is in place; a build that died halfway
    leaves none, and the next builder under the lock starts over."""
    material = {"format": FORMAT, "commit": commit,
                "export_arguments": (),
                "selected_extensions": sorted(selected_extensions),
                "extensions": list(selection.ids),
                "owner_name": owner_name,
                "seed_variant": seed_variant,
                "agentic": _agentic_version(),
                "manifest": hashlib.sha256((export / "SOURCE-MANIFEST.json").read_bytes()).hexdigest()}
    key = f"{commit[:12]}-{hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:20]}"
    root = cache_root() / "instances"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    final = root / key
    marker = root / (key + "." + READY)
    if _kept(final, marker):
        return final
    with _exclusive(root / (key + ".lock")):
        if _kept(final, marker):
            return final
        marker.unlink(missing_ok=True)
        if final.exists():
            _remove_tree(final)
        final.mkdir(mode=0o700)
        instance = final / "instance"
        instance.mkdir(mode=0o700)
        created = _seed(instance, export, selected_extensions, selection, owner_name)
        (final / RECORD).write_text(json.dumps(created, sort_keys=True, indent=1) + "\n")
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    return final


def _paths(instance_root, export_root):
    """``InstancePaths`` with the components the export's manifest names, as the callers derive them."""
    from qorqut.bootstrap.initialize import COMPONENT_SOURCES
    from qorqut.instance_paths import InstancePaths

    manifest = json.loads((Path(export_root) / "SOURCE-MANIFEST.json").read_text())
    sources = {item["name"]: item["destination"] for item in manifest["components"]}
    components = {name: (Path(export_root) / sources[source] / sub).resolve()
                  for name, (source, sub) in COMPONENT_SOURCES.items()}
    return InstancePaths(Path(instance_root), components)


def _agentic_version():
    try:
        return importlib.metadata.version("qorqut-agentic")
    except importlib.metadata.PackageNotFoundError:
        return "absent"


def _exporter(repository):
    """The repository's own export tool, loaded once per repository path."""
    repository = Path(repository)
    if str(repository) not in _EXPORTERS:
        tool = repository / "qorqut-code" / "tools" / "export-unified.py"
        if not tool.is_file():
            raise RuntimeError(f"the export tool is missing: {tool}")
        spec = importlib.util.spec_from_file_location(f"instance_template_export_{abs(hash(str(tool)))}", tool)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _EXPORTERS[str(repository)] = module
    return _EXPORTERS[str(repository)]


def _remove_tree(path):
    """Remove a tree of files Git marked read-only, as the tests' own ``remove_tree`` does."""
    def clear(function, name, error):
        if os.name != "nt":      # elsewhere this mark does not prevent a removal, and the new mode would lock a folder
            raise error
        os.chmod(name, stat.S_IWRITE)
        function(name)
    shutil.rmtree(path, onexc=clear)


# --------------------------------------------------------------------------- copying


def copy_tree(source, destination):
    """``shutil.copytree`` keeps file modes but makes directories with the umask's; this copy
    keeps every directory's own mode too, so a seeded private tree stays private."""
    source, destination = Path(source), Path(destination)
    destination.mkdir(parents=True)
    os.chmod(destination, stat.S_IMODE(os.stat(source, follow_symlinks=False).st_mode))
    for entry in sorted(os.scandir(source), key=lambda item: item.name):
        target = destination / entry.name
        if entry.is_symlink():
            os.symlink(os.readlink(entry.path), target)
        elif entry.is_dir(follow_symlinks=False):
            copy_tree(Path(entry.path), target)
        else:
            shutil.copy2(entry.path, target, follow_symlinks=False)


def _exclusive(path):
    """An exclusive file lock, so parallel workers build one template or export, never two."""
    import fcntl
    from contextlib import contextmanager

    @contextmanager
    def held():
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
    return held()


# --------------------------------------------------------------------------- rebinding


def _rebind(instance_root, template_instance):
    """Point the copied instance at its own root, and prove the template's root is gone.

    The export a template was seeded from is never copied: every class reads that one stable
    export, so the binding record's inventory, its digests, the imported package manifests and
    the agentic layer's git tree are exactly the template's and stay valid. What does name the
    instance's own root is the binding record's ``root`` and ``state`` and the database rows
    (workspaces, the agentic store's root); none of it is covered by a digest. Database cells may
    be protected by immutability triggers; those exact stored definitions are restored inside the
    same transaction after rewriting. The final scan includes ordinary files, symlink targets and
    every stored SQLite cell, and fails if the template root remains.
    """
    roots = ((str(template_instance), str(instance_root)),)
    databases = sorted(Path(instance_root).rglob("*.sqlite3"))
    for database in databases:
        # Fold any write-ahead log into the database first: its frames carry page checksums, so
        # rewriting bytes inside it would corrupt them, and the SQL pass then sees every cell.
        _checkpoint(database)
    for path in Path(instance_root).rglob("*"):
        if path.is_symlink():
            target = os.readlink(path)
            rewritten = _rewrite_text(target, roots)
            if target != rewritten:
                path.unlink()
                os.symlink(rewritten, path)
        elif path.is_file() and not _is_database_file(path):
            body = path.read_bytes()
            rewritten = _rewrite_bytes(body, roots)
            if rewritten != body:
                path.write_bytes(rewritten)
    for database in databases:
        _rebind_database(database, roots)
    _verify_rebound(instance_root, tuple(old for old, _ in roots))


def _is_database_file(path):
    """A database, or one of the journal files SQLite derives from it (never edited by bytes)."""
    name = path.name
    return name.endswith(".sqlite3") or name.endswith(("-wal", "-shm", "-journal"))


def _checkpoint(path):
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def _rewrite_bytes(value, roots):
    for old, new in roots:
        value = value.replace(old.encode(), new.encode())
    return value


def _rewrite_text(value, roots):
    for old, new in roots:
        value = value.replace(old, new)
    return value


def _rebind_database(path, roots):
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            by_table = {}
            for table, column, rowid, value in _root_cells(connection, roots):
                by_table.setdefault(table, []).append((column, rowid, value))
            for table, updates in by_table.items():
                guards = _triggers(connection, table)
                for name in guards:
                    connection.execute(f'DROP TRIGGER {_quote(name)}')
                try:
                    for column, rowid, value in updates:
                        replacement = (_rewrite_text(value, roots) if isinstance(value, str)
                                       else _rewrite_bytes(value, roots))
                        connection.execute(f'UPDATE {_quote(table)} SET {_quote(column)} = ? WHERE rowid = ?',
                                           (replacement, rowid))
                finally:
                    for sql in guards.values():
                        connection.execute(sql)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def _root_cells(connection, roots):
    """Every stored cell that mentions an old root: (table, column, rowid, value)."""
    found = []
    tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        cursor = connection.execute(f'SELECT rowid, * FROM {_quote(table)}')
        names = [description[0] for description in cursor.description]
        for row in cursor.fetchall():
            for index, value in enumerate(row[1:], start=1):
                if ((isinstance(value, str) and any(old in value for old, _ in roots))
                        or (isinstance(value, bytes) and any(old.encode() in value for old, _ in roots))):
                    found.append((table, names[index], row[0], value))
    return found


def _quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def _triggers(connection, table):
    """The exact stored definitions of one table's triggers, in their creation order."""
    return {name: sql for name, sql in connection.execute(
        'SELECT name, sql FROM sqlite_master WHERE type = "trigger" AND tbl_name = ?', (table,))}


def _verify_rebound(instance_root, old_roots):
    """No file, symlink target or database cell keeps an old template root."""
    needles = tuple(old.encode() for old in old_roots)
    for path in Path(instance_root).rglob("*"):
        if path.is_symlink():
            if any(needle in os.fsencode(os.readlink(path)) for needle in needles):
                raise RuntimeError(f"{path} still names a template root in its symlink target")
            continue
        if not path.is_file():
            continue
        if path.name.endswith(".sqlite3"):
            # Closed here: the connection's own ``with`` does not close it, and one left open keeps the side files in place.
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
                left = _root_cells(connection, tuple((old, "") for old in old_roots))
            if left:
                raise RuntimeError(f"{path} still names the template root in {len(left)} cells")
        elif any(needle in path.read_bytes() for needle in needles):
            raise RuntimeError(f"{path} still names the template root")
