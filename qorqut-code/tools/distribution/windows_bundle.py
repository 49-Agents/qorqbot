#!/usr/bin/env python3
"""Make a WSL2 handoff ZIP around an unchanged, checksum-selected Linux archive."""
import argparse
import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile
import zipfile

import guides


def add_edge(package, runtime_tar, playwright, helper_source):
    root = 'qorqbot/runtime/src/qorqut-code/app/tools/edge/'
    def source(name):
        return runtime_tar.extractfile(root + name).read()
    version = json.loads(source('package.json'))['dependencies']['playwright-core']
    lock = source('pnpm-lock.yaml').decode()
    match = re.search(r'^  playwright-core@' + re.escape(version) + r':\s*\n    resolution: \{integrity: sha512-([^}]+)\}', lock, re.M)
    with open(playwright, 'rb') as stream:
        digest = base64.b64encode(hashlib.file_digest(stream, 'sha512').digest()).decode()
    if not match or match[1] != digest:
        raise ValueError("Windows Playwright archive differs from the Edge companion's lockfile")
    for name in ('companion.cjs', 'package.json'):
        package.writestr('edge/' + name, source(name), compress_type=zipfile.ZIP_DEFLATED)
    launcher = Path(__file__).with_name('windows_edge')
    for name in ('Start-Edge.cmd', 'start.cjs', 'configure.py'):
        data = (launcher / name).read_bytes()
        if name.endswith('.cmd'):
            data = data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
        package.writestr(name if name.endswith('.cmd') else 'edge/' + name, data)
    with tarfile.open(playwright) as npm:
        for member in npm:
            if member.isdir():
                continue
            path = PurePosixPath(member.name)
            if not member.isfile() or path.parts[:1] != ('package',) or '..' in path.parts or '\\' in member.name:
                raise ValueError('Unexpected Playwright archive member')
            package.writestr('edge/node_modules/playwright-core/' + str(path.relative_to('package')),
                             npm.extractfile(member).read(), compress_type=zipfile.ZIP_DEFLATED)
    package.write(helper_source, 'sources/' + Path(helper_source).name)
    return {'playwright_core': version, 'node_required': 'Windows Node.js 22+', 'launcher': 'Start-Edge.cmd'}


def build(archive, expected, output, playwright=None, helper_source=None):
    archive, output = Path(archive).resolve(), Path(output).resolve()
    actual = hashlib.file_digest(archive.open('rb'), 'sha256').hexdigest()
    if actual != expected.lower():
        raise ValueError('Linux archive checksum mismatch')
    if output.exists():
        raise ValueError('Output must be a new ZIP path')
    with tarfile.open(archive) as tar:
        payload = json.load(tar.extractfile('qorqbot/runtime/PAYLOAD.json'))
    if payload.get('platform', 'ubuntu24-x86_64') != 'ubuntu24-x86_64':
        raise ValueError('WSL2 x64 needs the Ubuntu x86_64 archive')
    if bool(playwright) != bool(helper_source):
        raise ValueError('The Edge package requires both Playwright and the bundled WhatsApp helper source')
    guide_name = 'WINDOWS-EDGE.md' if playwright else 'WINDOWS.md'
    record = {'format': 1, 'platform': 'Windows 11 x64 + user-installed WSL2 Ubuntu 24.04',
              'linux_archive': archive.name, 'linux_sha256': actual, 'version': payload['version'],
              'windows_host_tested': False, 'installs_wsl': False, 'bundles_vm_image': False}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('xb') as stream:
        try:
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED) as package:
                if playwright:
                    with tarfile.open(archive) as tar:
                        record['edge'] = add_edge(package, tar, playwright, helper_source)
                package.write(archive, archive.name)
                package.writestr('README.txt', guides.package_guide(guide_name, 'BACKUP-AND-RESTORE.txt, beside this file').replace(
                    'qorqbot-VERSION-ubuntu24-x86_64.tar.gz', archive.name).replace('Qorqbot VERSION', 'Qorqbot ' + payload['version']))
                package.writestr('BACKUP-AND-RESTORE.txt', guides.backup_guide())
                package.writestr('SHA256SUMS', actual + '  ' + archive.name + '\n')
                package.writestr('PACKAGE.json', json.dumps(record, indent=2) + '\n')
        except BaseException:
            stream.close()
            output.unlink(missing_ok=True)
            raise
    return {**record, 'zip': output.name, 'zip_sha256': hashlib.file_digest(output.open('rb'), 'sha256').hexdigest()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--linux-archive', type=Path, required=True)
    p.add_argument('--sha256', required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--edge-playwright', type=Path, help='Pinned playwright-core npm tarball for the Windows Edge companion')
    p.add_argument('--whatsapp-source', type=Path, help='Corresponding source TAR.GZ of the bundled Linux helper')
    args = p.parse_args()
    print(json.dumps(build(args.linux_archive, args.sha256, args.output, args.edge_playwright, args.whatsapp_source), indent=2))


if __name__ == '__main__':
    main()
