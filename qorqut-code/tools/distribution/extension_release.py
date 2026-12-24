#!/usr/bin/env python3
"""Write the files of one release from the given extension folders: their bundles and the index that lists them.

Writes into ``--output``, a folder that must not exist yet, and nowhere else:

```
<id>-<version>-<platform>.tar.gz   one format 2 bundle per extension and platform
extensions-index.json              the index of downloadables, as ``extension_index.py`` writes it
builtin-bundles.json               the built-in bundles, when any were given
```

``--wheels`` names a folder holding the dependency wheels of those extensions:

```
<wheels>/<file>.whl              a wheel for every platform
<wheels>/<platform>/<file>.whl   a wheel built for one bundle platform, such as linux-x86_64 or mac-arm64
```

A wheel in a platform folder must be built for that platform or for any.

A wheel belongs to the extension whose ``code/constraints.txt`` pins its distribution at its version; a wheel that no
given extension pins is left out of every bundle. An extension with a wheel in a platform folder gets one bundle for each
such platform, holding that platform's wheels and the wheels for every platform, and no bundle for any platform; every
other extension gets one bundle for any platform. The same folders, wheels, app version and address give the same bytes
for every file written.

Needs the app on the import path, as the two tools beside it do.
"""
import argparse
import functools
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import zipfile

# Said of anything a wheels folder holds that is neither a wheel for every platform nor a folder named after one.
WHEELS = 'The wheels folder holds {}, which is neither a wheel nor a folder named after a bundle platform.'


def _tool(name):
    spec = importlib.util.spec_from_file_location(f'extension_release_{name}', Path(__file__).with_name(f'{name}.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def _builder():
    """The bundle builder beside this tool (``extension_bundle.py``)."""
    return _tool('extension_bundle')


@functools.cache
def _indexer():
    """The index builder beside this tool (``extension_index.py``)."""
    return _tool('extension_index')


def _wheels(folder):
    """``({path: inspection} of the wheels for every platform, {platform: {path: inspection}})`` of a wheels folder.

    A ``.whl`` directly inside the folder is a wheel for every platform; a sub-folder named after a bundle platform
    other than ``any`` holds, directly inside it, the wheels built for that platform. ``ValueError``, with
    ``inspect_wheel``'s sentence for a wheel it refuses, for anything else in the folder.
    """
    from qorqut.bootstrap import extension_bundle as reading

    folder = Path(folder)

    def inspection(path, name):
        if path.is_symlink() or not path.is_file() or path.suffix != '.whl':
            raise ValueError(WHEELS.format(name))
        try:
            return reading.inspect_wheel(path)
        except (ValueError, zipfile.BadZipFile, UnicodeDecodeError) as error:
            raise ValueError(str(error)) from None

    everywhere, platforms = {}, {}
    for path in sorted(folder.iterdir()):
        if (not path.is_symlink() and path.is_dir() and path.name != 'any'
                and reading.BUNDLE_PLATFORM.fullmatch(path.name)):
            platforms[path.name] = {inside: inspection(inside, inside.relative_to(folder).as_posix())
                                    for inside in sorted(path.iterdir())}
        else:
            everywhere[path] = inspection(path, path.relative_to(folder).as_posix())
    return everywhere, platforms


def _pins(folder):
    """The pins of an extension's ``code/constraints.txt``: the one reader is ``extension_bundle._constraints``."""
    return _builder()._constraints(folder) or {}


def _belongs(inspection, pins):
    """Whether a wheel is one extension's, as ``build_folder`` compares a pin with a wheel."""
    return pins.get(inspection['name']) == inspection['version']


def _summary(value, names, app_version, base_url, index, builtin):
    """The summary of what was written, with extensions and built-ins in id order."""
    extensions = []
    for entry in value['extensions']:
        bundles = [{'platform': bundle['platform'], 'file': names[(entry['id'], bundle['platform'])],
                    'sha256': bundle['sha256'], 'size': bundle['size']} for bundle in entry['bundles']]
        extensions.append({'id': entry['id'], 'version': entry['version'], 'bundles': bundles})
    grouped = {}
    for item in builtin:
        extension = grouped.setdefault(item['id'], {'id': item['id'], 'version': item['version'], 'bundles': []})
        extension['bundles'].append({key: item[key] for key in ('platform', 'file', 'sha256', 'size')})
    return {'index': str(index), 'app_version': app_version, 'base_url': base_url,
            'extensions': extensions, 'builtin': list(grouped.values())}


def _release(folders, wheels, app_version, base_url, output):
    """The files of the release in the new folder ``output``; the summary of them. Called by ``build_release``."""
    from qorqut.bootstrap import extension_bundle as reading
    from qorqut.extension_contract import load_manifest
    from qorqut.extension_index import INDEX_FILE

    folders = [Path(folder) for folder in folders]
    everywhere, platforms = _wheels(wheels) if wheels is not None else ({}, {})
    # Before any bundle is built, the folders alone are refused as the index builder refuses them.
    downloadable = _indexer().downloadable_folders(folders)
    all_folders = {ext_id: (folder, manifest) for ext_id, (folder, manifest, _) in downloadable.items()}
    for folder in folders:
        manifest = load_manifest(folder)
        if manifest.delivery == 'built-in':
            if manifest.id in all_folders:
                raise ValueError(f'Two folders have the id {manifest.id}.')
            all_folders[manifest.id] = (folder, manifest)
    names, bundles, builtin = {}, [], []
    for extension_id in sorted(all_folders):
        folder, manifest = all_folders[extension_id]
        # A constraints file is read only when there are wheels to give, as the builder reads it only when it gets some.
        pins = _pins(folder) if everywhere or platforms else {}
        common = [path for path in everywhere if _belongs(everywhere[path], pins)]
        held = {platform: [path for path in paths if _belongs(paths[path], pins)]
                for platform, paths in platforms.items()}
        selected = [(platform, [*common, *held[platform]]) for platform in sorted(held) if held[platform]]
        if not selected:
            selected = [('any', common)]
        for platform, wheel_files in selected:
            target = output / f'{manifest.id}-{manifest.version}-{platform}.tar.gz'
            _builder().build_folder(folder, platform, target, wheel_files)
            if manifest.delivery == 'downloadable':
                bundles.append(target)
            else:
                builtin.append({'id': manifest.id, 'version': manifest.version, 'platform': platform,
                                'file': target.name, 'sha256': reading.checksum(target), 'size': target.stat().st_size,
                                'requires': {'qorqbot': manifest.requires_qorqbot,
                                             'extensions': list(manifest.requires_extensions)}})
            names[(manifest.id, platform)] = target.name
    value = _indexer().build_index(folders, bundles, app_version, base_url)
    index = output / INDEX_FILE
    with index.open('x') as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + '\n')
    if builtin:
        with (output / 'builtin-bundles.json').open('x') as stream:
            stream.write(json.dumps({'format': 1, 'app_version': app_version, 'bundles': builtin},
                                    indent=2, sort_keys=True) + '\n')
    return _summary(value, names, app_version, base_url, index, builtin)


def build_release(folders, wheels, app_version, base_url, output):
    """Write the bundles of ``folders`` and the index that lists them into ``output``; the summary of what was written.

    ``output`` must not exist, and its parent must; ``wheels`` is a wheels folder or None. ``ValueError`` with one
    sentence when the output, the wheels folder, a folder or a wheel does not fit, and then the folder this made is
    removed again.
    """
    output = Path(output)
    if os.path.lexists(output):
        raise ValueError(f'The output folder {output} already exists.')
    if not output.parent.is_dir():
        raise ValueError(f'The folder that is to hold {output} does not exist.')
    if wheels is not None:
        wheels = Path(wheels)
        if not os.path.lexists(wheels):
            raise ValueError(f'The wheels folder {wheels} does not exist.')
        if not wheels.is_dir():
            raise ValueError(f'The wheels folder {wheels} is not a folder.')
    output.mkdir()
    try:
        return _release(folders, wheels, app_version, base_url, output)
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', nargs='+', type=Path)
    parser.add_argument('--wheels', type=Path)
    parser.add_argument('--app-version', required=True)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    summary = build_release(args.folder, args.wheels, args.app_version, args.base_url, args.output)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except ValueError as error:
        print('Extension release: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
