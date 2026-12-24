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
_ENTRY_KEYS = {'id', 'version', 'platform', 'file', 'sha256', 'size', 'requires'}


def _entries(listing):
    """The checked structure of a listing, without reading the named bundles."""
    try:
        value = json.loads(Path(listing).read_text(), object_pairs_hook=reading.unique_object)
    except (OSError, UnicodeError, ValueError):
        raise ValueError('The built-in bundle listing cannot be read.') from None
    if (not isinstance(value, dict) or set(value) != {'format', 'app_version', 'bundles'}
            or type(value['format']) is not int or value['format'] != 1
            or not isinstance(value['app_version'], str) or not VERSION.fullmatch(value['app_version'])
            or not isinstance(value['bundles'], list)):
        raise ValueError('The built-in bundle listing has an invalid format.')
    for entry in value['bundles']:
        if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
            raise ValueError('A built-in bundle entry has invalid fields.')
        name, required = entry['file'], entry['requires']
        if (not isinstance(entry['id'], str) or not EXTENSION_ID.fullmatch(entry['id'])
                or not isinstance(entry['version'], str) or not VERSION.fullmatch(entry['version'])
                or not isinstance(entry['platform'], str) or not reading.BUNDLE_PLATFORM.fullmatch(entry['platform'])
                or not isinstance(name, str) or not name or name in ('.', '..')
                or Path(name).name != name or '\\' in name
                or not isinstance(entry['sha256'], str) or not reading.SHA256.fullmatch(entry['sha256'])
                or type(entry['size']) is not int or entry['size'] < 0
                or not isinstance(required, dict) or set(required) != {'qorqbot', 'extensions'}):
            raise ValueError('A built-in bundle entry is invalid.')
        spec, needed = required['qorqbot'], required['extensions']
        if (not isinstance(spec, str) or not SPECIFIER.fullmatch(spec.replace(' ', ''))
                or not isinstance(needed, list)
                or any(not isinstance(item, str) or not EXTENSION_ID.fullmatch(item) for item in needed)
                or len(needed) != len(set(needed)) or entry['id'] in needed):
            raise ValueError('A built-in bundle entry has invalid requirements.')
    return value['bundles']


def place(listing, target, *, platform, app_version=None):
    """Verify the listing and its bundles, then place one bundle for each id; leave nothing placed on failure."""
    listing, target = Path(listing), Path(target)
    if not isinstance(platform, str) or not reading.BUNDLE_PLATFORM.fullmatch(platform):
        raise ValueError('The target bundle platform is invalid.')
    if not target.is_dir():
        raise ValueError('The built-in extension target is not a folder.')
    entries = _entries(listing)
    by_id = {}
    try:
        for entry in entries:
            path = listing.parent / entry['file']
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
            if app_version is not None:
                try:
                    admitted = extension_registry.admits(app_version, entry['requires']['qorqbot'])
                except ValueError:
                    raise ValueError('The app version is invalid.') from None
                if not admitted:
                    raise ValueError('A built-in bundle does not admit this app version.')
            variants = by_id.setdefault(entry['id'], {})
            if entry['platform'] in variants:
                raise ValueError('A built-in extension has two bundles for one platform.')
            variants[entry['platform']] = (entry, path)
        chosen = {}
        for ext_id, variants in by_id.items():
            candidate = variants.get(platform) or variants.get('any')
            if candidate is None:
                raise ValueError('A built-in extension has no bundle for this platform.')
            chosen[ext_id] = candidate
        for entry in entries:
            if any(other not in chosen for other in entry['requires']['extensions']):
                raise ValueError('A built-in extension requires another built-in that is not placed.')
        if any(os.path.lexists(target / ext_id) for ext_id in chosen):
            raise ValueError('A built-in extension destination already exists.')

        moved = []
        try:
            with private_files.temporary_folder(folder=target.parent, prefix='.builtin-bundles-') as temporary:
                temporary = Path(temporary)
                for ext_id, (_, path) in chosen.items():
                    try:
                        reading.unpack(path, temporary / ext_id)
                    except ValueError:
                        raise ValueError('A built-in bundle could not be unpacked.') from None
                for ext_id in chosen:
                    destination = target / ext_id
                    os.rename(temporary / ext_id / ext_id, destination)
                    moved.append(destination)
        except BaseException:
            for path in reversed(moved):
                shutil.rmtree(path, ignore_errors=True)
            raise
    except (OSError, tarfile.TarError, UnicodeError) as error:
        raise ValueError('The built-in bundles could not be checked or placed.') from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('listing', type=Path)
    parser.add_argument('target', type=Path)
    parser.add_argument('--platform', required=True)
    parser.add_argument('--app-version')
    args = parser.parse_args(argv)
    place(args.listing, args.target, platform=args.platform, app_version=args.app_version)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except ValueError as error:
        print('Built-in bundles: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
