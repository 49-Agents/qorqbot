import hashlib, json, logging, os, posixpath, re, shutil, stat, subprocess, sys, threading, urllib.request, zipfile, zlib
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path, PurePosixPath

from qorqut import native_paths
from qorqut_operations.contracts import DomainError
from qorqut_system import platform as system, private_files, processes

from . import agent_browsers, agent_supervisor

logger = logging.getLogger(__name__)

VERSION = "158.0.8127.36"
# SHA-256 of each platform's archive; for a new version run: python -m qorqut.browser.managed_chrome hashes <version>
ARCHIVES = {
    "linux64": "dba9cc838e1ce269c33ea68170881127bd15d078fc3ca5891c90802819a4d7c7",
    "mac-arm64": "b86d3b393def1f87d369b022abff0a51acb015d6fcb79ddfd1c379c9d72fbbe2",
    "mac-x64": "1390e9b1386a1fd8ec2c4940b9ff59cbbda71b896b85182d7efbd73c58213802",
}
ARCHIVE_URL = "https://storage.googleapis.com/chrome-for-testing-public/{version}/{platform}/chrome-{platform}.zip"
MAC_PROGRAM = "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
LIMITS = {"archive": 512 << 20, "unpacked": 2 << 30, "members": 10_000, "link": 1024}  # bytes, except members
# Ownership records name a Chrome through the link ``current``, so a new pin reaches a browser at its next start.
MARKER, CURRENT, STAGING, START_FAILED = "installed.json", "current", ".staging-", "start-failed.json"
CHECK_TIMEOUT = 60
# Only the owner can fix these on this computer, so the automatic loop does not start this pin again after one.
PERMANENT = frozenset({"chrome_libraries_missing", "chrome_sandbox_unavailable"})
NOT_STARTING = PERMANENT | {"chrome_not_starting"}
GET_CHROME = "Install Google Chrome from google.com/chrome, then press Retry setup."
DOWNLOADING = "Qorqbot is downloading its own browser (about 200 MB). This card updates by itself."
GOOGLE_CHROME_USED = "Agents use the Google Chrome installed on this computer. Nothing to do."
GOOGLE_CHROME_NEEDED = ("Qorqbot needs Google Chrome so your agents can work on the web, and it isn't installed on this "
                        "computer. Install it from google.com/chrome. Qorqbot carries on by itself once it is installed.")
GOOGLE_CHROME_NEEDED_FOR_AGENT = ("Qorqbot needs Google Chrome so the agents can work on the web, and it isn't installed on "
                                  "this computer, so there is no browser yet. Tell the owner to install Google Chrome from "
                                  "google.com/chrome; Qorqbot sets the browser up by itself once it is installed. Do not try "
                                  "to install it yourself.")
AGAIN = "Qorqbot tries again by itself, or press Retry setup."
FAILURE_TEXT = {
    "chrome_download_failed": "Qorqbot couldn't download its own browser. Check this computer's internet connection. " + AGAIN,
    "chrome_archive_mismatch": "The browser Qorqbot downloaded wasn't the exact file it expected, so Qorqbot threw it away. " + AGAIN,
    "chrome_archive_unsafe": "The browser Qorqbot downloaded couldn't be unpacked safely, so Qorqbot threw it away. " + AGAIN,
    "chrome_install_failed": "Qorqbot couldn't save its own browser on this computer. Check that the disk has 1 GB free, "
                             "then press Retry setup.",
    "chrome_install_busy": DOWNLOADING,
    "chrome_libraries_missing": "Qorqbot's own browser can't start on this computer because system files it needs are "
                                "missing. Google Chrome brings them. " + GET_CHROME,
    "chrome_sandbox_unavailable": "This computer's security settings don't let Qorqbot's own browser start safely. " + GET_CHROME,
    "chrome_not_starting": "Qorqbot's own browser didn't start on this computer. " + GET_CHROME,
    "chrome_unsupported_platform": "Qorqbot has no browser of its own for this type of computer. " + GET_CHROME,
}
_RUNS = {}  # Chrome folder -> {"thread", "failure"} of its latest background run
_RUNS_LOCK = threading.Lock()


def platform_key(family=None, machine=None):
    family, machine = family or system.family(), (machine or system.machine()).lower()
    intel = machine in ("x86_64", "amd64")
    if family == "linux" and intel:
        return "linux64"
    if family == "mac" and (intel or machine in ("arm64", "aarch64")):
        return "mac-x64" if intel else "mac-arm64"
    return None


def external_choice():
    return bool(os.environ.get("QORQUT_CHROME_EXECUTABLE") or os.environ.get("QORQUT_NATIVE_ROOT"))


def google_chrome():
    return None if external_choice() else native_paths.installed_google_chrome()


def chrome_root(runtime_directory):
    return Path(runtime_directory) / "chrome"


def needed(runtime_directory):
    names = recorded_names(chrome_root(runtime_directory))
    return names is None or bool(names)


def chrome_available(runtime_directory):
    if external_choice() or google_chrome() is not None:
        return True
    if needed(runtime_directory) and view(runtime_directory)["state"] in {"ready", "waiting", "downloading", "failed"}:
        return True
    return any(not is_own(chrome, runtime_directory) and agent_browsers.executable(chrome)
               for chrome in recorded_chromes(chrome_root(runtime_directory)) or [])


def program(platform):
    return f"chrome-{platform}/" + ("chrome" if platform == "linux64" else MAC_PROGRAM)


def read_marker(directory, platform):
    with suppress(OSError, ValueError, KeyError, TypeError):
        if directory.is_symlink() or not directory.is_dir():
            return None
        marker, binary = json.loads((directory / MARKER).read_bytes()[:4096]), directory / program(platform)
        info = binary.stat()
        if (marker["schema_version"] == 1 and marker["platform"] == platform and isinstance(marker["version"], str)
                and isinstance(marker["archive_sha256"], str) and stat.S_ISREG(info.st_mode)
                and private_files.is_executable(binary) and info.st_size == marker["program_size"]):
            return marker
    return None


def pinned_build(root, platform):
    folder = root / f"{VERSION}-{platform}"
    marker = read_marker(folder, platform)
    return folder, marker is not None and (marker["version"], marker["archive_sha256"]) == (VERSION, ARCHIVES[platform])


def selected(root):
    try:
        name = private_files.read_link(root / CURRENT)
    except OSError:
        return None
    return name if name and not name.startswith(".") and not any(sep in name for sep in (os.sep, os.altsep) if sep) else None


def current_program(runtime_directory):
    platform, root = platform_key(), chrome_root(runtime_directory)
    name = selected(root)
    if platform is None or name is None or read_marker(root / name, platform) is None:
        return None
    return root / CURRENT / program(platform)


def is_own(chrome, runtime_directory):
    root, path = chrome_root(runtime_directory), Path(os.path.normpath(chrome))
    return any(path.is_relative_to(os.path.normpath(folder)) for folder in (root, agent_browsers.outside_private_mounts(root)))


def settled(runtime_directory):
    platform, root = platform_key(), chrome_root(runtime_directory)
    if platform is None:
        return False
    build, intact = pinned_build(root, platform)
    return intact and selected(root) == build.name


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise DomainError("chrome_download_failed", "The Chrome download was redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, destination, *, limit=LIMITS["archive"], timeout=60):
    if not url.lower().startswith("https://"):
        raise DomainError("chrome_download_failed", "Chrome is downloaded over HTTPS only")
    digest, size = hashlib.sha256(), 0
    try:
        with urllib.request.build_opener(_HttpsOnly).open(url, timeout=timeout) as response, open(destination, "xb") as target:
            while chunk := response.read(1 << 20):
                size += len(chunk)
                if size > limit:
                    raise DomainError("chrome_archive_mismatch", "The Chrome archive is larger than the allowed size")
                digest.update(chunk)
                target.write(chunk)
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) != size:
                raise DomainError("chrome_download_failed", "The Chrome download ended early")
    except (OSError, HTTPException) as error:
        raise DomainError("chrome_download_failed", bound(f"Could not download Chrome: {error}")) from None
    return digest.hexdigest()


def bound(text):
    return " ".join(str(text).split())[:300]


def unsafe(reason):
    return DomainError("chrome_archive_unsafe", bound(f"The Chrome archive cannot be unpacked safely: {reason}"))


def install_failed(what, error):
    return DomainError("chrome_install_failed", bound(f"Could not {what}: {error}"))


def bad_name(name):
    return not name or "\0" in name or "\\" in name or name.startswith("/")


def member_parts(name, top):
    if bad_name(name):
        raise unsafe(f"member name {name!r}")
    parts = PurePosixPath(name).parts
    if parts[:1] != (top,) or ".." in parts:
        raise unsafe(f"member outside {top}/: {name!r}")
    return parts


def inside_the_archive(name, links):
    """What ``name`` leads to once the archive's own links on the way are followed, or None after 64 of them."""
    pending, resolved, hops = name.split("/"), [], 0
    while pending:
        part = pending.pop(0)
        if part == "..":
            resolved = resolved[:-1]
        elif part not in ("", "."):
            target = links.get("/".join([*resolved, part]))
            if target is None:
                resolved.append(part)
                continue
            hops += 1
            if hops > 64:
                return None
            pending = target.split("/") + pending
    return "/".join(resolved)


def link_is_safe(name, target, top):
    # No ``..`` behind a name, which may itself be a link.
    if bad_name(target):
        return False
    names = [part for part in target.split("/") if part not in {"", "."}]
    while names and names[0] == "..":
        names.pop(0)
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
    return ".." not in names and (resolved == top or resolved.startswith(top + "/"))


def is_real(path, kind):
    try:
        return kind(os.lstat(path).st_mode)
    except FileNotFoundError:
        return None


def make_directories(root, parts):
    for part in parts:
        root = root / part
        state = is_real(root, stat.S_ISDIR)
        if state is None:
            os.mkdir(root, 0o755)
        elif not state:
            raise unsafe("a member passes through a link or file: " + "/".join(parts))
    return root


def extract(archive, destination, top):
    destination = Path(destination)
    destination.mkdir(mode=0o700)
    written = 0
    try:
        with zipfile.ZipFile(archive) as package:
            members = package.infolist()
            if len(members) > LIMITS["members"]:
                raise unsafe("too many entries")
            # Windows makes links to folders differently, and only the whole list tells which those are.
            folders, links = set(), {}
            for member in members:
                name = member.filename.rstrip("/")
                folders.update(str(parent) for parent in PurePosixPath(name).parents)
                if member.is_dir():
                    folders.add(name)
                if stat.S_ISLNK(member.external_attr >> 16) and member.file_size <= LIMITS["link"]:
                    links[member.filename] = package.read(member).decode()
            for member in members:
                parts, mode = member_parts(member.filename, top), member.external_attr >> 16
                if member.is_dir():
                    make_directories(destination, parts)
                    continue
                target = make_directories(destination, parts[:-1]) / parts[-1]
                if stat.S_ISLNK(mode):
                    if member.filename not in links:
                        raise unsafe("oversized link " + member.filename)
                    link, name = links[member.filename], "/".join(parts)
                    if not link_is_safe(name, link, top):
                        raise unsafe(f"link {member.filename} -> {link}")
                    private_files.make_link(link, target, target_is_directory=inside_the_archive(name, links) in folders)
                elif stat.S_ISREG(mode) or not stat.S_IFMT(mode):
                    descriptor = private_files.create_file(destination, os.path.relpath(target, destination))
                    with package.open(member) as source, os.fdopen(descriptor, "wb") as output:
                        while chunk := source.read(1 << 20):
                            written += len(chunk)
                            if written > LIMITS["unpacked"]:
                                raise unsafe("it unpacks to more than the allowed size")
                            output.write(chunk)
                    private_files.set_private(target, mode=0o755 if mode & 0o111 else 0o644)
                else:
                    raise unsafe("unsupported entry type in " + member.filename)
    except (zipfile.BadZipFile, zlib.error, EOFError, UnicodeDecodeError, NotImplementedError, RuntimeError, OSError) as error:
        raise unsafe(error) from None
    real = os.path.realpath(destination / top) + os.sep
    for directory, names, files in os.walk(destination):
        for path in (os.path.join(directory, name) for name in names + files):
            if os.path.islink(path) and not (os.path.realpath(path) + os.sep).startswith(real):
                raise unsafe("a link leaves the build: " + os.path.relpath(path, destination))


def install(root, platform, download=fetch):
    """Needs the install lock; a failure changes nothing."""
    final, intact = pinned_build(root, platform)
    if intact:
        return final
    try:
        for leftover in root.glob(STAGING + "*"):
            shutil.rmtree(leftover, ignore_errors=True)
        work = Path(private_files.make_temporary_folder(folder=root, prefix=STAGING))
    except OSError as error:
        raise install_failed("prepare the Chrome folder", error) from None
    try:
        archive, build = work / "chrome.zip", work / "build"
        found = download(ARCHIVE_URL.format(version=VERSION, platform=platform), archive)
        if found != ARCHIVES[platform]:
            raise DomainError("chrome_archive_mismatch", f"The Chrome archive digest {found} does not match the pinned "
                              f"{ARCHIVES[platform]}; nothing was extracted")
        extract(archive, build, "chrome-" + platform)
        archive.unlink()
        binary = build / program(platform)
        if not is_real(binary, stat.S_ISREG) or not os.access(binary, os.X_OK):
            raise unsafe("it does not hold the Chrome program")
        (build / MARKER).write_text(json.dumps({
            "schema_version": 1, "version": VERSION, "platform": platform, "archive_sha256": ARCHIVES[platform],
            "program_size": binary.stat().st_size}, indent=2) + "\n")
        private_files.sync_tree(build)
        if os.path.lexists(final):
            used = recorded_builds(root)
            if used is None or final.name in used:
                raise DomainError("chrome_install_failed", "A browser's ownership record points into the build that would be "
                                  "replaced, so it was left as it is; it is replaced once no browser uses it")
            os.rename(final, work / "replaced")
        os.rename(build, final)
        return final
    except OSError as error:
        raise install_failed("install Chrome", error) from None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def start_check(binary, work):
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.mkdir(mode=0o700)
        command = [str(binary), "--headless=new", *agent_supervisor.profile_flags({"profile": str(work / "profile")}),
                   "--disable-background-networking", "--disable-3d-apis", "--dump-dom", "about:blank"]
        child = processes.start_in_background(command, cwd=work, env=agent_supervisor.chrome_environment(work),
                                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE, text=True, errors="replace")
        try:
            output, errors = child.communicate(timeout=CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            output, errors = "", f"no page within {CHECK_TIMEOUT} seconds"
        finally:
            agent_supervisor.end_group(child.pid)
            child.wait()
            child.stdout.close()
            child.stderr.close()
    except (OSError, RuntimeError) as error:
        raise DomainError("chrome_not_starting", bound(f"Chrome could not be started: {error}")) from None
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if child.returncode == 0 and "<html" in output:
        return
    library = re.search(r"error while loading shared libraries: ([^\s:]+)", errors)
    if library:
        raise DomainError("chrome_libraries_missing", "Chrome needs the system library " + bound(library[1]))
    if "No usable sandbox" in errors:
        raise DomainError("chrome_sandbox_unavailable", "Chrome has no usable sandbox here: this system does not let a "
                          "program outside the system folders create user namespaces")
    raise DomainError("chrome_not_starting", bound("Chrome did not start: " + (errors.strip().splitlines() or ["no output"])[0]))


def _install_lock(root):
    return agent_browsers.held_lock(root / "install.lock", "chrome_install_busy", "Chrome is already being installed", retryable=False)


def _running_programs():
    """None when they cannot be listed."""
    try:
        if system.family() == "linux":
            found = []
            for pid in processes.pids():
                with suppress(OSError):
                    found.append(str(processes.exe(pid)))
            return found
        listed = subprocess.run(["/bin/ps", "-axo", "comm="], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL)
        return listed.stdout.splitlines() if listed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def recorded_chromes(root):
    """The Chromes ownership records name, or None when a record cannot be read."""
    chromes = []
    for record in (root.parent / "agent-browsers").glob("*/meta.json"):
        try:
            meta = json.loads(record.read_bytes()[:16384])
            if meta.get("mode") == "managed":
                chromes.append(Path(meta["managed"]["chrome"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
    return chromes


def recorded_names(root):
    """The folders of ``root`` that records point into, ``current`` as itself; or None as above."""
    chromes = recorded_chromes(root)
    if chromes is None:
        return None
    names = set()
    for base in {root, Path(os.path.realpath(root)), agent_browsers.outside_private_mounts(root)}:
        for chrome in chromes:
            with suppress(ValueError, IndexError):
                names.add(chrome.relative_to(base).parts[0])
    return names


def recorded_builds(root):
    names = recorded_names(root)
    return None if names is None else {selected(root) if name == CURRENT else name for name in names}


def _prune(root, keep):
    old = [entry for entry in root.iterdir() if entry.name != keep and not entry.name.startswith(".")
           and not entry.is_symlink() and entry.is_dir()]
    recorded = recorded_builds(root) if old else set()
    if recorded is None:
        return
    old = [entry for entry in old if entry.name not in recorded]
    programs = _running_programs() if old else []
    if programs is None:
        return

    def runs_from(*folders):
        prefixes = tuple(os.path.normcase(folder) + os.sep for folder in folders)
        return any(os.path.normcase(path).startswith(prefixes) for path in programs)

    outside = agent_browsers.outside_private_mounts
    if runs_from(root / CURRENT, outside(root) / CURRENT):  # which build that is cannot be told
        return
    for entry in old:
        if not runs_from(entry, os.path.realpath(entry), outside(entry)):
            shutil.rmtree(entry, ignore_errors=True)


def known_failure(root):
    with suppress(OSError, ValueError, KeyError, TypeError):
        record = json.loads((root / START_FAILED).read_bytes()[:4096])
        if record["version"] == VERSION and record["archive_sha256"] == ARCHIVES.get(platform_key()) and record["code"] in PERMANENT:
            return DomainError(record["code"], bound(record["detail"]))
    return None


def record_start(root, failure=None):
    try:
        if failure is not None and failure.code in PERMANENT:
            (root / START_FAILED).write_text(json.dumps({"version": VERSION, "archive_sha256": ARCHIVES.get(platform_key()),
                                                         "code": failure.code, "detail": bound(failure)}) + "\n")
        else:
            (root / START_FAILED).unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not record the Chrome start check", exc_info=True)


def converge(runtime_directory, *, download=fetch, check=start_check, automatic=False):
    """``automatic`` repeats a permanent failure recorded for this pin instead of checking again."""
    platform = platform_key()
    if platform is None:
        raise DomainError("chrome_unsupported_platform", "No Chrome build is pinned for this type of computer")
    root = chrome_root(runtime_directory)
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = private_files.stat_folder(root)
        if not stat.S_ISDIR(info.st_mode) or not private_files.is_mine(info):
            raise OSError("the Chrome folder is not a folder of the application user")
        with _install_lock(root):
            if automatic and (known := known_failure(root)) is not None:
                raise known
            build = install(root, platform, download)
            try:
                check(build / program(platform), root / ".check")
            except DomainError as failure:
                record_start(root, failure)
                raise
            record_start(root)
            try:
                private_files.replace_link(build.name, root / CURRENT)
            except OSError as error:
                raise install_failed("select the installed Chrome", error) from None
            _prune(root, build.name)
    except OSError as error:
        raise install_failed("install Chrome", error) from None
    return root / CURRENT / program(platform)


def start(runtime_directory, finished=None, *, run=converge, automatic=False):
    """Returns whether a run was started; its thread calls ``finished`` with the DomainError or None."""
    if external_choice() or platform_key() is None or not needed(runtime_directory):
        return False
    with _RUNS_LOCK:
        entry = _RUNS.setdefault(str(chrome_root(runtime_directory)), {"thread": None, "failure": None})
        if entry["thread"] is not None and entry["thread"].is_alive():
            return False
        if settled(runtime_directory):
            entry["failure"] = None
            return False

        def work():
            failure = None
            try:
                run(runtime_directory, **({"automatic": True} if automatic else {}))
            except DomainError as error:
                failure = error
            except Exception:
                logger.exception("Installing the managed Chrome failed")
                failure = DomainError("chrome_install_failed", "Installing Chrome failed unexpectedly")
            entry["failure"] = failure
            if finished is not None:
                finished(failure)

        entry["thread"] = threading.Thread(target=work, name="managed-chrome", daemon=True)
        entry["thread"].start()
    return True


def view(runtime_directory):
    def result(state, explanation="", diagnostic=""):
        return {"state": state, "version": VERSION, "explanation": explanation, "diagnostic": diagnostic}
    if external_choice():
        return result("not_used")
    entry = _RUNS.get(str(chrome_root(runtime_directory))) or {"thread": None, "failure": None}
    running, failure = entry["thread"] is not None and entry["thread"].is_alive(), entry["failure"]
    if not running and not needed(runtime_directory):
        return result("not_needed", GOOGLE_CHROME_USED if google_chrome() is not None else GOOGLE_CHROME_NEEDED)
    if platform_key() is None:
        return result("unsupported", FAILURE_TEXT["chrome_unsupported_platform"])
    if current_program(runtime_directory) is not None:
        return result("ready")
    if running or failure is not None and failure.code == "chrome_install_busy":
        return result("downloading", DOWNLOADING)
    if failure is None:
        return result("waiting", DOWNLOADING)
    return result("unusable" if failure.code in NOT_STARTING else "failed",
                  FAILURE_TEXT.get(failure.code, FAILURE_TEXT["chrome_install_failed"]), bound(failure))


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 2 or arguments[0] != "hashes" or not re.fullmatch(r"\d+(\.\d+){3}", arguments[1]):
        print("usage: python -m qorqut.browser.managed_chrome hashes <version>", file=sys.stderr)
        return 2
    with private_files.temporary_folder() as folder:
        for platform in ARCHIVES:
            archive = Path(folder) / f"{platform}.zip"
            digest = fetch(ARCHIVE_URL.format(version=arguments[1], platform=platform), archive)
            archive.unlink()
            print(f'    "{platform}": "{digest}",', flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
