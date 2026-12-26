"""One persistent headless Chrome for one agent's managed browser, supervised outside the application.

``python -m qorqut.browser.agent_supervisor --state <runtime>/agent-browsers/<agent>`` is started detached by
``agent_browsers.AgentBrowserManager`` with this fixed argv; everything else comes from the private ``meta.json`` the manager
wrote first. The supervisor holds the agent's stable ``supervisor.lock`` for its whole life (a second copy exits 75), launches
only the validated Chrome argv below with its normal sandbox on a loopback CDP port, records boot-bound start identity for
itself and Chrome in ``ready.json``, and publishes ``ready`` only after the CDP endpoint answers *and* that exact Chrome owns the
listener. A port someone else holds is never adopted. On SIGTERM it closes only the Chrome it launched; it never kills by port or
name and never removes Chrome's profile locks. When Chrome exits it records ``failed`` and exits: a later manager repair starts
it again. Exit codes: 0 stopped on request, 1 failed, 75 already supervised, 78 invalid configuration."""

from __future__ import annotations

import argparse, hashlib, json, os, re, signal, socket, stat, subprocess, sys, tempfile, threading, time, uuid
from contextlib import suppress
from pathlib import Path

from qorqut import native_paths
from qorqut.bootstrap.agent_browser import SCREEN_HEIGHT, SCREEN_WIDTH
from qorqut.bootstrap.client import path_has_symlink, write_json_private
from qorqut_system import locks, platform, private_files as _private_files, processes as _processes

from .control import devtools_json, owns_listener, process_identity

EXIT_FAILED = 1
VERSION_TIMEOUT = 10  # seconds
FOLDERS = (("TMPDIR", "tmp"), ("XDG_CACHE_HOME", "cache"), ("XDG_CONFIG_HOME", "config"), ("XDG_RUNTIME_DIR", "run"))


def record_valid(meta, agent_id, directory):
    managed = meta["managed"]
    return (meta["schema_version"] == 1 and meta["mode"] == "managed" and meta["agent_id"] == agent_id
            and isinstance(managed["port"], int) and 1024 <= managed["port"] <= 65535
            and managed["profile"] == str(directory / "profile") and os.path.isabs(managed["chrome"])
            and meta["target"]["content"]["cdp_endpoint"] == f"http://127.0.0.1:{managed['port']}")


def load_meta(state: Path, recorded: Path | None = None) -> dict:
    """``recorded`` is the directory's path in the record where a private bind mount makes it differ from ``state``."""
    if not state.is_absolute() or path_has_symlink(state) or not state.is_dir():
        raise ValueError("state directory")
    if recorded is not None and (not recorded.is_absolute() or recorded.name != state.name):
        raise ValueError("recorded state directory")
    if not _private_files.is_private_and_mine(_private_files.stat_folder(state)):
        raise ValueError("state directory is not private")
    meta = json.loads((state / "meta.json").read_bytes()[:16384])
    if not record_valid(meta, state.name, recorded or state) or str(uuid.UUID(state.name)) != state.name:
        raise ValueError("ownership record")
    meta["managed"]["profile"] = str(state / "profile")
    return meta


def chrome_command(meta: dict, user_agent: str | None = None) -> list[str]:
    # No 3D: without a GPU a forgotten page would hold a processor core. Bot checks refuse the default screen.
    # Background networking stays on: without it Chrome never gets its lists of dangerous sites and opens them unwarned.
    managed = meta["managed"]
    return [managed["chrome"], "--headless=new", *profile_flags(managed),
            "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={managed['port']}",
            f"--screen-info={{0,0 {SCREEN_WIDTH}x{SCREEN_HEIGHT}}}",
            "--disable-3d-apis", "--enable-features=OverlayScrollbar",
            *([f"--user-agent={user_agent}"] if user_agent else []), "about:blank"]


def end_group(pid):
    with suppress(ProcessLookupError, PermissionError):
        _processes.kill_process_group(pid)


def options_mark() -> str:
    """A mark of the options this version starts Chrome with, the same for every profile, port and Chrome version.

    The supervisor outlives an update of Qorqbot, so a running browser keeps the options it was started with. It writes this
    mark in ``ready.json``, and the application compares it with its own (``agent_browsers.restart_due``)."""
    command = chrome_command({"managed": {"chrome": "", "port": 0, "profile": ""}})
    return hashlib.sha256("\n".join(command).encode()).hexdigest()[:16]


def normal_user_agent(chrome: str, environment: dict) -> str | None:
    """What a visible window of this Chrome sends, or None when that cannot be told."""
    system = {"linux": "X11; Linux x86_64", "mac": "Macintosh; Intel Mac OS X 10_15_7"}.get(platform.family())
    if system is None:
        return None
    try:
        child = _processes.start_in_background([chrome, "--version"], env=environment, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                               errors="replace")
    except OSError:
        return None
    try:
        answer = child.communicate(timeout=VERSION_TIMEOUT)[0]
    except subprocess.TimeoutExpired:
        answer = ""
        end_group(child.pid)
        child.wait()
        child.stdout.close()
    version = re.search(r"(?<![\d.])(\d{2,4})\.\d+\.\d+\.\d+(?![\d.])", answer)
    return version and f"Mozilla/5.0 ({system}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version[1]}.0.0.0 Safari/537.36"


def profile_flags(managed):
    keychain = ["--use-mock-keychain"] if platform.family() == "mac" else []
    return ["--no-first-run", "--no-default-browser-check", "--password-store=basic", *keychain,
            f"--user-data-dir={managed['profile']}", "--disable-sync", "--disable-extensions"]


def socket_fits(temporary: Path) -> bool:
    # 104 bytes is a Unix socket address on macOS (Linux: 108); Chrome on Windows makes no such socket.
    return (platform.family() == "windows"
            or len(os.fsencode(temporary / "org.chromium.Chromium.XXXXXX/SingletonSocket")) < 104)


def short_temporary(state: Path) -> Path:
    runtime = Path("/run/user") / _private_files.user_key()
    try:
        private = not runtime.is_symlink() and runtime.is_dir() and _private_files.is_mine(_private_files.stat_folder(runtime))
    except OSError:
        private = False
    name = "qorqut-browser-" + hashlib.sha256(os.fsencode(state)).hexdigest()[:12]
    directory = (runtime if private else Path(tempfile.gettempdir())) / name
    with suppress(FileExistsError):
        directory.mkdir(mode=0o700)
        _private_files.set_private(directory, mode=0o700)  # on Windows the mode above does not make it private
    info = _private_files.stat_folder(directory)
    if not stat.S_ISDIR(info.st_mode) or not _private_files.is_private_and_mine(info) or not socket_fits(directory):
        raise RuntimeError("temporary_directory_unsafe")
    return directory


def chrome_environment(state: Path) -> dict:
    folder, native = native_paths.folder_root(), native_paths.root()
    installation = folder or (native.parent.parent if native is not None else None)
    search_path = os.environ.get("PATH", os.defpath) if folder is not None else "/usr/bin:/bin"
    env = native_paths.environment({"PATH": search_path, "HOME": str(state), "LANG": "C.UTF-8"})
    for key, name in FOLDERS:
        directory = state / name
        if key == "TMPDIR":
            if installation is not None:
                directory = installation / ".run/c"
            elif not socket_fits(directory):
                directory = short_temporary(state)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        env[key] = str(directory)
    return env


def port_free(port: int) -> bool:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # connections in TIME_WAIT do not count
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _responds(port):
    try:
        return bool(devtools_json(port, "/json/version", 1).get("webSocketDebuggerUrl"))
    except (OSError, ValueError, AttributeError):
        return False


def request_close(port: int, timeout: float = 2, pid: int | None = None) -> bool:
    """True once delivered; with ``pid`` only a listener that process owns is asked."""
    try:
        if pid is not None and not owns_listener(pid, port, "127.0.0.1"):
            return False
        identity = devtools_json(port, "/json/version", timeout)["webSocketDebuggerUrl"].rsplit("/", 1)[1]
        from websockets.sync.client import connect
        with connect(f"ws://127.0.0.1:{port}/devtools/browser/{identity}", proxy=None, open_timeout=timeout,
                     close_timeout=1) as devtools:
            devtools.send(json.dumps({"id": 1, "method": "Browser.close"}))
            devtools.recv(timeout=timeout)
        return True
    except Exception:
        return False


def stop_child(child: subprocess.Popen, port: int | None = None) -> None:
    # Asked to close first: a terminated headless Chrome drops the cookies of its last half minute.
    if child.poll() is None and port is not None and request_close(port, pid=child.pid):
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=5)
    if child.poll() is None:
        child.terminate()
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=8)
    with suppress(ProcessLookupError):
        _processes.kill_process_group(child.pid)
    child.wait(timeout=5)


def attend(state: Path, port: int, stop: threading.Event) -> None:
    try:  # imported here because the loops of both survive every error, a missing module too
        import websockets.sync.client
        from . import cookie_banners, idle_tabs
    except ImportError as error:
        print("Browser supervisor: cookie banners are not refused and idle tabs are not unloaded in this browser, because "
              f"this Python ({sys.executable}) cannot import what they need: {error}", file=sys.stderr)
        return
    for watch, arguments in ((cookie_banners.watch, ()), (idle_tabs.watch, (state / idle_tabs.WATCHED,))):
        threading.Thread(target=watch, args=(port, stop, *arguments), daemon=True).start()
    print("Browser supervisor: refusing cookie banners and unloading idle tabs in this browser.", file=sys.stderr)


def serve(state: Path, stop: threading.Event, recorded: Path | None = None) -> int:
    try:
        meta = load_meta(state, recorded)
    except (OSError, ValueError, KeyError, TypeError):
        print("Browser supervisor: invalid ownership record; nothing was started.", file=sys.stderr)
        return 78
    port, profile = meta["managed"]["port"], Path(meta["managed"]["profile"])
    held = locks.open_lock(state, "supervisor.lock")
    try:
        held.acquire(wait=False)
    except BlockingIOError:
        held.close()
        return 75
    record = {"schema_version": 1, "agent_id": meta["agent_id"], "port": port, "options": options_mark()}
    child, code = None, 0

    def publish(**fields):
        record.update(fields)
        write_json_private(state / "ready.json", record)

    publish(state="starting", supervisor_pid=os.getpid(), supervisor_identity=process_identity(os.getpid()))
    try:
        if path_has_symlink(profile):
            raise RuntimeError("profile_path_unsafe")
        profile.mkdir(mode=0o700, exist_ok=True)
        info = _private_files.stat_folder(profile)
        if not stat.S_ISDIR(info.st_mode) or not _private_files.is_mine(info):
            raise RuntimeError("profile_not_owned")
        if not port_free(port):
            raise RuntimeError("port_in_use")
        environment = chrome_environment(state)
        user_agent = normal_user_agent(meta["managed"]["chrome"], environment)
        if user_agent is None:
            print("Browser supervisor: this Chrome did not say its version, so the browser names itself HeadlessChrome and "
                  "some websites will refuse it.", file=sys.stderr)
        child = _processes.start_in_background(chrome_command(meta, user_agent), cwd=state, env=environment,
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL)
        publish(chrome_pid=child.pid, chrome_identity=process_identity(child.pid))
        deadline = time.monotonic() + 40
        while True:
            if stop.is_set():
                return 0
            if child.poll() is not None:
                raise RuntimeError("chrome_exited_during_start")
            if _responds(port) and owns_listener(child.pid, port, "127.0.0.1"):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("start_timeout")
            time.sleep(0.1)
        publish(state="ready", instance=str(uuid.uuid4()))
        attend(state, port, stop)
        while not stop.wait(0.5):
            if child.poll() is not None:
                raise RuntimeError("chrome_exited")
        return 0
    except (RuntimeError, OSError) as exc:
        code = EXIT_FAILED
        with suppress(OSError):
            publish(state="failed", detail=str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)
        return code
    finally:
        if child is not None:
            with suppress(OSError, subprocess.SubprocessError):
                stop_child(child, port)
        if code == 0:
            with suppress(OSError):
                publish(state="stopped")
        held.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--recorded-state", type=Path)
    arguments = parser.parse_args(argv)
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    _processes.ignore_hangup()
    return serve(arguments.state, stop, arguments.recorded_state)


if __name__ == "__main__":
    raise SystemExit(main())
