#!/usr/bin/env python3
"""Build a local, checksummed optional connector archive from verified wheels.

``build-folder`` builds a format 2 bundle of one downloadable extension folder instead (see
``qorqut/bootstrap/extension_bundle.py``). It needs the app on the import path, as the checker does.
"""
import argparse
import functools
import gzip
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import zipfile


def _tool(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract = _tool('native_extension')


@functools.cache
def _names():
    return _tool('extension_names')


def _encode(value):
    return json.dumps(value, indent=2, sort_keys=True).encode() + b'\n'


def _write(output, members):
    """A new tar.gz that holds no file name or time of its own; members are (name, bytes or Path, mode)."""
    with Path(output).open('xb') as stream, \
            gzip.GzipFile(fileobj=stream, mode='wb', filename='', mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode='w') as archive:
        for name, source, mode in members:
            held = isinstance(source, bytes)
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(source) if held else source.stat().st_size, mode, 0
            with io.BytesIO(source) if held else source.open('rb') as body:
                archive.addfile(info, body)


def _require_distinct(inspected, wheels):
    if len({item['name'] for item in inspected}) != len(inspected) or len({path.name for path in wheels}) != len(wheels):
        raise ValueError('Duplicate wheel distribution or filename')


def _connector(extension_id, wheels, output):
    if extension_id not in contract.FACTORIES:
        raise ValueError('Unsupported connector')
    inspected = [contract.inspect_wheel(path) for path in wheels]
    _require_distinct(inspected, wheels)
    primary = next((item for item in inspected if item['name'] == 'qorqut-' + extension_id), None)
    if primary is None:
        raise ValueError('Missing primary connector wheel')
    contract.inspect_resources(next(path for path in wheels if path.name == primary['filename']), extension_id)
    ordered = sorted(wheels)
    value = contract.manifest({
        'format': 1, 'id': extension_id, 'version': primary['version'], 'factory': contract.FACTORIES[extension_id],
        'wheels': [{'filename': path.name, 'sha256': contract.checksum(path)} for path in ordered]})
    _write(output, [('EXTENSION.json', _encode(value), 0o644),
                    *(('wheels/' + path.name, path, 0o644) for path in ordered)])
    digest = contract.checksum(output)
    contract.inspect_bundle(output, digest)
    return {'path': str(output), 'sha256': digest, 'extension': value}


def build(extension_id, wheels, output):
    """A connector archive of the wheels, each cut to its runtime files by the core package's filter."""
    core = _tool('native_build')
    for path in wheels:
        contract.inspect_wheel(path)
    selected, provenance = [], []
    with tempfile.TemporaryDirectory(prefix='.extension-build-', dir=Path(output).absolute().parent) as temporary:
        for path in wheels:
            with zipfile.ZipFile(path) as archive:
                unwanted = any(set(Path(name).parts) & core.DEV or Path(name).suffix in {'.pyc', '.pyo'}
                               for name in archive.namelist())
            if unwanted:
                target = Path(temporary, path.name)
                record = core.strip_wheel(path, target)
                original, runtime, removed = record['original_sha256'], record['runtime_sha256'], len(record['removed'])
            else:
                target, original, removed = path, contract.checksum(path), 0
                runtime = original
            selected.append(target)
            provenance.append({'filename': path.name, 'original_sha256': original, 'runtime_sha256': runtime,
                               'removed_files': removed})
        result = _connector(extension_id, selected, output)
    return result | {'source_wheels': provenance}


def folder_files(folder):
    from qorqut.bootstrap import extension_bundle as reading
    return reading.folder_files(folder, _tool('runtime_source').development_metadata)


def _constraints(folder):
    """{name: version} of code/constraints.txt, which takes exact pins only; None without the file."""
    path = Path(folder) / 'code/constraints.txt'
    if not path.is_file():
        return None
    pins = {}
    for line in filter(None, (raw.split('#', 1)[0].strip() for raw in path.read_text().splitlines())):
        name, separator, version = (part.strip() for part in line.partition('=='))
        if not (name and separator and version):
            raise ValueError(f'code/constraints.txt has the line {line!r}, which is not name==version.')
        pins[contract.canonical_name(name)] = version
    return pins


def _refuse(found, problem='The extension folder breaks the contract: '):
    if found:
        raise ValueError(problem + ' '.join(found))


def build_folder(folder, platform, output, wheels=()):
    """One reproducible format 2 bundle of an extension folder: the same folder and wheels give the same bytes.

    A file executable in the folder is stored as 0o755, every other file as 0o644, with no time or owner.

    The folder must pass the checker, with its code part loaded (``--load``). Its ``tests`` parts are left out.
    ``wheels`` are the code's third-party dependency wheels, each pinned in ``code/constraints.txt``; they go to
    ``<id>/deps/``. A wheel must be built for ``platform``, by the platform tag in its file name, or for any platform.
    """
    from qorqut.bootstrap import extension_bundle as reading, extension_deps
    from qorqut.extension_contract import check_folder, load_findings, load_manifest

    folder = Path(folder).absolute()
    _refuse(check_folder(folder))
    manifest = load_manifest(folder)
    if (folder / reading.DEPS).exists():
        raise ValueError(f'The extension folder has a {reading.DEPS}/ folder; '
                         'the dependency wheels are given to the builder.')
    files = folder_files(folder)
    wheels = sorted(map(Path, wheels))
    carried = {f'{manifest.id}/{reading.DEPS}/{path.name}': path for path in wheels}
    if wheels:
        pins = _constraints(folder)
        if pins is None:
            raise ValueError('Dependency wheels need code/constraints.txt with their pins.')
        inspected = [reading.inspect_wheel(path) for path in wheels]
        _require_distinct(inspected, wheels)
        for item in inspected:
            if pins.get(item['name']) != item['version']:
                raise ValueError(f'The wheel {item["filename"]} is not pinned in code/constraints.txt.')
        files.update((name, reading.checksum(path)) for name, path in carried.items())
    try:
        problem = extension_deps.judge(wheels, extension_deps.code_requirements(folder), platform=platform,
                                       platforms=manifest.platforms)
    except extension_deps.DepsError as error:
        problem = str(error)
    if problem:
        raise ValueError(problem)
    specific = any(reading.platform_specific(path.name) for path in wheels)
    if platform == 'any':
        if specific:
            raise ValueError('A wheel is built for one platform, so the bundle needs that platform, not any.')
    elif not specific:
        raise ValueError('No wheel is built for one platform, so the bundle is for any platform.')
    else:
        for path in wheels:
            if not extension_deps.built_for(path.name, platform):
                raise ValueError(f'The wheel {path.name} is built for another platform than {platform}.')
    # The code part is loaded as a start loads it, with the wheels unpacked where a start has deps/site/.
    with tempfile.TemporaryDirectory() as unpacked:
        sites = []
        if wheels:
            site = Path(unpacked, reading.DEPS, extension_deps.SITE)
            site.parent.mkdir()
            try:
                extension_deps.unpack(wheels, site)
            except extension_deps.DepsError as error:
                raise ValueError(str(error)) from None
            sites.append(site)
        found = load_findings(folder, names=_names(), sites=sites)
    _refuse(found)
    header = {'format': reading.FORMAT, 'id': manifest.id, 'version': manifest.version, 'platform': platform,
              'files': files}
    reading.bundle_header(header)
    members = [(reading.HEADER, _encode(header), 0o644)]
    for name in sorted(files):
        source = carried.get(name) or folder.parent / name
        executable = name not in carried and source.stat().st_mode & reading.EXECUTABLE
        members.append((name, source, 0o755 if executable else 0o644))
    _write(output, members)
    found = reading.check_bundle(output)
    if found:
        Path(output).unlink()
        _refuse(found, 'The built bundle does not pass its check: ')
    return {'path': str(output), 'sha256': contract.checksum(output), 'bundle': header}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['build-folder']:
        parser = argparse.ArgumentParser(prog='extension_bundle.py build-folder', description=build_folder.__doc__)
        parser.add_argument('folder', type=Path)
        parser.add_argument('--platform', required=True)
        parser.add_argument('--wheel', action='append', type=Path, default=[])
        parser.add_argument('--output', type=Path, required=True)
        options = parser.parse_args(argv[1:])
        result = build_folder(options.folder, options.platform, options.output, options.wheel)
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--id', choices=sorted(contract.FACTORIES), required=True)
        parser.add_argument('--wheel', action='append', type=Path, required=True)
        parser.add_argument('--output', type=Path, required=True)
        options = parser.parse_args(argv)
        result = build(options.id, options.wheel, options.output)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
