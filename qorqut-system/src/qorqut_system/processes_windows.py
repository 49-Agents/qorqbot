"""Process observations and control on Windows.

A process is started detached and without a console window, inside a job object the layer keeps for it, so stopping the
job stops everything the process started; the job is named after the process's identity, so a stop that has only the
process id can find it again. A program is created suspended, placed in its job, and only then let run, so nothing it
starts at once is outside the job. A process asked to outlive its caller is started without that job, which is how a
session host lives on after the server that started it. Identity is the creation time joined with the boot time, as on
the other systems, so a reused process id is never mistaken for the process that held it.

A process keeps its command line, its current folder, its environment and its owner in a structure of its own, which
this reads through the system's own process interface. Only the 64-bit layout is read (the releases of this step are
x86-64); anything else refuses instead of guessing. What Windows does not have stays refused with a message: the stat
fields of ``/proc``, a process group a signal reaches, another process's open files and listening sockets, and a
gentle signal. Those refusals are listed with the callers that would need them.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from collections import namedtuple
from functools import lru_cache
import json
import msvcrt
import os
from pathlib import Path
import platform
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from .errors import PipeExchange, UnsupportedSystem

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004
THREAD_SUSPEND_RESUME = 0x0002
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_QUERY = 0x0004
JOB_OBJECT_TERMINATE = 0x0008
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPTHREAD = 0x00000004
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
_advapi32 = None


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class _THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


class _SYSTEM_TIMEOFDAY_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BootTime", ctypes.c_longlong),
        ("CurrentTime", ctypes.c_longlong),
        ("TimeZoneBias", ctypes.c_longlong),
        ("TimeZoneId", wintypes.ULONG),
        ("Reserved", wintypes.ULONG),
        ("BootTimeBias", ctypes.c_ulonglong),
        ("SleepTimeBias", ctypes.c_ulonglong),
    ]


kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.GetProcessTimes.restype = wintypes.BOOL
kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
STILL_ACTIVE = 259
kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
kernel32.LocalFree.restype = ctypes.c_void_p
kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                     ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
                                     ctypes.POINTER(wintypes.FILETIME))
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD))
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
kernel32.OpenJobObjectW.restype = wintypes.HANDLE
kernel32.OpenJobObjectW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
kernel32.IsProcessInJob.restype = wintypes.BOOL
kernel32.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
kernel32.TerminateJobObject.restype = wintypes.BOOL
kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
kernel32.Process32NextW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
kernel32.Thread32First.restype = wintypes.BOOL
kernel32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32))
kernel32.Thread32Next.restype = wintypes.BOOL
kernel32.Thread32Next.argtypes = (wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32))
kernel32.OpenThread.restype = wintypes.HANDLE
kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.ResumeThread.restype = wintypes.DWORD
kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)
ntdll.NtQuerySystemInformation.restype = ctypes.c_long
ntdll.NtQuerySystemInformation.argtypes = (wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                                           ctypes.POINTER(wintypes.ULONG))


CLAUDE_VERSIONED = '/claude/versions/'


def _last_error(message):
    number = ctypes.get_last_error()
    return OSError(number, message + ": " + ctypes.FormatError(number))


def _open_process(pid, access=PROCESS_QUERY_LIMITED_INFORMATION):
    handle = kernel32.OpenProcess(access, False, int(pid))
    if handle:
        return handle
    number = ctypes.get_last_error()
    if number == ERROR_INVALID_PARAMETER:
        raise ProcessLookupError(int(pid))
    if number == ERROR_ACCESS_DENIED:
        raise PermissionError("Cannot inspect process " + str(int(pid)))
    raise OSError(number, ctypes.FormatError(number))


def _process_table():
    """pid -> (parent pid, executable name) for every process the snapshot holds."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot in (INVALID_HANDLE_VALUE, -1):
        raise _last_error("Cannot list the processes of this computer")
    entry = _PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
    table = {}
    try:
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile)
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        return table
    finally:
        kernel32.CloseHandle(snapshot)


def _job_name(pid):
    """The name of the job of one process: its identity, so a reused process id can never name another process's job.

    The name is in the ``Local`` namespace, this login session's own. Every program the layer starts is started by a
    process that is itself in that session -- the server starts the host, the host starts the agent's programs -- so
    the whole family of a server is in one session and one namespace.
    """
    return "Local\\qorqut-" + identity(int(pid))


def _create_job(name):
    """Create the job of that name, with the limit that ends everything it holds when its last handle closes."""
    job = kernel32.CreateJobObjectW(None, name)
    if not job:
        raise _last_error("A job object for the new process cannot be created")
    limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                            ctypes.byref(limits), ctypes.sizeof(limits)):
        error = _last_error("The job object cannot be given its limits")
        kernel32.CloseHandle(job)
        raise error
    return job


def _assign_job(process):
    """Put a started program in the job named after its identity; raise when that cannot be done."""
    job = _create_job(_job_name(process.pid))
    try:
        # The handle the start made for the program carries every right a job assignment needs.
        if not kernel32.AssignProcessToJobObject(job, process._handle):
            raise _last_error("The new process cannot be placed in its job object")
    except BaseException:
        kernel32.CloseHandle(job)
        raise
    return job


def _resume(pid):
    """Let the one suspended thread of a new program run; raise when that cannot be done.

    A program created suspended has exactly one thread, the one the start suspended, and it is the only thread a
    program has before it runs anything, so finding the thread of that process is finding that one.
    """
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot in (INVALID_HANDLE_VALUE, -1):
        raise _last_error("Cannot list the threads of this computer")
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(_THREADENTRY32)
        thread = None
        found = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if int(entry.th32OwnerProcessID) == int(pid):
                thread = int(entry.th32ThreadID)
                break
            entry = _THREADENTRY32()
            entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            found = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    if thread is None:
        raise OSError("The one thread of the new process cannot be found")
    handle = kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, thread)
    if not handle:
        raise _last_error("The one thread of the new process cannot be opened")
    try:
        if kernel32.ResumeThread(handle) == 0xFFFFFFFF:
            raise _last_error("The new process cannot be resumed")
    finally:
        kernel32.CloseHandle(handle)


class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2), ("UniqueProcessId", ctypes.c_size_t),
                ("Reserved3", ctypes.c_void_p)]


# Where the 64-bit layout keeps what this module reads. The process structure of a 32-bit process on a 64-bit system is
# reached through the same numbers; a 32-bit system is refused before anything is read.
_PEB_PARAMETERS = 0x20          # PEB -> RTL_USER_PROCESS_PARAMETERS
_PARAMETERS_SIZE = 0x00         # RTL_USER_PROCESS_PARAMETERS -> MaximumLength, the block's own length in bytes
_PARAMETERS_FLAGS = 0x08        # RTL_USER_PROCESS_PARAMETERS -> Flags
_PARAMETERS_NORMALIZED = 0x00000001   # the texts in the block are addresses the process itself wrote
_CURRENT_DIRECTORY = 0x38       # RTL_USER_PROCESS_PARAMETERS -> CURDIR.DosPath
_COMMAND_LINE = 0x70            # RTL_USER_PROCESS_PARAMETERS -> CommandLine
_ENVIRONMENT = 0x80             # RTL_USER_PROCESS_PARAMETERS -> Environment
_UNICODE_STRING_BYTES = 16
_MAXIMUM_TEXT = 0x10000         # a command line or an environment block larger than this is refused, not guessed

ntdll.NtQueryInformationProcess.restype = ctypes.c_long
ntdll.NtQueryInformationProcess.argtypes = (wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
                                            ctypes.POINTER(wintypes.ULONG))
kernel32.ReadProcessMemory.restype = wintypes.BOOL
kernel32.ReadProcessMemory.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                       ctypes.POINTER(ctypes.c_size_t))
kernel32.GetProcessTimes.restype = wintypes.BOOL
kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
STILL_ACTIVE = 259
kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
kernel32.LocalFree.restype = ctypes.c_void_p


def _supported_layout():
    """Whether this machine keeps a process in the layout this module reads."""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise UnsupportedSystem("Reading another process needs the 64-bit layout of this system")
    if platform.machine().lower() not in ("amd64", "x86_64"):
        raise UnsupportedSystem("Reading another process is supported on x86-64 only")


def _open_for_reading(pid):
    """A handle to read another process's own structures from."""
    _supported_layout()
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if handle:
        return handle
    number = ctypes.get_last_error()
    if number == ERROR_INVALID_PARAMETER:
        raise ProcessLookupError(int(pid))
    if number == ERROR_ACCESS_DENIED:
        raise PermissionError("Cannot read process " + str(int(pid)))
    raise OSError(number, ctypes.FormatError(number))


def _read_remote(handle, address, size):
    """Read another process's memory at an address, or raise ``OSError`` when the page cannot be read."""
    buffer = ctypes.create_string_buffer(max(1, int(size)))
    read = ctypes.c_size_t(0)
    if not kernel32.ReadProcessMemory(handle, ctypes.c_void_p(address), buffer, len(buffer), ctypes.byref(read)):
        raise OSError(ctypes.get_last_error(), ctypes.FormatError(ctypes.get_last_error()).strip()
                      or "Cannot read the memory of the process")
    return buffer.raw[:read.value]


def _pointer(handle, address):
    return int.from_bytes(_read_remote(handle, address, ctypes.sizeof(ctypes.c_void_p)), "little")


def _parameters(handle):
    """The address of the block holding a process's command line, folder and environment."""
    basic = _PROCESS_BASIC_INFORMATION()
    returned = wintypes.ULONG(0)
    status = ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic),
                                             ctypes.byref(returned))
    if status:
        raise OSError(status, "Cannot read the process structure")
    return _pointer(handle, basic.PebBaseAddress + _PEB_PARAMETERS)


# A block that is still being written -- a process just started, or a runtime that rewrites its own -- answers a read of
# the half-written part with "only part of a ReadProcessMemory request was completed" (ERROR_PARTIAL_COPY, 299).
_ERROR_PARTIAL_COPY = 299
_READ_ATTEMPTS = 5
_READ_PAUSE = 0.02


def _from_the_block(handle, read):
    """One of a process's own texts, read again from the block while the block is still being written.

    A process that has just started can be found with its block half-written, and a runtime that rewrites its own block
    at start (the MSYS one rewrites its current folder) can be caught in the middle of it. The whole read is taken again
    from the process's own structure, not only the piece that failed, with a short pause between attempts. A read that
    keeps failing is raised as it is, and a process that has ended stays a missing one where the handle says so."""
    for attempt in range(_READ_ATTEMPTS):
        try:
            return read(_parameters(handle))
        except OSError as error:
            if error.errno != _ERROR_PARTIAL_COPY or attempt == _READ_ATTEMPTS - 1:
                raise
            time.sleep(_READ_PAUSE)


def _normalized(handle, base):
    """Whether the process has converted its block: read before the text it is asked for, every time."""
    return bool(int.from_bytes(_read_remote(handle, base + _PARAMETERS_FLAGS, 4), "little") & _PARAMETERS_NORMALIZED)


def _address_of(handle, base, value, normalized):
    """Where a text the block names starts: the block itself, until the process has converted it to an address.

    A process that was just started can still carry the block its parent wrote, where every text is named by its offset
    from the block's start; the process's own start converts those to addresses one by one and sets the normalized bit
    after the last. Reading an offset as an address is what answers "only part of a ReadProcessMemory request was
    completed". ``normalized`` is the bit as it was read before ``value``: once set it stays set, so the value is an
    address. While it was clear the conversion may be under way, so the value itself says which it is: an offset lies
    inside the block's own length, and an address the process wrote lies at or past the block's start."""
    if not value or normalized:
        return value
    size = int.from_bytes(_read_remote(handle, base + _PARAMETERS_SIZE, 4), "little")
    return base + value if value < size else value


def _unicode_string(handle, base, offset):
    """One counted text of a process's own block, decoded as UTF-16."""
    normalized = _normalized(handle, base)
    block = _read_remote(handle, base + offset, _UNICODE_STRING_BYTES)
    length = int.from_bytes(block[0:2], "little")
    maximum = int.from_bytes(block[2:4], "little") or length
    pointer = _address_of(handle, base, int.from_bytes(block[8:16], "little"), normalized)
    if not pointer or not length:
        return ""
    if length > _MAXIMUM_TEXT or maximum > _MAXIMUM_TEXT:
        raise OSError("A text of the process is larger than this layer reads")
    return _read_remote(handle, pointer, length).decode("utf-16-le", "replace")


def _environment_entries(handle, base, *, strict):
    """The environment block of a process, one entry at a time, up to its own end of two empty entries."""
    normalized = _normalized(handle, base)
    pointer = _address_of(handle, base, _pointer(handle, base + _ENVIRONMENT), normalized)
    if not pointer:
        return []
    data = b""
    while len(data) < _MAXIMUM_TEXT:
        try:
            data += _read_remote(handle, pointer + len(data), 4096)
        except OSError:
            break
        end = data.find(b"\x00\x00\x00\x00")
        if end >= 0 and end % 2 == 0:
            data = data[:end]
            break
    if not data:
        return []
    text = data.decode("utf-16-le", "strict" if strict else "replace")
    return [entry for entry in text.split("\x00") if entry]


def _command_line_words(text):
    """One command line split into its arguments the way the system splits them."""
    if not text:
        return []
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int(0)
    argv = shell32.CommandLineToArgvW(text, ctypes.byref(count))
    if not argv:
        raise OSError(ctypes.get_last_error(), "Cannot read the command line of the process")
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        ctypes.WinDLL("kernel32").LocalFree(argv)


def darwin():
    return False


def fields(pid, terminal=False):
    raise UnsupportedSystem("Windows has no process stat fields like the Linux and macOS versions")


def cmdline(pid):
    """The command line of another process, as the arguments the system split it into."""
    return cmdline_parts(pid)


def cmdline_parts(pid):
    """The command line of another process, one argument at a time."""
    handle = _open_for_reading(pid)
    try:
        return _command_line_words(_from_the_block(handle, lambda base: _unicode_string(handle, base, _COMMAND_LINE)))
    finally:
        kernel32.CloseHandle(handle)


def cmdline_contains(pid, needle):
    """Whether that text appears in the command line of the process; ``bytes`` are compared as they are."""
    words = cmdline_parts(pid)
    if isinstance(needle, bytes):
        return needle in " ".join(words).encode("utf-8", "surrogatepass")
    return str(needle) in " ".join(words)


def cwd(pid):
    """The current folder of another process."""
    handle = _open_for_reading(pid)
    try:
        text = _from_the_block(handle, lambda base: _unicode_string(handle, base, _CURRENT_DIRECTORY))
    finally:
        kernel32.CloseHandle(handle)
    if text.startswith("\\??\\"):
        text = text[4:]
    return Path(text)


def environ(pid):
    """The environment of another process, undecodable text replaced."""
    return _environment_of(pid, strict=False)


def environ_strict(pid):
    """The environment of another process, decoded strictly as the release worker read it."""
    return _environment_of(pid, strict=True)


def _environment_of(pid, *, strict):
    handle = _open_for_reading(pid)
    try:
        entries = _from_the_block(handle, lambda base: _environment_entries(handle, base, strict=strict))
    finally:
        kernel32.CloseHandle(handle)
    return dict(entry.split("=", 1) for entry in entries if "=" in entry)


def user_id():
    """The account this process runs as, as the security identifier that names it on this system."""
    return _account_of(kernel32.GetCurrentProcess())


def effective_user_id():
    """The account this process acts as; this system does not keep a second one for an ordinary process."""
    return _account_of(kernel32.GetCurrentProcess())


def _account_of(process):
    """The security identifier of a process's own token."""
    advapi32 = _tokens()
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "Cannot read the account of the process")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise OSError(ctypes.get_last_error(), "Cannot read the account of the process")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, 1, buffer, needed.value, ctypes.byref(needed)):
            raise OSError(ctypes.get_last_error(), "Cannot read the account of the process")
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise OSError(ctypes.get_last_error(), "Cannot name the account of the process")
        try:
            return text.value
        finally:
            _free_memory(text)
    finally:
        kernel32.CloseHandle(token)


def _tokens():
    """The account calls with their shapes set once, so a handle is never passed to them as a C integer."""
    global _advapi32
    if _advapi32 is None:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                 ctypes.POINTER(wintypes.DWORD))
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        _advapi32 = advapi32
    return _advapi32


def _free_memory(pointer):
    """Release a block the system allocated; LocalFree belongs to kernel32, not to advapi32."""
    kernel32.LocalFree(ctypes.c_void_p(pointer) if isinstance(pointer, int) else pointer)


def fields_as_given(pid):
    raise UnsupportedSystem("Windows has no process stat fields like the Linux and macOS versions")


def is_zombie_as_given(pid):
    return is_zombie(pid)


def open_links(pid):
    raise FileNotFoundError(2, "Windows has no /proc descriptor table", f'/proc/{int(pid)}/fd')


def uids(pid):
    """The account that owns a process, as ``(security identifier,)``; this system has no user numbers."""
    handle = _open_process(pid)
    try:
        return (_account_of(handle),)
    finally:
        kernel32.CloseHandle(handle)


def namespace_id(pid=None):
    """Windows has one local process-id namespace, as macOS does: a process id is unique on this machine, so the
    identity of this boot is what tells its ids from another system's."""
    return 'windows:' + boot_id()


def namespace_pids():
    """Windows has one local namespace, so a pid read inside another namespace is found nowhere here."""
    return {}


def owns_listener(pid, port, address=None):
    raise UnsupportedSystem("This first Windows version does not read the listening sockets of another process")


def owned(root, *, exclude=()):
    """The processes of one folder: a program that lies under it, or one told the folder in its environment.

    A process of another account cannot be read here, so it is skipped: nothing of this installation belongs to another
    account on Windows."""
    root = Path(root)
    excluded = {os.getpid(), *map(int, exclude)}
    ours = user_id()
    found = []
    for pid in pids():
        if pid <= 0 or pid in excluded:
            continue
        try:
            if ours not in uids(pid) or is_zombie(pid):
                continue
            before = identity(pid)
            selected = exe(pid).is_relative_to(root) or environ(pid).get("QORQUT_FOLDER_ROOT") == str(root)
            if identity(pid) != before:
                raise OSError("Process identity changed during ownership inspection")
        except (ProcessLookupError, FileNotFoundError):
            continue
        except (PermissionError, OSError):
            continue
        if selected:
            found.append({"pid": pid, "identity": before})
    return found


def start_token(pid):
    """The start time of that exact process, so a reused id can be told from it.

    A process that has ended is gone for a caller even while this system still holds its process object for an open
    handle, so the exit code is asked first."""
    handle = _open_process(pid)
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise _last_error("Cannot read the process state")
        if code.value != STILL_ACTIVE:
            raise ProcessLookupError(int(pid))
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
            raise _last_error("Cannot establish the process start time")
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return str(ticks // 10)  # microseconds, as the macOS version reports them
    finally:
        kernel32.CloseHandle(handle)


def is_zombie(pid):
    """Whether the process has ended but is still addressable through a handle.

    Windows keeps a process object alive while a handle to it is open -- this layer's own job object holds one -- so an
    ended process can still be opened and asked about, and was reported as running to every caller that checks
    liveness. Its exit code answers the question instead: anything but ``STILL_ACTIVE`` means it has ended, as a child
    that is not yet reaped reports on Unix. A process that is gone raises ``ProcessLookupError``, as it does there."""
    handle = _open_process(pid)
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise _last_error("Cannot read the process state")
        return code.value != STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def pid_identity(pid):
    if is_zombie(pid):
        raise ProcessLookupError(int(pid))
    return f'{int(pid)}:{start_token(pid)}'


@lru_cache(maxsize=1)
def _boot_time():
    information = _SYSTEM_TIMEOFDAY_INFORMATION()
    returned = wintypes.ULONG(0)
    status = ntdll.NtQuerySystemInformation(3, ctypes.byref(information), ctypes.sizeof(information),
                                            ctypes.byref(returned))
    if status != 0:
        raise OSError("Cannot establish the kernel boot identity")
    return information.BootTime


def boot_id_plain():
    """This system's boot identity; the first Windows version has one form of it."""
    return boot_id()


def boot_id():
    return str(_boot_time())


@lru_cache(maxsize=1)
def _windows_machine_id():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "MachineGuid")
        return str(uuid.UUID(value))
    except (OSError, ValueError) as exc:
        raise OSError("Cannot establish the host platform identity") from exc


def machine_id():
    return _windows_machine_id()


def identity(pid):
    return boot_id() + ':' + start_token(pid)


def name(pid):
    try:
        return _process_table()[int(pid)][1]
    except KeyError:
        raise ProcessLookupError(int(pid)) from None


def exe(pid):
    handle = _open_process(pid)
    try:
        capacity = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(capacity.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(capacity)):
            raise _last_error("Cannot inspect the program of the process")
        return Path(buffer.value)
    finally:
        kernel32.CloseHandle(handle)


def parent_pid(pid):
    try:
        return _process_table()[int(pid)][0]
    except KeyError:
        raise ProcessLookupError(int(pid)) from None


def pids():
    return list(_process_table())


def process_group(pid):
    """A process group in the sense a Unix signal reaches does not exist on Windows; the job object is what a stop
    reaches, so this first version says so instead of guessing."""
    raise UnsupportedSystem("This first Windows version cannot read the process group of a process")


def foreground_group(pid):
    """A terminal keeping one process group in front of the others is a Unix terminal form, and Windows has no such
    terminal to read here; this first version says so instead of guessing."""
    raise UnsupportedSystem("This first Windows version cannot read a terminal's foreground process group")


def session_id(pid):
    """A Windows session is a login session, not the terminal one a process was started in, so this first version says
    so instead of guessing."""
    raise UnsupportedSystem("This first Windows version cannot read the terminal session of a process")


def register_after_fork(callback):
    """Windows has no fork, so a child never inherits this process's state and there is nothing to register."""
    return None


def _windows_folder():
    """The Windows folder, as Windows names it rather than this process's environment."""
    function = kernel32.GetSystemWindowsDirectoryW
    function.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    function.restype = wintypes.UINT
    size = function(None, 0)
    if not size:
        raise OSError(ctypes.get_last_error(), "The system cannot name its own folder")
    buffer = ctypes.create_unicode_buffer(size)
    if not function(buffer, size):
        raise OSError(ctypes.get_last_error(), "The system cannot name its own folder")
    return buffer.value


def _with_windows_folder(environment):
    """An explicit environment for a child, carrying the folder Windows keeps its own programs in.

    A program started without ``SYSTEMROOT`` cannot load its socket layer, and Windows answers ``WinError 10106``: a
    Python child fails at once, in the import that opens a socket. The folder is Windows's own answer and never this
    process's environment, which a caller may leave out or a user may change. An environment a caller gave is copied,
    never changed, and a child that inherits this process's environment is given nothing. Unix names no such folder
    and adds nothing."""
    if environment is None:
        return None
    merged = dict(environment)
    present = {str(name).upper() for name in merged}      # Windows reads environment names in any case
    for name in ("SYSTEMROOT", "WINDIR"):
        if name not in present:
            merged[name] = _windows_folder()
    return merged


def start_in_background(argv, **options):
    """Start a program detached inside a job object, so stopping the job stops everything it starts.

    The program is created suspended, placed in its job, and only then let run, so a child it starts at once cannot
    escape the job. The job ends every process it holds when it is closed, so the handle travels with the process
    object. A program that cannot be placed in its job or let run is ended, so a start either runs inside its job or
    it failed.
    """
    outlive = bool(options.pop("outlive_caller", False))
    options.pop('start_new_session', None)  # the job object carries the detachment on Windows
    options['creationflags'] = options.get('creationflags', 0) | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    options['creationflags'] |= CREATE_SUSPENDED
    options['env'] = _with_windows_folder(options.get('env'))
    process = subprocess.Popen(argv, **options)
    try:
        if not outlive:                     # a process asked to outlive its caller is started without a job
            process._qorqut_job = _assign_job(process)
        _resume(process.pid)
    except BaseException:
        process.kill()
        process.wait()
        raise
    return process


class Conversation:
    """A bounded byte conversation with a program this layer started, over its three pipes.

    Windows cannot select on pipes, so two reader threads take the program's output as it comes while ``send`` writes
    its input and waits for the write to finish, all within the same deadline; ``expect`` reads one line of that
    output, ``finish`` closes the input, waits for the program to end and requires a clean end, and ``abort`` writes
    the caller's own abort message when the caller gives up. A failure raises ``PipeExchange`` with its ``reason``, so
    the caller answers in its own words. ``close`` releases the pipes and the program, and is safe to call twice."""

    def __init__(self, command, *, env=None, timeout=30, output_bound=65536):
        self._process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, env=_with_windows_folder(env), bufsize=0)
        self._deadline = time.monotonic() + timeout
        self._bound = output_bound
        self._output, self._errors = bytearray(), bytearray()
        self._condition = threading.Condition()
        self._passed_bound = False
        self._readers = [threading.Thread(target=self._read, args=(self._process.stdout, self._output), daemon=True),
                         threading.Thread(target=self._read, args=(self._process.stderr, self._errors), daemon=True)]
        self._closed = False
        for reader in self._readers:
            reader.start()

    def _timed_out(self):
        return PipeExchange('timeout', 'the program conversation ran out of time')

    def _read(self, stream, buffer):
        """Take the program's output as it comes, until it ends its pipe or the buffer passes its bound."""
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                with self._condition:
                    if not self._passed_bound:          # keep draining a program past the bound, but stop keeping it
                        buffer.extend(chunk)
                        if len(buffer) > self._bound:
                            self._passed_bound = True
                    self._condition.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self._condition:
                self._condition.notify_all()

    def _check(self):
        """Refuse a stream that passed its bound; called with the condition held."""
        if self._passed_bound:
            raise PipeExchange('bound', 'the program output passed its bound')

    def _wait(self):
        """Wait for the next change, or refuse when the deadline passed; called with the condition held."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise self._timed_out()
        self._condition.wait(remaining)

    def _running_readers(self):
        return any(reader.is_alive() for reader in self._readers)

    def send(self, data):
        """Write ``data`` to the program's input, and refuse when that cannot be done within the deadline."""
        done, failure = [], []

        def writer():
            try:
                written = memoryview(data)
                while written:
                    count = self._process.stdin.write(written)
                    written = written[count:]
                self._process.stdin.flush()
            except (OSError, ValueError) as error:
                failure.append(error)
            finally:
                with self._condition:
                    done.append(True)
                    self._condition.notify_all()

        threading.Thread(target=writer, daemon=True).start()
        with self._condition:
            while not done:
                self._wait()
            self._check()
        if failure:
            raise failure[0]

    def expect(self, line):
        """Read one line of the program's output and require it to be ``line``."""
        with self._condition:
            while b'\n' not in self._output:
                self._check()
                if self._process.poll() is not None and not self._running_readers():
                    raise PipeExchange('ended', 'the program ended before its acknowledgement')
                self._wait()
            found, _, rest = self._output.partition(b'\n')
            self._output[:] = rest
        if found != line:
            raise PipeExchange('acknowledgement', 'the program answered something else')

    def abort(self, data):
        """Write the caller's abort message to a program that is still running, and say nothing if it cannot be."""
        if self._process.poll() is None:
            try:
                written = memoryview(data)
                while written:
                    count = self._process.stdin.write(written)
                    written = written[count:]
                self._process.stdin.flush()
            except (OSError, ValueError):
                pass

    def finish(self):
        """Close the program's input, read what is left and require it to have ended cleanly."""
        try:
            self._process.stdin.close()
        except (OSError, ValueError):
            pass
        with self._condition:
            while self._running_readers():
                self._check()
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise self._timed_out()
                self._condition.wait(min(remaining, 0.05))
            self._check()
        if self._process.wait(timeout=max(0.01, self._deadline - time.monotonic())) != 0 or self._output or self._errors:
            raise PipeExchange('dirty', 'the program did not finish cleanly')

    def close(self):
        """Release the pipes and the program, in the order the Unix half uses.

        A program still running gets its input closed and one second to end by itself before it is killed, and the
        reader threads are joined before the pipes they read are closed."""
        if self._closed:
            return
        self._closed = True
        if self._process.poll() is None:
            try:
                self._process.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                self._process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        for reader in self._readers:
            reader.join(timeout=5)
        for stream in (self._process.stdin, self._process.stdout, self._process.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_exception):
        self.close()


def converse(command, *, env=None, timeout=30, output_bound=65536):
    """Start a program and talk to it over its pipes, bounded by ``timeout`` and by ``output_bound`` per stream."""
    return Conversation(command, env=env, timeout=timeout, output_bound=output_bound)


_ERROR_BROKEN_PIPE = 109
_WAIT_STEP = 0.01


class OutputWaiter:
    """Whether one output pipe of a program this layer started has something to read.

    Windows cannot wait on a pipe in ``select``, so this asks ``PeekNamedPipe`` how many bytes are waiting, in short
    steps, until there are some or the time passes. A pipe whose other end closed answers true, so the next read
    returns ``b""`` as it does at the end on the other systems."""

    def __init__(self, stream):
        self._handle = msvcrt.get_osfhandle(stream.fileno())
        self._available = ctypes.c_ulong()
        self._closed = False

    def _waiting_bytes(self):
        """How many bytes the pipe holds, or None when its other end has closed."""
        handle = wintypes.HANDLE(self._handle)
        if not kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(self._available), None):
            error = ctypes.get_last_error()
            if error == _ERROR_BROKEN_PIPE:
                return None
            raise ctypes.WinError(error)
        return self._available.value

    def wait(self, timeout):
        """True when a read will not block: there is data, or the writer has closed its end."""
        if self._closed:
            return False
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            waiting = self._waiting_bytes()
            if waiting is None or waiting > 0:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(_WAIT_STEP, remaining))

    def close(self):
        """Release the wait; the pipe belongs to the caller, so nothing of it is closed here."""
        self._closed = True


def output_waiter(stream):
    """A waiter for one output stream of a program this layer started; ``close`` releases it."""
    return OutputWaiter(stream)


class OpenFile(namedtuple('OpenFile', 'name path device inode')):
    """One file a process holds open: its handle's name, what it is open on and that file's identity."""


def open_files(pid):
    raise UnsupportedSystem("This first Windows version does not list the files another process holds open")


def opened_for_writing(pid, descriptor):
    raise UnsupportedSystem("This first Windows version does not read how another process opened a file")






def process_token():
    """This process's identity as plain text: the computer's name, the process id and its start time."""
    try:
        start = start_token(os.getpid())
    except OSError:
        start = ''
    return f'{socket.gethostname()}:{os.getpid()}:{start}'


def token_alive(token):
    """False only when the process a token names is known to be gone on this computer; anything unreadable counts as
    alive."""
    if not token:
        return True
    try:
        host, pid_text, start = token.rsplit(':', 2)
        pid = int(pid_text)
    except ValueError:
        return True
    if host != socket.gethostname():
        return True
    try:
        current = start_token(pid)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return not start or current == start


def terminate_process(process, *, group=True):
    """Ask ``process`` to stop. Windows has no gentle signal, so a client is expected to be asked through its own
    channel first; this version can only end the process and its job."""
    if process.poll() is not None:
        return
    job = getattr(process, '_qorqut_job', None)
    if job is not None:
        stop_process_group(process)
        return
    try:
        process.terminate()
    except OSError:
        pass


def kill_process(process, *, group=True):
    """Stop ``process`` and, with ``group``, everything the job object holds."""
    if process.poll() is not None:
        return
    if getattr(process, '_qorqut_job', None) is not None:
        stop_process_group(process)
        return
    try:
        process.kill()
    except OSError:
        pass


def _end_named_job(pid):
    """End the job named after this process, when one exists and holds it; False when there is none to end.

    The process's identity is read first, so the name is the one a live process of that identity has, and a reused
    process id names nothing: its job would carry a different identity. The job is then opened by that name, and the
    process is checked to be in it before anything ends, so a name that exists for another reason ends nothing.
    """
    try:
        name = _job_name(pid)
        handle = _open_process(int(pid))
    except OSError:
        return False
    job = kernel32.OpenJobObjectW(JOB_OBJECT_QUERY | JOB_OBJECT_TERMINATE, False, name)
    if not job:
        kernel32.CloseHandle(handle)
        return False
    try:
        member = wintypes.BOOL()
        if not kernel32.IsProcessInJob(handle, job, ctypes.byref(member)):
            raise _last_error("Whether the process is in its job object cannot be read")
        if not member:
            return False
        if not kernel32.TerminateJobObject(job, 1):
            raise _last_error("The job object of the process cannot be ended")
        return True
    finally:
        kernel32.CloseHandle(job)
        kernel32.CloseHandle(handle)


def terminate_process_group(pid):
    """End the process ``pid`` stands for, and everything in its job when this layer gave it one.

    Windows has no gentle signal and no signal that reaches a group: what a Unix process group is here is the job
    object the layer starts a program in, named after that program's identity, so a caller that has only the process
    id reads its identity through this layer, opens the job of that name and ends it once it has checked that the
    process is in it. Where no such job exists -- a process this layer did not start -- this ends that one process.
    """
    if _end_named_job(pid):
        return
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        pass


def kill_process_group(pid):
    """End the process ``pid`` stands for; see ``terminate_process_group`` for what this first version can reach."""
    terminate_process_group(pid)


def terminate_pid(pid):
    """Windows has no gentle signal to send to one process, so this first version refuses instead of guessing."""
    raise UnsupportedSystem("Windows has no gentle signal for one process")


def kill_pid(pid):
    """End exactly this process. Windows has no signal of its own here, so this first version ends it."""
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        pass


def wait_for_exit_without_reaping(pid):
    """This first Windows version cannot watch a child's exit without reaping it, so the caller waits as usual."""
    return False


def _identified_alive(pid, expected_identity):
    """The exact process (boot identity and start time) still exists and is not a zombie."""
    try:
        return identity(pid) == expected_identity and not is_zombie(pid)
    except (OSError, ValueError, IndexError, TypeError):
        return False


def stop_identified_process(pid, expected_identity, *, term_wait=3.0, kill_wait=2.0) -> bool:
    """Stop exactly the process ``pid`` whose identity is ``expected_identity``; a first version, not hardened.

    Windows has no gentle signal, so ``terminate_process_group`` ends that one process; the waits only watch the
    identity. The identity is checked before the call, so a reused process id is never touched. Returns True when it
    was running and is gone, False when it was not (or not that process)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or not expected_identity or \
            not _identified_alive(pid, expected_identity):
        return False
    terminate_process_group(pid)
    deadline = time.monotonic() + term_wait
    while time.monotonic() < deadline:
        if not _identified_alive(pid, expected_identity):
            return True
        time.sleep(0.05)
    return not _identified_alive(pid, expected_identity)


def ask_to_reload(process):
    """Never asked: Windows has no signal for it, so a program reads its configuration at its next start."""
    return False


def ignore_hangup():
    """Nothing to ignore: Windows has no hang-up signal, so a process started from a console is not ended with it.
    The Unix call sets a signal handler here; this answers by the platform having nothing to hang up on."""
    return None


def stop_process_group(process, *, grace=2.0, even_when_ended=False):
    """Stop a process started by this layer and every process in its job.

    Windows has no gentle signal, so a client is expected to be asked to close through its own channel first. The job
    then ends every process it holds at once, and nothing it started survives it.

    ``even_when_ended`` asks the job to be ended although the process itself has already exited, for the same reason
    as on Unix: a caller's loop signals the group whether or not its leader is still there.
    """
    if process.poll() is not None and not even_when_ended:
        return
    job = getattr(process, '_qorqut_job', None)
    if job is None:
        raise UnsupportedSystem("Windows can stop only a process that this layer started in a job object")
    try:
        if not kernel32.TerminateJobObject(job, 1):
            raise _last_error("The job object of the process cannot be ended")
        try:
            process.wait(timeout=grace)
        except (OSError, subprocess.TimeoutExpired):
            pass
    finally:
        process._qorqut_job = None
        kernel32.CloseHandle(job)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    one = sub.add_parser('identity'); one.add_argument('pid', type=int)
    group = sub.add_parser('owned')
    group.add_argument('root')
    group.add_argument('--exclude-pid', type=int, action='append', default=[])
    args = parser.parse_args(argv)
    try:
        if args.command == 'identity':
            if is_zombie(args.pid):
                return 3
            print(identity(args.pid))
        else:
            print(json.dumps(owned(args.root, exclude=args.exclude_pid)))
        return 0
    except (ProcessLookupError, FileNotFoundError):
        return 3 if args.command == 'identity' else 1
    except (OSError, ValueError, IndexError, UnsupportedSystem) as exc:
        print('Process inspection unavailable: ' + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())