#!/usr/bin/env python3
"""Keep the names of extension tables and core tables apart: three rules for us at release time, not limits for an owner.

An extension's own tables, indexes and triggers are named ``<id>_...``. So that a later core release can never take a
name an extension already uses, and two extensions can never claim one name:

- rule (a): no core table, index or trigger name starts with ``<id>_`` for an id ever published in an index;
- rule (b): no new extension id is one for which a core object name already starts with ``<id>_``;
- the id rule: no id equals another published id followed by ``_`` and more (``ab`` and ``ab_c``), whichever came
  first; the ids of the extensions the app ships count as published.

The ids ever published are the entries of the released index files (``--released``, each an index as
``extension_index.py`` writes it); an index about to be released is given with ``--new``, and its ids that no released
index has are the new ones. The core names come from the composition the app itself builds with no extension, compiled
as a store is (``host_assembly`` and ``compile_target``), never from a list kept by hand: core, and every extension
this app ships today (``shipped_factories``: the release tools' own lists of the optional connectors and the bundled
extensions), composed in a process of its own from this tree's package folders, or from where a package is installed.
A shipped package this copy of Qorqbot does not hold at all (the release export leaves optional ones out) is left out
and said in one line. Needs the app on the import path, as the index tool does. Exits 1 with one line per clash, 0
when there is none.

The bundle builder and ``extension_contract --load`` refuse an id by rule (b) (``taken_prefix``) and by the id rule
against the ids the app ships, and the index builder two ids by the id rule (``id_clashes``), through the functions
here.
"""
import argparse
import functools
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

DISTRIBUTION = Path(__file__).resolve().parent
REPOSITORY = DISTRIBUTION.parents[2]
PACKAGE_ROOTS = tuple(REPOSITORY / place for place in ('qorqut-code/extensions', 'extensions'))
# Runs in a process of its own: argv[1] is the import path, argv[2] the factories, both JSON lists.
_COMPOSE = '''
import importlib, inspect, json, sys
sys.path[:0] = json.loads(sys.argv[1])
from qorqut.composition.assembly import host_assembly
from qorqut.extensions import Extension, ExtensionSet
from qorqut.service.changes import ChangeFeed
from qorqut_operations.errors import DomainError
from qorqut_operations.storage.inventory import compile_target

made, ids = [], []
for factory in json.loads(sys.argv[2]):
    module_name, _, attribute = factory.partition(':')
    module = importlib.import_module(module_name)
    try:
        extension = getattr(module, attribute)()
        made.append(extension)
        ids.append(extension.id)
    except DomainError:
        # Not built without a configuration: the ids are enough when no class declares storage.
        own = [value for value in vars(module).values() if inspect.isclass(value)
               and issubclass(value, Extension) and value.__module__ == module.__name__]
        if not own or any(value.storage is not Extension.storage for value in own):
            raise SystemExit('needs a configuration to be composed: ' + factory)
        ids += [value.id for value in own]
target = compile_target(host_assembly(ChangeFeed(), ExtensionSet(tuple(made))))
print(json.dumps({'names': sorted({name for _, name in target.objects}), 'ids': sorted(set(ids))}))
'''


def _tool(name):
    spec = importlib.util.spec_from_file_location(f'extension_names_{name}', DISTRIBUTION / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def shipped_factories():
    return tuple(sorted({*_tool('native_extension').FACTORIES.values(), *_tool('native_launch').BUNDLED_FACTORIES}))


def _package(factory):
    return factory.partition(':')[0].split('.')[0]


def _package_folder(factory):
    """The folder of PACKAGE_ROOTS holding the factory's package (an extension keeps it in code/), or None."""
    package = _package(factory)
    found = [holder for root in PACKAGE_ROOTS if root.is_dir() for folder in sorted(root.iterdir())
             for holder in (folder, folder / 'code') if (holder / package).is_dir()]
    if len(found) > 1:
        raise ValueError(f'This tree holds the package {package} more than once.')
    return str(found[0]) if found else None


def left_out_sentence(packages):
    return (f"The names and ids of the extensions in {', '.join(packages)} were not checked: this copy of Qorqbot "
            f"does not hold {'that package' if len(packages) == 1 else 'those packages'}.")


@functools.cache
def _shipped(factories):
    """(object names, extension ids) of the core store with these extensions; absent packages are noted on stderr."""
    places = {factory: _package_folder(factory) for factory in factories}
    absent = {_package(factory) for factory, folder in places.items()
              if folder is None and importlib.util.find_spec(_package(factory)) is None}
    if absent:
        print(left_out_sentence(sorted(absent)), file=sys.stderr)
    present = [factory for factory in factories if _package(factory) not in absent]
    if not present:
        return (), ()
    folders = sorted(set(places.values()) - {None})
    done = subprocess.run(
        [sys.executable, '-I', '-B', '-c', _COMPOSE, json.dumps([*folders, *sys.path]), json.dumps(present)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode:
        reason = (done.stderr.strip().splitlines() or ['no reason given'])[-1]
        raise ValueError('The extensions the app ships could not be composed: ' + reason)
    found = json.loads(done.stdout)
    return tuple(found['names']), tuple(found['ids'])


def _of_shipped(factories):
    return _shipped(tuple(shipped_factories() if factories is None else factories))


def shipped_ids(factories=None):
    return _of_shipped(factories)[1]


def core_names(extra=(), factories=None):
    """Every table, index and trigger name this checkout can put into a store, with extra storage contributions."""
    from qorqut.composition.assembly import HostComposition, host_contributions
    from qorqut.service.changes import ChangeFeed
    from qorqut_operations.storage.inventory import compile_target

    composition = HostComposition()
    for contribution in (*host_contributions(ChangeFeed()), *extra):
        composition.add(contribution)
    names = {name for _, name in compile_target(composition.freeze()).objects}
    return sorted(names.union(_of_shipped(factories)[0]))


@functools.cache
def _every_name():
    return tuple(core_names())


def taken_prefix(ext_id, names=None):
    """The first name that starts with <id>_, or None."""
    names = _every_name() if names is None else names
    return next((name for name in names if name.startswith(ext_id + '_')), None)


def taken_sentence(ext_id, name):
    return (f'the new extension id {ext_id} cannot be used, as the name {name}, which Qorqbot can put into a database, '
            f'starts with {ext_id}_.')


def id_sentence(short, long):
    return f'the extension id {long} is the id {short} followed by _ and more.'


def id_clashes(ids, shipped=None):
    """(short, long) pairs where long is short plus _ and more; shipped ids count, but one of each pair is of ids."""
    ids = set(ids)
    every = sorted(ids.union(shipped_ids() if shipped is None else shipped))
    return [(short, long) for short in every for long in every
            if long.startswith(short + '_') and not ids.isdisjoint((short, long))]


def index_ids(paths):
    from qorqut import extension_index
    found = set()
    for path in paths:
        try:
            found.update(entry.id for entry in extension_index.load(Path(path)).entries)
        except extension_index.ExtensionIndexError as error:
            raise ValueError(f'The index {Path(path).name} cannot be used: {error}') from None
    return found


def clashes(released, new=(), names=None):
    names = core_names() if names is None else names
    released = set(released)
    every = released.union(new)
    found = []
    for ext_id in sorted(every):
        for name in names:
            if not name.startswith(ext_id + '_'):
                continue
            found.append(
                f'Rule (a): the name {name}, which Qorqbot can put into a database, starts with {ext_id}_, '
                f'and {ext_id} is a published extension id.' if ext_id in released
                else f'Rule (b): {taken_sentence(ext_id, name)}')
    return found + [f'The id rule: {id_sentence(*pair)}' for pair in id_clashes(every)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--released', action='append', type=Path, default=[],
                        help='a released index file; give it once for each')
    parser.add_argument('--new', action='append', type=Path, default=[], help='an index file about to be released')
    options = parser.parse_args(argv)
    try:
        found = clashes(index_ids(options.released), index_ids(options.new))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    print('\n'.join(found) if found else 'No extension id and name clash.')
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
