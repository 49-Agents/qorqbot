"""Wrap an exact macos14-arm64 native archive in the Qorqbot desktop app and a DMG.

Build tooling only; runs on macOS with Node.js/npm. The app is an Electron shell
(``electron/``) that installs, runs and shows the local Qorqbot server in its own
window. electron-builder (pinned in ``electron/package-lock.json``) packages and
signs the app and lays out the disk image window; this script prepares its
inputs (icon, window background, the archive) and checks the result. It carries the archive unchanged in ``Contents/Resources/qorqbot-payload``;
a self-contained archive brings its own Python and git, so the app adds none.

Signing: ``--identity -`` (default) applies an ad-hoc signature. Downloaded
copies then show the Gatekeeper prompt once; users open it through System
Settings > Privacy & Security > Open Anyway. A Developer ID identity plus
``--notary-profile`` (an ``xcrun notarytool store-credentials`` profile) signs
with the hardened runtime, notarizes and staples the DMG so it opens without
that prompt (untested here).

    python3 tools/distribution/macos_app/build_dmg.py \
        --archive /abs/qorqbot-VERSION-macos14-arm64.tar.gz --output /abs/dmg-out
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ELECTRON = HERE / 'electron'
ENTITLEMENTS = HERE / 'entitlements.plist'
MARK = HERE.parents[2] / 'dashboard/css/brand/qorqbot-mark.svg'
MICROPHONE_USE = 'Qorqbot uses the microphone only when you click the microphone button to dictate a message.'
MESSAGES_USE = 'Qorqbot uses the Messages app only when you turn on iMessage, to send the messages you approve.'
_SCRIPTS = ('main.js', 'engine.js', 'placement.js', 'permissions.js', 'preload.js')
# The only source files staged into the Electron project.
ELECTRON_SOURCES = ('package.json', 'package-lock.json', *_SCRIPTS, 'ui')


def _run(*argv, **options):
    subprocess.run([str(part) for part in argv], check=True, **options)


def _tool(name, problem):
    found = shutil.which(name)
    if not found:
        raise RuntimeError(problem)
    return found


def sha256(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def archive_version(archive):
    """The version in the file name, which the payload inside must declare too."""
    named = re.match(r'^qorqbot-([0-9A-Za-z.+-]+)-macos14-arm64\.tar\.gz$', archive.name)
    if not named:
        raise ValueError('Expected a qorqbot-VERSION-macos14-arm64.tar.gz archive, got ' + archive.name)
    with tarfile.open(archive) as package:
        member = package.extractfile('qorqbot/runtime/PAYLOAD.json')
        if member is None:
            raise ValueError('Archive has no qorqbot/runtime/PAYLOAD.json')
        declared = json.load(member).get('version')
    if declared != named[1]:
        raise ValueError(f'Archive name says {named[1]} but its payload says {declared}')
    return declared


def bundle_version(version):
    """The leading dotted integers, at most three, as CFBundle versions require."""
    numeric = re.match(r'\d+(\.\d+){0,2}', version)
    if not numeric:
        raise ValueError('Version has no leading numeric part: ' + version)
    return numeric[0]


def icon_svg(mark_text):
    """The mark on a light rounded square, which stays visible on a dark Dock."""
    inner = re.sub(r'(?s)^.*?<svg[^>]*>', '', mark_text, count=1)
    inner = re.sub(r'</svg>\s*$', '', inner.strip())
    inner = re.sub(r'(?s)<title[^>]*>.*?</title>|<desc[^>]*>.*?</desc>', '', inner)
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024">'
            '<rect x="100" y="100" width="824" height="824" rx="185" fill="#f4f1ea"/>'
            f'<svg x="152" y="132" width="720" height="720" viewBox="0 0 160 160">{inner}</svg></svg>')


def _render(purpose, source, *renders):
    """Render the SVG source to each (width, height, target) PNG."""
    converter = _tool('rsvg-convert', f'rsvg-convert is required to render the {purpose}: brew install librsvg')
    for width, height, target in renders:
        _run(converter, '-w', width, '-h', height, source, '-o', target)


def builder_config(project, work, version, icns, background, payload, identity):
    """The whole electron-builder configuration; package.json has no build section."""
    numeric = bundle_version(version)
    signed = identity != '-'
    electron = json.loads((project / 'node_modules/electron/package.json').read_text())['version']
    info = {'LSArchitecturePriority': ['arm64'], 'CFBundleDisplayName': 'Qorqbot',
            'NSHumanReadableCopyright': 'Copyright 49 Agents LLC. PolyForm Noncommercial License 1.0.0.',
            'NSMicrophoneUsageDescription': MICROPHONE_USE,
            # Without this text macOS refuses iMessage sending and never asks.
            'NSAppleEventsUsageDescription': MESSAGES_USE}
    mac = {'target': [{'target': 'dmg', 'arch': ['arm64']}], 'icon': str(icns),
           'category': 'public.app-category.productivity', 'minimumSystemVersion': '14.0',
           'bundleShortVersion': numeric, 'bundleVersion': numeric,
           # electron-builder takes the certificate's name without its kind; '-' is an ad-hoc signature.
           'identity': re.sub(r'^Developer ID Application:\s*', '', identity),
           'hardenedRuntime': signed, 'gatekeeperAssess': False,
           'notarize': False,  # the disk image is notarized here, after it is signed
           'extendInfo': info}
    if signed:
        mac |= dict.fromkeys(('entitlements', 'entitlementsInherit'), str(ENTITLEMENTS))
    notices = 'THIRD-PARTY-NOTICES.md'
    dmg = {'title': 'Qorqbot', 'artifactName': f'Qorqbot-{version}-macos14-arm64.dmg', 'background': str(background),
           'window': {'width': 660, 'height': 420}, 'iconSize': 112, 'iconTextSize': 13,
           'contents': [{'x': 180, 'y': 190, 'type': 'file'},
                        {'x': 480, 'y': 190, 'type': 'link', 'path': '/Applications'}],
           'format': 'UDZO', 'writeUpdateInfo': False, 'sign': False}
    return {'appId': 'com.49agents.qorqbot', 'productName': 'Qorqbot', 'electronVersion': electron,
            'directories': {'output': str(work / 'dist'), 'buildResources': str(icns.parent)},
            'files': ['package.json', *_SCRIPTS, 'ui/**/*'], 'extraMetadata': {'version': version},
            'extraResources': [{'from': str(payload), 'to': 'qorqbot-payload'},
                               {'from': str(HERE / notices), 'to': notices}],
            'asar': True, 'npmRebuild': False, 'publish': None, 'mac': mac, 'dmg': dmg}


def _image(work, archive, version, identity):
    """Prepare the inputs in work, run electron-builder, check its results; returns the disk image."""
    resources = work / 'build'
    resources.mkdir()
    icon = resources / 'icon.svg'
    iconset = resources / 'AppIcon.iconset'
    renders = [(size * scale, size * scale, iconset / f'icon_{size}x{size}{"@2x" if scale == 2 else ""}.png')
               for size in (16, 32, 128, 256, 512) for scale in (1, 2)]
    icon.write_text(icon_svg(MARK.read_text()))
    iconset.mkdir()
    _render('app icon', icon, *renders)
    icns = resources / 'AppIcon.icns'
    _run('/usr/bin/iconutil', '-c', 'icns', iconset, '-o', icns)
    # The disk image window is 660 by 420 points, rendered at one and two times that size.
    background = resources / 'background.png'
    _render('disk image background', HERE / 'dmg-background.svg',
            (660, 420, background), (1320, 840, resources / 'background@2x.png'))

    npm = _tool('npm', 'npm is required to build the desktop app (install Node.js 22 or newer)')
    project = work / 'electron'
    project.mkdir()
    for name in ELECTRON_SOURCES:
        source = ELECTRON / name
        (shutil.copytree if source.is_dir() else shutil.copyfile)(source, project / name)
    shutil.copyfile(MARK, project / 'ui/mark.svg')
    _run(npm, 'ci', '--no-audit', '--no-fund', '--loglevel=error', cwd=project)

    payload = work / 'qorqbot-payload'
    payload.mkdir()
    shutil.copyfile(archive, payload / archive.name)
    for name, value in (('ARCHIVE_NAME', archive.name), ('ARCHIVE_SHA256', sha256(archive)), ('VERSION', version)):
        (payload / name).write_text(value + '\n')

    config = builder_config(project, work, version, icns, background, payload, identity)
    settings = work / 'electron-builder.json'
    settings.write_text(json.dumps(config, indent=2) + '\n')
    _run(project / 'node_modules/.bin/electron-builder', '--mac', 'dmg', '--arm64', '--publish', 'never',
         '--config', settings, cwd=project)
    dist = Path(config['directories']['output'])
    apps, images = sorted(dist.glob('mac*/Qorqbot.app')), sorted(dist.glob('*.dmg'))
    if len(apps) != 1 or len(images) != 1:
        raise RuntimeError(
            f'Expected one app and one disk image from electron-builder, found {len(apps)} and {len(images)}')
    _run('/usr/bin/codesign', '--verify', '--deep', '--strict', '--verbose=1', apps[0])
    _run('/usr/bin/hdiutil', 'verify', '-quiet', images[0])
    return images[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.partition('\n\n')[0])
    parser.add_argument('--archive', type=Path, required=True, help='exact qorqbot-VERSION-macos14-arm64.tar.gz')
    parser.add_argument('--output', type=Path, required=True, help='new or empty output directory')
    parser.add_argument('--identity', default='-', help="codesign identity; '-' (default) is ad-hoc")
    parser.add_argument('--notary-profile', help='notarytool keychain profile; requires a Developer ID identity')
    options = parser.parse_args(argv)
    identity, profile = options.identity, options.notary_profile
    if profile and identity == '-':
        parser.error('Notarization needs a Developer ID Application identity, not ad-hoc signing')
    archive, output = options.archive.resolve(), options.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error('Output directory must be new or empty')
    if sys.platform != 'darwin':
        parser.error('Build the Mac app on macOS')
    version = archive_version(archive)
    output.mkdir(parents=True, exist_ok=True)
    dmg = output / f'Qorqbot-{version}-macos14-arm64.dmg'
    with tempfile.TemporaryDirectory(prefix='qorqbot-dmg-') as temporary:
        shutil.move(_image(Path(temporary), archive, version, identity), dmg)
    if identity != '-':
        _run('/usr/bin/codesign', '--force', '--sign', identity, '--timestamp', dmg)
    if profile:
        _run('/usr/bin/xcrun', 'notarytool', 'submit', dmg, '--keychain-profile', profile, '--wait')
        _run('/usr/bin/xcrun', 'stapler', 'staple', dmg)
    digest = sha256(dmg)
    (output / (dmg.name + '.sha256')).write_text(f'{digest}  {dmg.name}\n')
    print(json.dumps({'dmg': str(dmg), 'sha256': digest, 'version': version,
                      'signing': 'ad-hoc' if identity == '-' else identity, 'notarized': bool(profile)}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.CalledProcessError) as error:
        print(f'build_dmg: {error}', file=sys.stderr)
        raise SystemExit(1)
