#!/usr/bin/env python3
"""Build the qorqut-whatsapp wheel, with its compiled helper, and the helper's corresponding-source archive.

Runs on the helper's own target, outside the source tree: Linux x86-64 in the pinned Go container, Apple silicon natively
with Go 1.27.2 and the Xcode command-line tools. Both run the helper's tests before building it. With --sign-identity
(Apple silicon only) the helper in the wheel is signed with the Developer ID certificate, a secure timestamp and the
hardened runtime, as Apple's notary requires; the corresponding-source archive records the unsigned build output.

The wheel is built from the extension folder's ``code/`` part, with the licence files its project names taken from the
folder beside it. It is not installed anywhere: ``tools/prepare-local.py --with-whatsapp`` checks it against the export
and puts its helper, build record and notices into the folder's ``code/qorqut_whatsapp/``.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tomllib

# This runs from inside a verified source export, whose snapshot a bytecode cache would change.
sys.dont_write_bytecode = True

IMAGE = 'golang@sha256:5cf287a799e6b94384bad13d16b14904c531f51ba65792237e122ce42b392f61'
GO_VERSION = "go1.27.2"
TARGETS = {'linux-x86_64': 'linux_x86_64', 'macos-arm64': 'macosx_13_0_arm64'}
# Test and development folders: never compiled into the helper, and refused inside a wheel by the source audit.
UNSHIPPED_DIRS = {'test', 'tests', '__tests__', '__snapshots__', 'test-results', 'coverage', '.git', '.github',
                  '.gitlab', '.circleci'}


def _output(command, **options):
    return subprocess.check_output(command, text=True, **options).strip()


def _copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def native_mac_environment(native):
    if sys.platform != 'darwin' or platform.machine().lower() not in {'arm64', 'aarch64'}:
        raise SystemExit('macos-arm64 requires a native Apple Silicon Mac; Linux cross-CGO builds are not supported')
    if int(platform.mac_ver()[0].split('.')[0]) < 13:
        raise SystemExit('The selected Go toolchain requires macOS 13 or newer')
    environment = dict(os.environ, GOTOOLCHAIN='local', GOCACHE=str(native / 'cache'),
                       GOMODCACHE=str(native / 'modules'), CGO_ENABLED='1', GOOS='darwin', GOARCH='arm64',
                       MACOSX_DEPLOYMENT_TARGET='13.0')
    if _output(['go', 'env', 'GOVERSION'], env=environment) != GO_VERSION:
        raise SystemExit('Install Go 1.27.2 for this reproducible helper build')
    environment['CC'] = _output(['xcrun', '--find', 'clang'])
    environment['SDKROOT'] = _output(['xcrun', '--sdk', 'macosx', '--show-sdk-path'])  # for the system headers
    for name in ('CGO_CFLAGS', 'CGO_LDFLAGS'):
        environment[name] = environment.get(name, '-O2 -g') + ' -mmacosx-version-min=13.0'  # -O2 -g is Go's default
    return environment


def sign_helper(path, identity):
    """Signs for Apple's notary, then runs the helper: macOS kills a program with a refused signature."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'tools/distribution'))
    import payload_signing
    if payload_signing.kind_of_file(path) != 'program':
        raise SystemExit('The helper is not a Mach-O program')
    payload_signing.sign_file(path, identity, 'program')
    if problems := payload_signing.problems_with(path, 'program'):
        raise SystemExit('The signed helper would be refused: ' + '; '.join(problems))
    started = subprocess.run([path], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if started.returncode < 0 or 'usage' not in started.stderr + started.stdout:
        raise SystemExit(f'The signed helper does not start (exit {started.returncode})')


def stage_project(source, stage):
    """Copies source/code to stage, plus the licence files its pyproject names, which lie in source itself."""
    shutil.copytree(source / 'code', stage, ignore=shutil.ignore_patterns('tests', '__pycache__', 'build', '*.egg-info'))
    for pattern in tomllib.loads((stage / 'pyproject.toml').read_text())['project'].get('license-files', []):
        found = sorted(path for path in source.glob(pattern) if path.is_file())
        if not found:
            raise SystemExit(f'The project names a licence file the extension folder does not have: {pattern}')
        for path in found:
            target = stage / path.relative_to(source)
            if not target.exists():
                _copy(path, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True, help='Fresh private build directory')
    parser.add_argument('--target', choices=TARGETS, default='linux-x86_64')
    parser.add_argument('--sign-identity',
                        help='Developer ID Application certificate (name or SHA-1) for the helper; macos-arm64 only')
    args = parser.parse_args()
    if args.sign_identity and args.target != 'macos-arm64':
        parser.error('--sign-identity applies to macos-arm64')
    source = Path(__file__).resolve().parents[1]
    work = args.work.resolve()  # Go reports module directories under the cache path as given; macOS /tmp is a link
    native = work / 'native'
    modules = native / 'modules'
    environment = native_mac_environment(native) if args.target == 'macos-arm64' else None
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    native.mkdir(mode=0o700, exist_ok=True)
    if environment is None:
        image, module_cache_prefix = IMAGE, '/build/modules'
        subprocess.run([
            'docker', 'run', '--rm', '--platform', 'linux/amd64', '--network', 'bridge',
            '--user', f'{os.getuid()}:{os.getgid()}',
            '-e', 'GOCACHE=/build/cache', '-e', 'GOMODCACHE=/build/modules', '-e', 'CGO_ENABLED=1',
            '-v', f'{source / "native"}:/source:ro', '-v', f'{native}:/build', '-w', '/source', IMAGE, 'sh', '-c',
            'go mod verify && go test -race ./... && '
            'go build -trimpath -buildvcs=false -o /build/whatsapp-personal . && '
            'go list -m -json all > /build/modules.json && cp /usr/local/go/LICENSE /build/GO-LICENSE',
        ], check=True)
    else:
        image, module_cache_prefix = None, str(modules)
        go = dict(cwd=source / 'native', env=environment, check=True)
        for command in (['go', 'mod', 'verify'], ['go', 'test', '-race', './...'],
                        ['go', 'build', '-trimpath', '-buildvcs=false', '-o', str(native / 'whatsapp-personal'), '.']):
            subprocess.run(command, **go)
        with (native / 'modules.json').open('w') as listing:
            subprocess.run(['go', 'list', '-m', '-json', 'all'], stdout=listing, **go)
        goroot = _output(['go', 'env', 'GOROOT'], env=environment)
        shutil.copyfile(Path(goroot) / 'LICENSE', native / 'GO-LICENSE')
    stage = work / 'stage'
    if stage.exists():
        raise SystemExit('Build stage already exists; use a new work directory')
    stage_project(source, stage)
    package = stage / 'qorqut_whatsapp'
    (package / 'bin').mkdir(exist_ok=True)
    helper = native / 'whatsapp-personal'
    shipped = package / 'bin/whatsapp-personal'
    shutil.copy2(helper, shipped)
    if args.sign_identity:
        sign_helper(shipped, args.sign_identity)
    notices = package / 'third_party'
    notices.mkdir()
    for path in modules.rglob('*'):
        if (path.is_file() and path.name.split('.')[0] in {'LICENSE', 'COPYING', 'NOTICE'}
                and not set(path.relative_to(modules).parts) & UNSHIPPED_DIRS):
            _copy(path, notices / path.relative_to(modules))
    shutil.copyfile(native / 'GO-LICENSE', notices / 'GO-LICENSE')
    from source_archive import build_source_archive, module_records
    # The raw records hold local paths, so only identities and checksums are shipped.
    shippable = {'Path', 'Version', 'Main', 'Sum', 'GoModSum', 'GoVersion'}
    records = [{key: value for key, value in record.items() if key in shippable}
               for record in module_records(native / 'modules.json')]
    (notices / 'go-modules.json').write_text(json.dumps(records, indent=2) + '\n')
    metadata = {'platform': TARGETS[args.target], 'go_version': GO_VERSION, 'go_image': image,
                'helper_sha256': _digest(shipped)}
    if args.sign_identity:
        metadata['built_helper_sha256'] = _digest(helper)  # the unsigned build, which the source archive rebuilds
    (package / 'build.json').write_text(json.dumps(metadata, indent=2) + '\n')
    (stage / 'setup.cfg').write_text(f'[bdist_wheel]\nplat_name = {TARGETS[args.target]}\n')
    subprocess.run([sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--no-cache-dir', '--wheel-dir',
                    str(work / 'dist'), str(stage)], check=True)
    archive = build_source_archive(source, native, work, image, target=args.target,
                                   module_cache_prefix=module_cache_prefix)
    print(archive, _digest(archive))
    for wheel in (work / 'dist').glob('*.whl'):
        print(wheel, _digest(wheel))


if __name__ == '__main__':
    main()
