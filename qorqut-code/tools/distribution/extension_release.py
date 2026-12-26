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

WHEELS = 'The wheels folder holds {}, which is neither a wheel nor a folder named after a bundle platform.'


@functools.cache
def _tool(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wheels(folder):
    """({path: inspection} of the wheels for every platform, {platform: {path: inspection}})."""
    from qorqut.bootstrap import extension_bundle as reading

    folder = Path(folder)

    def inspected(paths):
        found = {}
        for path in paths:
            if path.is_symlink() or not path.is_file() or path.suffix != '.whl':
                raise ValueError(WHEELS.format(path.relative_to(folder).as_posix()))
            try:
                found[path] = reading.inspect_wheel(path)
            except (ValueError, zipfile.BadZipFile) as error:
                raise ValueError(str(error)) from None
        return found

    everywhere, platforms = {}, {}
    for path in sorted(folder.iterdir()):
        if (path.name != 'any' and not path.is_symlink() and path.is_dir()
                and reading.BUNDLE_PLATFORM.fullmatch(path.name)):
            platforms[path.name] = inspected(sorted(path.iterdir()))
        else:
            everywhere |= inspected([path])
    return everywhere, platforms


def _pinned(inspections, pins):
    return [path for path, wheel in inspections.items() if pins.get(wheel['name']) == wheel['version']]


def _new_json(path, value):
    with path.open('x') as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + '\n')


def _release(folders, wheels, app_version, base_url, output):
    from qorqut.bootstrap import extension_bundle as reading
    from qorqut.extension_contract import load_manifest
    from qorqut.extension_index import INDEX_FILE

    folders = [Path(folder) for folder in folders]
    everywhere, platforms = _wheels(wheels) if wheels is not None else ({}, {})
    builder, indexer = _tool('extension_bundle'), _tool('extension_index')
    # Before any bundle is built, the folders alone are refused as the index builder refuses them.
    released = {ext_id: found[:2] for ext_id, found in indexer.downloadable_folders(folders).items()}
    for folder in folders:
        manifest = load_manifest(folder)
        if manifest.delivery == 'built-in':
            if manifest.id in released:
                raise ValueError(f'Two folders have the id {manifest.id}.')
            released[manifest.id] = folder, manifest
    names, bundles, builtin = {}, [], []
    for _, (folder, manifest) in sorted(released.items()):
        # As in the builder, constraints are read only when there are wheels to give.
        pins = (builder._constraints(folder) or {}) if everywhere or platforms else {}
        common = _pinned(everywhere, pins)
        selected = {platform: [*common, *own] for platform, found in sorted(platforms.items())
                    if (own := _pinned(found, pins))} or {'any': common}
        for platform, files in selected.items():
            target = output / f'{manifest.id}-{manifest.version}-{platform}.tar.gz'
            builder.build_folder(folder, platform, target, files)
            names[manifest.id, platform] = target.name
            if manifest.delivery == 'downloadable':
                bundles.append(target)
                continue
            builtin.append({'id': manifest.id, 'version': manifest.version, 'platform': platform, 'file': target.name,
                            'sha256': reading.checksum(target), 'size': target.stat().st_size,
                            'requires': {'qorqbot': manifest.requires_qorqbot,
                                         'extensions': list(manifest.requires_extensions)}})
    value = indexer.build_index(folders, bundles, app_version, base_url)
    index = output / INDEX_FILE
    _new_json(index, value)
    if builtin:
        _new_json(output / 'builtin-bundles.json', {'format': 1, 'app_version': app_version, 'bundles': builtin})

    extensions = [{'id': entry['id'], 'version': entry['version'], 'bundles': [
        {'platform': bundle['platform'], 'file': names[entry['id'], bundle['platform']], 'sha256': bundle['sha256'],
         'size': bundle['size']} for bundle in entry['bundles']]} for entry in value['extensions']]
    grouped = {}
    for item in builtin:
        group = grouped.setdefault(item['id'], {'id': item['id'], 'version': item['version'], 'bundles': []})
        group['bundles'].append({key: item[key] for key in ('platform', 'file', 'sha256', 'size')})
    return {'index': str(index), 'app_version': app_version, 'base_url': base_url,
            'extensions': extensions, 'builtin': list(grouped.values())}


def build_release(folders, wheels, app_version, base_url, output):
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
    options = parser.parse_args(argv)
    summary = build_release(options.folder, options.wheels, options.app_version, options.base_url, options.output)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f'Extension release: {error}', file=sys.stderr)
        raise SystemExit(1)
