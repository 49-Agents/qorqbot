"""Sign every program and library inside a Mac package with a Developer ID certificate.

Build tooling only; runs on macOS. Apple's notary service opens the disk image, the package tar.gz inside the
app and the wheels inside that package, and rejects the whole upload when any Mach-O file in them lacks the
Developer ID signature, a secure timestamp or (for a program) the hardened runtime. electron-builder signs only
the Electron app, so the files of the shipped Python, git and agent-browser are signed here, before the
package's checksums are recorded.
"""
import io
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import tempfile

CODESIGN = '/usr/bin/codesign'
ENTITLEMENTS = Path(__file__).resolve().parent / 'macos_app' / 'entitlements.plist'
# Skipped when signing the shipped Python: these files were signed inside their wheels.
INSTALLED_PACKAGES = 'site-packages'
MH_EXECUTE = 2
# Thin Mach-O magic numbers, by the byte order of the header that follows.
_ORDERS = {magic: order for order, magics in (('<', (b'\xcf\xfa\xed\xfe', b'\xce\xfa\xed\xfe')),
                                              ('>', (b'\xfe\xed\xfa\xcf', b'\xfe\xed\xfa\xce')))
           for magic in magics}
# Universal binaries: magic -> (bytes per architecture entry, struct format of the slice offset at byte 8).
_FAT = {b'\xca\xfe\xba\xbe': (20, '>I'), b'\xca\xfe\xba\xbf': (32, '>Q')}


def macho_kind(stream):
    """'program', 'library' or None (not Mach-O); reads from a binary stream."""
    magic = stream.read(4)
    if magic in _FAT:
        size, layout = _FAT[magic]
        # A Java class file has the same magic; its next word is a large version number.
        if not 0 < struct.unpack('>I', stream.read(4))[0] < 16:
            return None
        stream.seek(struct.unpack_from(layout, stream.read(size), 8)[0])
        magic = stream.read(4)
    header = stream.read(12) if magic in _ORDERS else b''
    if len(header) < 12:
        return None
    return 'program' if struct.unpack_from(_ORDERS[magic] + 'I', header, 8)[0] == MH_EXECUTE else 'library'


def kind_of_file(path):
    with open(path, 'rb') as stream:
        return macho_kind(stream)


def _codesign(*arguments, **options):
    return subprocess.run([CODESIGN, *arguments], capture_output=True, text=True, **options)


def sign_file(path, identity, kind):
    path = Path(path)
    mode = path.stat().st_mode
    if not mode & stat.S_IWUSR:
        path.chmod(mode | stat.S_IWUSR)
    options = ['--force', '--timestamp', '--sign', identity]
    if kind == 'program':
        options += ['--options', 'runtime']
        if re.fullmatch(r'python3(\.\d+)?', path.name):
            options += ['--entitlements', str(ENTITLEMENTS)]
    _codesign(*options, str(path), check=True)


def sign_bytes(name, data, identity):
    """The bytes after signing; anything that is not Mach-O comes back unchanged."""
    kind = macho_kind(io.BytesIO(data))
    if kind is None:
        return data
    with tempfile.TemporaryDirectory(prefix='qorqbot-sign-') as folder:
        copy = Path(folder, Path(name).name)
        copy.write_bytes(data)
        sign_file(copy, identity, kind)
        return copy.read_bytes()


def _programs(root, skip=()):
    """[(path, kind)] of the Mach-O files under root, in sorted walk order; links are not followed."""
    found = []
    for folder, directories, names in os.walk(root):
        directories[:] = sorted(set(directories) - set(skip))
        for path in (Path(folder, name) for name in sorted(names)):
            if not path.is_symlink() and path.is_file() and (kind := kind_of_file(path)):
                found.append((path, kind))
    return found


def sign_tree(root, identity, skip=()):
    signed = _programs(root, skip)
    for path, kind in signed:
        sign_file(path, identity, kind)
    return signed


def problems_with(path, kind):
    """What Apple would refuse, read back from one signed file."""
    shown = _codesign('-dvv', str(path)).stderr
    problems = [problem for wrong, problem in (
        ('Authority=Developer ID Application' not in shown, 'not signed with a Developer ID Application certificate'),
        (not re.search(r'(?m)^Timestamp=', shown), 'no secure timestamp'),
        (kind == 'program' and not re.search(r'flags=0x[0-9a-f]+\([^)]*\bruntime\b', shown), 'hardened runtime is off'))
        if wrong]
    verified = _codesign('--verify', '--strict', str(path))
    if verified.returncode:
        problems.append('signature does not verify: ' + verified.stderr.strip())
    return problems


def check_tree(root):
    return [f'{path.relative_to(root)}: {problem}'
            for path, kind in _programs(root) for problem in problems_with(path, kind)]
