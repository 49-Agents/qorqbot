"""Keeps every test away from a real Claude or Codex client. Importing this module is enough: it calls :func:`install`.

The variables the clients and the service read are cleared, both clients get new empty configuration folders, HOME is a
new private folder, and stand-ins are first on PATH and replace the system folders of ``qorqut.connectors``. A stand-in
prints nothing, exits with 1 and records the call; ``tools/run_tests.py`` reads that record after each test file.

The test runner loads this module before the first test file. A test file that builds the service imports it as its
first product import, so a direct ``unittest`` run is covered too (``test_no_real_clients`` checks the line).
"""
import atexit
import importlib.util
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

CLIENTS = ("claude", "codex")
PREFIXES = ("CLAUDE", "ANTHROPIC", "CODEX", "OPENAI")
# The service looks at these before it looks at PATH.
VARIABLES = ("QORQUT_CLAUDE_EXECUTABLE", "QORQUT_CODEX_EXECUTABLE", "QORQUT_FOLDER_ROOT", "QORQUT_NATIVE_ROOT",
             "QORQUT_NATIVE_USER_ENV", "QORQBOT_MANAGED_CLAUDE", "QORQBOT_MANAGED_CODEX")
CLOSED_ACCOUNT_API = "http://127.0.0.1:9"  # nothing listens here; a test that needs an address sets its own

calls_file = None  # the record of the stand-ins, once installed
_read = 0


def _refuse_if_too_late():
    """The service remembers every client it asked for a version. One that is there already may have been a real one."""
    launcher = sys.modules.get("qorqut.agent_cli_install")
    if launcher is not None and launcher._system_versions:
        raise RuntimeError("no_real_clients was loaded too late: the service has already asked a Claude or Codex client "
                           "for its version. Import no_real_clients before the first product import.")


def _keep_real_paths():
    """Name what tests share in the real home by its path, before HOME changes."""
    home = Path.home()
    os.environ.setdefault("XDG_CACHE_HOME", str(home / ".cache"))  # instance_template.cache_root
    python = home / ".cache" / "qorqut-tests" / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if python.is_file():
        os.environ.setdefault("QORQUT_TEST_PYTHON", str(python))
    for browsers in (home / ".cache" / "ms-playwright", home / "Library" / "Caches" / "ms-playwright"):
        if browsers.is_dir():
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))


def _stand_in(folder, name, record):
    if os.name == "nt":
        (folder / (name + ".cmd")).write_text(
            f'@echo off\necho {name} %*>>"{record}"\necho {name} is switched off in this test run 1>&2\nexit /b 1\n')
        return
    program = folder / name
    program.write_text(f'#!/bin/sh\necho "{name} $*" >> {shlex.quote(str(record))}\n'
                       f'echo "{name} is switched off in this test run" >&2\nexit 1\n')
    program.chmod(0o700)


def install():
    """Protect this process and the processes it starts. A second call does nothing."""
    global calls_file
    if calls_file is not None:
        return
    _refuse_if_too_late()
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="no-real-clients-")))
    owner = os.getpid()
    atexit.register(lambda: os.getpid() == owner and shutil.rmtree(root, ignore_errors=True))
    folders = {name: root / name for name in ("bin", "home", "claude", "codex")}
    for folder in folders.values():
        folder.mkdir()
    record = root / "calls.txt"
    record.touch()
    for name in CLIENTS:
        _stand_in(folders["bin"], name, record)
    _keep_real_paths()
    for name in list(os.environ):
        if name.upper().startswith(PREFIXES) or name.upper() in VARIABLES:
            del os.environ[name]
    os.environ["CLAUDE_CONFIG_DIR"] = str(folders["claude"])
    os.environ["CODEX_HOME"] = str(folders["codex"])
    os.environ["HOME"] = str(folders["home"])
    if os.name == "nt":
        os.environ["USERPROFILE"] = str(folders["home"])
    os.environ["PATH"] = str(folders["bin"]) + os.pathsep + os.environ.get("PATH", os.defpath)
    os.environ["QORQBOT_ACCOUNT_API"] = CLOSED_ACCOUNT_API
    # Without the app on the import path nothing here can build the service.
    if importlib.util.find_spec("qorqut") is not None:
        from qorqut import connectors
        connectors.SYSTEM_PATH = (str(folders["bin"]),)
        if os.name == "nt":  # Windows reads its system folders from the registry, not from the list above
            connectors._system_folders = lambda: [str(folders["bin"])]
    calls_file = record


def attempts():
    """The clients a test tried to start since the last call, one name for each call. ``--version`` alone is the service
    looking for a client and does not count. The arguments are left out."""
    global _read
    data = calls_file.read_bytes()[_read:]
    data = data[:data.rfind(b"\n") + 1]
    _read += len(data)
    allowed = {f"{name} --version" for name in CLIENTS}
    found = []
    for line in data.decode("utf-8", "replace").splitlines():
        if line in allowed:
            continue
        first = line.split(" ", 1)[0]
        if first in CLIENTS:  # any other line continues the arguments of the call above it
            found.append(first)
    return found


install()
