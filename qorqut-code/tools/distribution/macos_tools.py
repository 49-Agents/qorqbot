#!/usr/bin/env python3
"""Build the programs the Mac download carries, so a Mac needs nothing installed first.

Build tooling only; runs on macOS with Apple's command line tools, for the chip
it runs on. Output:

    OUT/python/     self-contained CPython 3.12 (python-build-standalone), unchanged
    OUT/native/     bin/git, libexec/git-core/, share/git-core/, licenses/
    OUT/TOOLS.json  versions, sources and SHA-256 of everything that was fetched

Every source is pinned by SHA-256. Nothing from Homebrew, MacPorts or Fink is
used: the build PATH holds only macOS's own folders, and the result is refused
if a program links against a library outside macOS or the output itself.

    python3 tools/distribution/macos_tools.py --output /abs/tools --work /abs/work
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
import tarfile
import urllib.request

DEPLOYMENT_TARGET = '14.0'
BUILD_PATH = '/usr/bin:/bin:/usr/sbin:/sbin'
PYTHON_VERSION = '3.12.16'
PYTHON_BUILD = '20261110'
_PYTHON = f'{PYTHON_VERSION}+{PYTHON_BUILD}'
SOURCES = {
    f'python-{chip}': {
        'version': _PYTHON, 'license': 'PSF-2.0',
        'url': f'https://github.com/astral-sh/python-build-standalone/releases/download/{PYTHON_BUILD}/'
               f'cpython-{_PYTHON}-{arch}-apple-darwin-install_only_stripped.tar.gz',
        'sha256': checksum}
    for chip, arch, checksum in (
        ('arm64', 'aarch64', '2f11b8aa3726bdbd87dd9eb76568412faddf4f47e26913fa45d6a2e424972acd'),
        ('x86_64', 'x86_64', 'b78a4c479f1964ec484880bee567568266f68da102269fb93a05fe8716b45f91'))}
SOURCES['git'] = {'version': '2.56.1', 'license': 'GPL-2.0-only', 'license_file': 'COPYING',
                  'url': 'https://github.com/git/git/archive/refs/tags/v2.56.1.tar.gz',
                  'sha256': '7352791502f1b9745e7414e15e4ae9b7bb4773428b9a1b4f7beb3fdd1073aba4'}
# Servers, mail and other version-control bridges of git that Qorqbot and its agents never call.
GIT_UNUSED = (
    'bin/git-cvsserver', 'bin/git-shell', 'bin/scalar',
    *('libexec/git-core/' + name for name in ('git-cvsserver', 'git-shell', 'scalar', 'git-daemon', 'git-http-backend',
                                             'git-imap-send', 'git-instaweb')),
    *('share/' + name for name in ('bash-completion', 'git-gui', 'gitk', 'gitweb', 'locale', 'perl5', 'man')))
SYSTEM_LIBRARY_ROOTS = ('/usr/lib/', '/System/Library/')


def machine():
    name = platform.machine().lower()
    for chip, aliases in (('arm64', ('arm64', 'aarch64')), ('x86_64', ('x86_64', 'amd64'))):
        if name in aliases:
            return chip
    raise RuntimeError('Unsupported Mac chip: ' + name)


def require_self_contained(binary, allowed=()):
    listing = subprocess.run(['/usr/bin/otool', '-L', str(binary)], capture_output=True, text=True, check=True).stdout
    for line in listing.splitlines()[1:]:
        library = line.split(' (', 1)[0].strip()
        if library and not library.startswith(SYSTEM_LIBRARY_ROOTS) and library not in allowed:
            raise RuntimeError(f'{binary.name} links against {library}, which a clean Mac does not have')


def _sha256(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _fetch(name, downloads):
    """The pinned source in downloads; a verified earlier download is reused."""
    url, expected = SOURCES[name]['url'], SOURCES[name]['sha256']
    target = downloads / f'{name}-{url.rsplit("/", 1)[1]}'
    if target.is_file() and _sha256(target) == expected:
        return target
    partial = target.with_name(target.name + '.part')
    with urllib.request.urlopen(url, timeout=120) as response, partial.open('wb') as sink:
        shutil.copyfileobj(response, sink)
    if _sha256(partial) != expected:
        partial.unlink()
        raise RuntimeError('Checksum mismatch for ' + url)
    return partial.replace(target)


def _extract(package, target, top, problem, rule):
    if any(member.name != top and not member.name.startswith(top + '/') for member in package.getmembers()):
        raise RuntimeError(problem)
    package.extractall(target, filter=rule)


def _build(output, work, jobs):
    chip = machine()
    downloads, sources, logs = work / 'downloads', work / 'src', work / 'logs'
    downloads.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(sources, ignore_errors=True)
    environment = {'PATH': BUILD_PATH, 'HOME': str(work), 'LANG': 'C', 'MACOSX_DEPLOYMENT_TARGET': DEPLOYMENT_TARGET}

    # The archive's one top-level folder is dropped, so the git sources lie in src/git.
    archive, source = _fetch('git', downloads), sources / 'git'
    source.mkdir(parents=True)
    with tarfile.open(archive) as package:
        top = package.getmembers()[0].name.split('/', 1)[0]
        _extract(package, source, top, 'Unexpected archive layout: ' + archive.name, 'data')
    for item in (source / top).iterdir():
        item.rename(source / item.name)
    (source / top).rmdir()

    def make(*arguments):
        command = ['/usr/bin/make', *arguments]
        log = logs / 'git.log'
        with log.open('ab') as sink:
            done = subprocess.run(command, cwd=source, env=environment, stdout=sink, stderr=subprocess.STDOUT)
        if done.returncode:
            tail = log.read_text(errors='replace').splitlines()[-25:]
            raise RuntimeError('\n'.join(['Build step failed: ' + ' '.join(command[:3]), *tail]))

    # https goes through macOS's libcurl; RUNTIME_PREFIX lets git find its helpers wherever the folder sits.
    options = [*(f'NO_{part}=1' for part in ('DARWIN_PORTS', 'FINK', 'RUST', 'EXPAT', 'GETTEXT', 'PERL', 'PYTHON',
                                              'TCLTK', 'OPENSSL', 'INSTALL_HARDLINKS')),
               'INSTALL_SYMLINKS=1', 'RUNTIME_PREFIX=YesPlease', 'prefix=/usr/local']
    make('-j' + str(jobs), *options)
    stage = work / 'git-stage'
    shutil.rmtree(stage, ignore_errors=True)
    make(*options, 'DESTDIR=' + str(stage), 'install')

    native = output / 'native'
    (native / 'bin').mkdir(parents=True)
    installed = stage / 'usr/local'
    for unused in (installed / name for name in GIT_UNUSED):
        if unused.is_dir() and not unused.is_symlink():
            shutil.rmtree(unused)
        else:
            unused.unlink(missing_ok=True)
    for name in ('bin', 'libexec', 'share'):
        shutil.copytree(installed / name, native / name, symlinks=True, dirs_exist_ok=True)
    licenses = native / 'licenses'
    licenses.mkdir()
    shutil.copy2(source / SOURCES['git']['license_file'], licenses / 'git.txt')

    with tarfile.open(_fetch('python-' + chip, downloads)) as package:
        _extract(package, output, 'python', 'Unexpected Python archive layout', 'tar')
    python = output / 'python/bin/python3.12'
    if not python.is_file():
        raise RuntimeError('The Python archive has no bin/python3.12')
    shutil.copy2(output / 'python/lib/python3.12/LICENSE.txt', licenses / 'python.txt')

    git = native / 'bin/git'
    for binary in (git, native / 'libexec/git-core/git-remote-http', python):
        require_self_contained(binary)
    clean = {'PATH': '/usr/bin:/bin', 'HOME': str(work), 'LANG': 'C'}
    versions = {
        label: subprocess.run(command, env=clean, capture_output=True, text=True, check=True).stdout.strip()
        for label, command in (
            ('git', [str(git), '--version']),
            ('python', [str(python), '-I', '-c', 'import sys, ssl, sqlite3; print(sys.version.split()[0])']))}
    if SOURCES['git']['version'] not in versions['git'] or versions['python'] != PYTHON_VERSION:
        raise RuntimeError('A built program reports an unexpected version: ' + json.dumps(versions))
    used = {name: {key: SOURCES[name][key] for key in ('version', 'license', 'url', 'sha256')}
            for name in ('git', 'python-' + chip)}
    (output / 'TOOLS.json').write_text(json.dumps(
        {'format': 1, 'chip': chip, 'deployment_target': DEPLOYMENT_TARGET, 'reported_versions': versions,
         'sources': used}, indent=2) + '\n')
    return versions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.partition('\n\n')[0])
    parser.add_argument('--output', type=Path, required=True, help='new directory for the built tools')
    parser.add_argument('--work', type=Path, required=True, help='directory for downloads, sources and logs (reused)')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 2)
    options = parser.parse_args(argv)
    if sys.platform != 'darwin':
        parser.error('Build the Mac tools on macOS')
    output, work = options.output.resolve(), options.work.resolve()
    if output.exists():
        parser.error('Output must be a new directory')
    if output.is_relative_to(work) or work.is_relative_to(output):
        parser.error('Output and work directories must be separate')
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True)
    versions = _build(output, work, options.jobs)
    print(json.dumps({'output': str(output), 'chip': machine(), 'versions': versions}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.CalledProcessError) as error:
        print(f'macos_tools: {error}', file=sys.stderr)
        raise SystemExit(1)
