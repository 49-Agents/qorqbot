#!/usr/bin/env python3
"""Keep system-specific calls inside the system layer: a plain text search, compared with a committed list.

The list must be exact, and against a base ref it may only lower numbers and drop files. Tests are not read.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
LIST = "qorqut-code/tools/ci/system_calls_list.json"

AREAS = {
    "server": ("qorqut-code/app/qorqut",),
    "operations package": ("qorqut-code/qorqut-operations/qorqut_operations",),
    "context package": ("qorqut-code/qorqut-context/qorqut_context",),
    "agentic package": ("qorqut-agentic",),
    "extensions": ("qorqut-code/extensions", "extensions"),
    "packaging and release tools": ("qorqut-code/tools",),
    "app tools and scripts": ("qorqut-code/app/tools", "qorqut-code/app/scripts"),
    "dashboard": ("qorqut-code/dashboard",),
}
# The layer itself, this check (its patterns are text) and the downloaded Node runtime.
SKIP = ("qorqut-system/", "qorqut-code/tools/ci/", "qorqut-code/app/tools/browser/node/")

# (the layer service that replaces a match, the module that holds it)
_FILES = ("private files", "qorqut_system.private_files")
_LOCKS = ("locks", "qorqut_system.locks")
_PROCESSES = ("processes", "qorqut_system.processes")
_CHANNEL = ("the local channel", "qorqut_system.channel")
_PROGRAMS = ("programs", "qorqut_system.programs")
_LAYER = ("the layer", "qorqut_system")
KINDS = {
    "safe_file_access": ("a safe file access", *_FILES),
    "owner_check": ("an owner check", *_FILES),
    "permission_bits": ("a permission bit change", *_FILES),
    "link": ("a link made or read", *_FILES),
    "file_lock": ("a file lock", *_LOCKS),
    "process_control": ("process control", *_PROCESSES),
    "proc_read": ("a /proc read", *_PROCESSES),
    "local_socket": ("a local socket", *_CHANNEL),
    "shell_script": ("shell script text", *_PROGRAMS),
    "service_manager": ("a service manager call", "places and background running", "qorqut_system.places"),
    "system_module": ("an import of a Unix-only or Windows-only module", *_LAYER),
    "platform_check": ("a test of the operating system", "places and background running", "qorqut_system.platform"),
}

# The mount table and the interface addresses describe the host, not a process.
HOST_TABLES = ("/proc/self/mountinfo", "/proc/net/")
HOST_TABLE = ("a host table read", "the host", "qorqut_system.host")

PATTERNS = {
    "safe_file_access": ("O_NOFOLLOW", "O_DIRECTORY", "O_TMPFILE", "dir_fd=", "src_dir_fd", "dst_dir_fd"),
    "owner_check": ("os.getuid(", "os.geteuid(", ".st_uid", "os.chown(", "os.fchown("),
    "permission_bits": ("os.chmod(", "os.fchmod(", ".chmod(", "os.umask("),
    "file_lock": ("fcntl.flock(", "fcntl.lockf("),
    "process_control": ("os.killpg(", "os.getpgid(", "os.setsid", "start_new_session", "signal.SIGKILL", "SIGHUP",
                        "SIGSTOP", "SIGCONT", "SIGUSR1", "SIGUSR2", "SIGCHLD", "preexec_fn", "os.fork(",
                        "os.waitpid(", "prctl"),
    "proc_read": ("/proc/",),
    "local_socket": ("AF_UNIX", "SO_PEERCRED", "LOCAL_PEERCRED"),
    "link": ("os.symlink(", ".symlink_to(", "os.readlink(", ".readlink(", "os.link(", ".hardlink_to("),
    "shell_script": ("#!/bin/sh", "#!/bin/bash", "'/bin/sh'", "'/bin/bash'"),
    "service_manager": ("systemd-run", "systemctl", "loginctl"),
}
PERMISSION_MODE = re.compile(r"st_mode\s*&\s*0o")
_UNIX, _WINDOWS = "a Unix-only module", "a Windows-only module"
SYSTEM_MODULES = {
    "fcntl": (_UNIX, *_LOCKS),
    "pwd": (_UNIX, *_FILES),
    "grp": (_UNIX, *_FILES),
    "termios": (_UNIX, *_CHANNEL),
    "resource": (_UNIX, *_PROCESSES),
    "pty": (_UNIX, *_CHANNEL),
    "tty": (_UNIX, *_CHANNEL),
    "syslog": (_UNIX, *_PROGRAMS),
    "msvcrt": (_WINDOWS, *_LAYER),
    "winreg": (_WINDOWS, *_LAYER),
}
WINDL = re.compile(r"ctypes\.windll")
PLATFORM_PATTERNS = ("sys.platform", "os.name", "platform.system()")


class CheckError(ValueError):
    pass


def line_of(text, offset):
    return text.count("\n", 0, offset) + 1


def findings(text):
    """[(kind, 1-based line, what it is, service, module)] of every match, by line."""
    found = []

    def add(kind, offset, described=None):
        found.append((kind, line_of(text, offset), *(described or KINDS[kind])))

    for kind, patterns in [*PATTERNS.items(), ("platform_check", PLATFORM_PATTERNS)]:
        for pattern in patterns:
            for match in re.finditer(re.escape(pattern), text):
                host = kind == "proc_read" and text.startswith(HOST_TABLES, match.start())
                add(kind, match.start(), HOST_TABLE if host else None)
    for match in PERMISSION_MODE.finditer(text):
        add("permission_bits", match.start())
    for module, (what, *replacement) in SYSTEM_MODULES.items():
        for match in re.finditer(rf"^\s*(?:import|from)\s+{re.escape(module)}\b", text, re.M):
            add("system_module", match.start(), (f"an import of {module}, {what}", *replacement))
    for match in WINDL.finditer(text):
        add("system_module", match.start(), ("an import of ctypes.windll, a Windows-only call", *_LAYER))
    return sorted(found, key=lambda item: (item[1], item[0], item[2]))


def is_test(relative):
    path = Path(relative)
    return "tests" in path.parts[:-1] or path.name.startswith("test_") or path.name == "conftest.py"


def source_files(root):
    """(area, relative path) of every file the check reads, sorted by path."""
    files = []
    for area, directories in AREAS.items():
        for directory in directories:
            for path in (root / directory).rglob("*.py"):
                relative = path.relative_to(root).as_posix()
                if "__pycache__" not in path.parts and not relative.startswith(SKIP) and not is_test(relative):
                    files.append((area, relative))
    return sorted(files, key=lambda item: item[1])


def _files_of(value, where):
    if not isinstance(value, dict) or value.get("format") != 1 or not isinstance(value.get("files"), dict):
        raise CheckError(f"The system call list{where} is not a format 1 record with a files object")
    return value["files"]


def read_list(path):
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError) as error:
        raise CheckError(f"The system call list cannot be read ({path}): {error}") from error
    files = _files_of(value, "")
    for name, counts in files.items():
        if not isinstance(name, str) or not isinstance(counts, dict) or not counts:
            raise CheckError(f"The system call list entry for {name!r} is not a non-empty object")
        if any(not isinstance(kind, str) or type(number) is not int or number < 1 for kind, number in counts.items()):
            raise CheckError(f"The system call list entry for {name!r} holds a kind without a positive number")
    return files


def observe(root):
    """([(area, path, counts by kind, findings)] of the files with a match, every path read)."""
    records, scanned = [], []
    for area, relative in source_files(root):
        scanned.append(relative)
        found = findings((root / relative).read_text(encoding="utf-8", errors="replace"))
        if found:
            records.append((area, relative, dict(sorted(Counter(item[0] for item in found).items())), found))
    return records, scanned


def compare(listed, records, scanned):
    messages = []
    for _, relative, counts, details in records:
        if relative not in listed:
            messages.append(f"{relative}: new system-specific code. It is not on the list, which may only shrink.")
            messages += [found_line(relative, detail) for detail in details]
        elif listed[relative] != counts:
            messages.append(f"{relative}: the list says {listed[relative]}, the file has {counts}. "
                            "Lower the list in the same change.")
    read, matching = set(scanned), {record[1] for record in records}
    for relative in sorted(listed):
        if relative not in read:
            messages.append(f"{relative}: is on the list but is no longer read as feature code. Remove its entry.")
        elif relative not in matching:
            messages.append(f"{relative}: is on the list but has no match. Remove its entry.")
    return messages


def compare_base(listed, base, moves=None):
    """Against the base list numbers may only fall; a file renamed (``moves``: new to old) keeps its old entry."""
    messages = []
    for relative in sorted(listed):
        before = relative if relative in base else (moves or {}).get(relative)
        if before not in base:
            messages.append(f"{relative}: a change may not add a file to the list. "
                            "A missing operation is added to the layer instead.")
            continue
        for kind, number in sorted(listed[relative].items()):
            allowed = base[before].get(kind, 0)
            if number > allowed:
                messages.append(f"{relative}: the number of {kind} matches rises from {allowed} to {number}. "
                                "A change may only lower it.")
    return messages


def moves(root, ref):
    """{new path: old path} of the renames since ``ref``; empty when git cannot say."""
    try:
        result = subprocess.run(["git", "-C", str(root), "diff", "--find-renames", "--name-status", "-z", ref],
                                capture_output=True, text=True)
    except OSError:
        return {}
    if result.returncode != 0:
        return {}
    fields, renamed = iter(result.stdout.split("\0")), {}
    for status in fields:
        if not status:
            continue
        first = next(fields, None)
        if status[0] in "RC":  # these two are followed by two paths
            second = next(fields, None)
            if status[0] == "R" and second is not None:
                renamed[second] = first
    return renamed


def found_line(relative, detail):
    _, line, what, service, module = detail
    return (f"{relative}:{line}: {what} outside the system layer. Use {service} in the system layer ({module}) "
            "instead; a missing operation is added to the layer first.")


def base_list(root, list_path, ref):
    """The files of the list on ``ref``, or None when that ref has no list yet."""
    unreadable = f"The system call list on {ref} cannot be read: "
    try:
        result = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{list_path}"], capture_output=True, text=True)
    except OSError as error:
        raise CheckError(f"{unreadable}{error}") from error
    if result.returncode != 0:
        if "does not exist" in result.stderr or "exists on disk, but not in" in result.stderr:
            return None
        raise CheckError(unreadable + result.stderr.strip())
    try:
        value = json.loads(result.stdout)
    except ValueError as error:
        raise CheckError(f"The system call list on {ref} is not JSON: {error}") from error
    return _files_of(value, f" on {ref}")


def record(root, list_path):
    files = {relative: counts for _, relative, counts, _ in observe(root)[0]}
    Path(list_path).write_text(json.dumps({"format": 1, "files": files}, indent=2, sort_keys=True) + "\n")
    print(f"Wrote {len(files)} files that break rule 1 to {Path(list_path).name}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Keep system-specific calls inside the system layer.")
    parser.add_argument("--root", default=str(ROOT), help="repository root (default: this checkout)")
    parser.add_argument("--list", default=LIST, help=f"list path relative to the root (default: {LIST})")
    parser.add_argument("--base-ref", help="git ref whose list this change may only lower, normally origin/dev")
    parser.add_argument("--record", action="store_true",
                        help="rewrite the list from the tree as it is (used to take the first list; the base comparison "
                             "still refuses a raised number on a pull request)")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    list_path = Path(args.list)
    absolute = root / list_path  # an absolute --list replaces the root
    try:
        if args.record:
            return record(root, absolute)
        listed = read_list(absolute)
        records, scanned = observe(root)
        messages = compare(listed, records, scanned)
        if args.base_ref:
            base = base_list(root, list_path.as_posix(), args.base_ref)
            if base is None:
                print(f"The base branch {args.base_ref} has no list yet; the base comparison starts with this change.")
            else:
                messages += compare_base(listed, base, moves(root, args.base_ref))
    except CheckError as error:
        print("system_calls: " + str(error), file=sys.stderr)
        return 2
    if messages:
        print("System-specific code must stay in the system layer (qorqut-system):")
        for message in messages:
            print("  " + message)
        print(f"\n{len(messages)} finding(s). The layer's README holds rule 1.")
        return 1
    print(f"The system layer rule holds: {len(scanned)} files read, {len(listed)} still on the list.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
