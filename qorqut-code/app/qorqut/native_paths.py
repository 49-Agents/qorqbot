import os
from pathlib import Path
import shutil

from qorqut_system import platform, programs

MAC_CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
# no Chromium here: it is no closer to Google Chrome than Qorqbot's own downloaded build
GOOGLE_CHROME_NAMES = ('google-chrome-stable', 'google-chrome')


def _directory(value, message):
    if not value:
        return None
    path = Path(value)
    if not (path.is_absolute() and path.is_dir()):
        raise ValueError(message)
    return path


def folder_root():
    return _directory(os.environ.get('QORQUT_FOLDER_ROOT'), 'QORQUT_FOLDER_ROOT must name the application folder')


def installed_executable(name, *alternatives, override=None):
    """An explicit path in the `override` variable is returned as it is, never replaced by a lookup."""
    chosen = override and os.environ.get(override)
    if chosen:
        return chosen
    found = filter(None, map(shutil.which, (name, *alternatives)))
    return next(map(os.path.abspath, found), None)


def _mac_chrome():
    present = platform.family() == 'mac' and Path(MAC_CHROME).is_file() and os.access(MAC_CHROME, os.X_OK)
    return MAC_CHROME if present else None


def installed_chrome():
    return installed_executable(*GOOGLE_CHROME_NAMES, 'chromium', 'chromium-browser',
                                override='QORQUT_CHROME_EXECUTABLE') or _mac_chrome()


def installed_google_chrome():
    return installed_executable(*GOOGLE_CHROME_NAMES) or _mac_chrome()


def _program_name(name):
    name = str(name)
    return name + '.exe' if platform.family() == 'windows' and not name.lower().endswith('.exe') else name


def root():
    return _directory(os.environ.get('QORQUT_NATIVE_ROOT'), 'QORQUT_NATIVE_ROOT must name the installed native runtime')


def shipped(name):
    folder = folder_root()
    if folder is None:
        return None
    path = folder / 'runtime' / 'native' / 'bin' / _program_name(name)
    return str(path) if programs.runnable(path) else None


def executable(name, default=None):
    native = root()
    if native is None:
        # on Windows a bare name is not a path the system runs, so its own folders are searched
        return shipped(name) or default or (programs.find(name) if platform.family() == 'windows' else None) or name
    path = native / 'bin' / _program_name(name)
    if not programs.runnable(path):
        raise FileNotFoundError('Missing bundled tool: ' + str(path))
    return str(path)


def environment(base):
    result = dict(base)
    folder, native = folder_root(), root()
    if folder is not None:
        result['QORQUT_FOLDER_ROOT'] = str(folder)
    if native is not None:
        result['QORQUT_NATIVE_ROOT'] = str(native)
        for variable, relative in (('LD_LIBRARY_PATH', 'lib'), ('GIT_EXEC_PATH', 'lib/git-core'),
                                   ('GIT_TEMPLATE_DIR', 'share/git-core/templates'),
                                   ('SSL_CERT_FILE', 'share/ca-certificates.crt')):
            result[variable] = str(native / relative)
        result['PATH'] = os.pathsep.join([str(native / 'bin'), str(native / 'node/bin'), result.get('PATH', os.defpath)])
    return result
