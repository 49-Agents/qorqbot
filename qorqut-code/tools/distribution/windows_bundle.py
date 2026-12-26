#!/usr/bin/env python3
"""Make a WSL2 handoff ZIP around an unchanged, checksum-selected Linux archive."""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile
import zipfile

import guides


def _sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def build(archive, expected, output):
    archive, output = Path(archive).resolve(), Path(output).resolve()
    digest = _sha256(archive)
    if digest != expected.lower():
        raise ValueError('Linux archive checksum mismatch')
    if output.exists():
        raise ValueError('Output must be a new ZIP path')
    with tarfile.open(archive) as package:
        payload = json.load(package.extractfile('qorqbot/runtime/PAYLOAD.json'))
    if payload.get('platform', 'ubuntu24-x86_64') != 'ubuntu24-x86_64':
        raise ValueError('WSL2 x64 needs the Ubuntu x86_64 archive')
    record = {'format': 1, 'platform': 'Windows 11 x64 + user-installed WSL2 Ubuntu 24.04',
              'linux_archive': archive.name, 'linux_sha256': digest, 'version': payload['version'],
              'windows_host_tested': False, 'installs_wsl': False, 'bundles_vm_image': False}
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_STORED) as bundle:
        bundle.write(archive, archive.name)
        readme = guides.package_guide('WINDOWS.md', 'BACKUP-AND-RESTORE.txt, beside this file')
        for name, text in (
                ('README.txt', readme.replace('qorqbot-VERSION-ubuntu24-x86_64.tar.gz', archive.name)),
                ('BACKUP-AND-RESTORE.txt', guides.backup_guide()),
                ('SHA256SUMS', f'{digest}  {archive.name}\n'),
                ('PACKAGE.json', json.dumps(record, indent=2) + '\n')):
            bundle.writestr(name, text)
    return record | {'zip': output.name, 'zip_sha256': _sha256(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag, kind in (('--linux-archive', Path), ('--sha256', None), ('--output', Path)):
        parser.add_argument(flag, type=kind, required=True)
    options = parser.parse_args()
    print(json.dumps(build(options.linux_archive, options.sha256, options.output), indent=2))


if __name__ == '__main__':
    main()
