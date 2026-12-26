#!/usr/bin/env python3
"""Write the index of downloadable extensions for one release from the extension folders and their built bundles.

Every given folder whose manifest says ``delivery: downloadable`` gets one entry; other folders are left out. Each such
folder needs at least one format 2 bundle built from it (``extension_bundle.py build-folder``), at most one per platform.
A bundle's address is ``--base-url`` followed by its file name. The same inputs give the same bytes. Needs the app on the
import path, as the checker does. The file format is described in ``qorqut/extension_index.py``, which reads it.
"""
import argparse
import functools
import importlib.util
import json
from pathlib import Path
import sys
import tarfile


@functools.cache
def _tool(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def downloadable_folders(folders):
    """{id: (folder, manifest, folder digest)} of the folders whose manifest says delivery: downloadable."""
    from qorqut.bootstrap import extension_bundle as reading
    from qorqut.extension_contract import ContractError, load_manifest

    downloadable = {}
    for folder in (Path(given).absolute() for given in folders):
        try:
            manifest = load_manifest(folder)
        except ContractError as error:
            raise ValueError(f'The folder {folder.name} breaks the contract: {error}') from None
        if manifest.delivery != 'downloadable':
            continue
        if manifest.id in downloadable:
            raise ValueError(f'Two folders have the id {manifest.id}.')
        files = _tool('extension_bundle').folder_files(folder)
        downloadable[manifest.id] = folder, manifest, reading.folder_digest(files, manifest.id)
    names = _tool('extension_names')
    for short, long in names.id_clashes(downloadable):
        raise ValueError(f'The folders cannot be indexed together: {names.id_sentence(short, long)}')
    return downloadable


def build_index(folders, bundles, app_version, base_url):
    from qorqut import extension_index
    from qorqut.bootstrap import extension_bundle as reading

    downloadable = downloadable_folders(folders)
    built = {}
    for path in map(Path, bundles):
        found = reading.check_bundle(path)
        if found:
            raise ValueError(f'The bundle {path.name} does not pass its check: ' + ' '.join(found))
        with tarfile.open(path, mode='r:gz') as tar:
            header = json.loads(tar.extractfile(reading.HEADER).read())
        ext_id, platform = header['id'], header['platform']
        if ext_id not in downloadable:
            raise ValueError(f'The bundle {path.name} is of {ext_id}, which is not a given downloadable folder.')
        _, manifest, digest = downloadable[ext_id]
        if header['version'] != manifest.version:
            raise ValueError(f'The bundle {path.name} has the version {header["version"]}, '
                             f'but the folder has {manifest.version}.')
        if reading.folder_digest(header['files'], ext_id) != digest:
            raise ValueError(f'The bundle {path.name} was not built from the folder {ext_id} as it is now.')
        platforms = built.setdefault(ext_id, {})
        if platform in platforms:
            raise ValueError(f'Two bundles of {ext_id} are for the platform {platform}.')
        platforms[platform] = {'platform': platform, 'url': f'{base_url.rstrip("/")}/{path.name}',
                               'sha256': reading.checksum(path), 'size': path.stat().st_size}
    extensions = []
    for ext_id, (_, manifest, digest) in sorted(downloadable.items()):
        if ext_id not in built:
            raise ValueError(f'The downloadable extension {ext_id} has no bundle.')
        extensions.append({
            'id': manifest.id, 'version': manifest.version, 'name': manifest.name, 'summary': manifest.summary,
            'requires_qorqbot': manifest.requires_qorqbot, 'platforms': list(manifest.platforms),
            'setup_kind': manifest.setup_kind, 'requires_extensions': list(manifest.requires_extensions),
            'folder_sha256': digest, 'bundles': [bundle for _, bundle in sorted(built[ext_id].items())]})
    value = {'format': extension_index.FORMAT, 'app_version': app_version, 'extensions': extensions}
    extension_index.parse(value)
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', nargs='+', type=Path)
    parser.add_argument('--bundle', action='append', type=Path, default=[])
    parser.add_argument('--app-version', required=True)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args(argv)
    value = build_index(options.folder, options.bundle, options.app_version, options.base_url)
    with options.output.open('x') as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + '\n')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f'Extension index: {error}', file=sys.stderr)
        raise SystemExit(1)
