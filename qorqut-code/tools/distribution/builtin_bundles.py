#!/usr/bin/env python3
"""Check and place a release's built-in extension bundles into an app's extension folder.

The listing names bundle files beside it. Needs the app on the import path, as the release tools do.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile

from qorqut import extension_registry
from qorqut.bootstrap import extension_bundle as reading
from qorqut.extension_contract import SPECIFIER, VERSION
from qorqut.extensions import EXTENSION_ID
from qorqut_system import private_files

LISTING = 'builtin-bundles.json'


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value)


def _entries(listing):
    """The listing's entries, checked for structure; the named bundles are not read."""
    try:
        value = json.loads(Path(listing).read_text(), object_pairs_hook=reading.unique_object)
    except (OSError, ValueError):
        raise ValueError('The built-in bundle listing cannot be read.') from None
    if not (isinstance(value, dict) and set(value) == {'format', 'app_version', 'bundles'}
            and type(value['format']) is int and value['format'] == 1
            and _matches(VERSION, value['app_version']) and isinstance(value['bundles'], list)):
        raise ValueError('The built-in bundle listing has an invalid format.')
    for entry in value['bundles']:
        if not isinstance(entry, dict) or set(entry) != {
                'id', 'version', 'platform', 'file', 'sha256', 'size', 'requires'}:
            raise ValueError('A built-in bundle entry has invalid fields.')
        name, requires = entry['file'], entry['requires']
        if not (_matches(EXTENSION_ID, entry['id']) and _matches(VERSION, entry['version'])
                and _matches(reading.BUNDLE_PLATFORM, entry['platform'])
                and isinstance(name, str) and name not in ('', '.', '..') and Path(name).name == name
                and '\\' not in name and _matches(reading.SHA256, entry['sha256'])
                and type(entry['size']) is int and entry['size'] >= 0
                and isinstance(requires, dict) and set(requires) == {'qorqbot', 'extensions'}):
            raise ValueError('A built-in bundle entry is invalid.')
        spec, needed = requires['qorqbot'], requires['extensions']
        if not (isinstance(spec, str) and SPECIFIER.fullmatch(spec.replace(' ', '')) and isinstance(needed, list)
                and all(_matches(EXTENSION_ID, other) for other in needed)
                and len(needed) == len(set(needed)) and entry['id'] not in needed):
            raise ValueError('A built-in bundle entry has invalid requirements.')
    return value['bundles']


def _verify(path, entry, app_version):
    if not path.is_file() or path.stat().st_size != entry['size']:
        raise ValueError('A built-in bundle is missing or has the wrong size.')
    if reading.checksum(path) != entry['sha256']:
        raise ValueError('A built-in bundle has the wrong checksum.')
    if reading.check_bundle(path):
        raise ValueError('A built-in bundle does not pass its check.')
    with tarfile.open(path, 'r:gz') as archive:
        header = json.load(archive.extractfile(reading.HEADER))
    if any(header[key] != entry[key] for key in ('id', 'version', 'platform')):
        raise ValueError('A built-in bundle header differs from its listing.')
    if app_version is None:
        return
    try:
        admitted = extension_registry.admits(app_version, entry['requires']['qorqbot'])
    except ValueError:
        raise ValueError('The app version is invalid.') from None
    if not admitted:
        raise ValueError('A built-in bundle does not admit this app version.')


def _move_in(chosen, target):
    moved = []
    try:
        with private_files.temporary_folder(folder=target.parent, prefix='.builtin-bundles-') as temporary:
            temporary = Path(temporary)
            for ext_id, path in chosen.items():
                try:
                    reading.unpack(path, temporary / ext_id)
                except ValueError:
                    raise ValueError('A built-in bundle could not be unpacked.') from None
            for ext_id in chosen:
                os.rename(temporary / ext_id / ext_id, target / ext_id)
                moved.append(target / ext_id)
    except BaseException:
        for folder in reversed(moved):
            shutil.rmtree(folder, ignore_errors=True)
        raise


def place(listing, target, *, platform, app_version=None):
    listing, target = Path(listing), Path(target)
    if not _matches(reading.BUNDLE_PLATFORM, platform):
        raise ValueError('The target bundle platform is invalid.')
    if not target.is_dir():
        raise ValueError('The built-in extension target is not a folder.')
    entries = _entries(listing)
    try:
        variants = {}
        for entry in entries:
            path = listing.parent / entry['file']
            _verify(path, entry, app_version)
            paths = variants.setdefault(entry['id'], {})
            if entry['platform'] in paths:
                raise ValueError('A built-in extension has two bundles for one platform.')
            paths[entry['platform']] = path
        chosen = {ext_id: paths.get(platform) or paths.get('any') for ext_id, paths in variants.items()}
        if not all(chosen.values()):
            raise ValueError('A built-in extension has no bundle for this platform.')
        if any(set(entry['requires']['extensions']) - chosen.keys() for entry in entries):
            raise ValueError('A built-in extension requires another built-in that is not placed.')
        if any(os.path.lexists(target / ext_id) for ext_id in chosen):
            raise ValueError('A built-in extension destination already exists.')
        _move_in(chosen, target)
    except (OSError, tarfile.TarError, UnicodeError) as error:
        raise ValueError('The built-in bundles could not be checked or placed.') from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('listing', type=Path)
    parser.add_argument('target', type=Path)
    parser.add_argument('--platform', required=True)
    parser.add_argument('--app-version')
    options = parser.parse_args(argv)
    place(options.listing, options.target, platform=options.platform, app_version=options.app_version)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f'Built-in bundles: {error}', file=sys.stderr)
        raise SystemExit(1)
