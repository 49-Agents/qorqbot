"""A file's access list for the Windows tests: one other account named on it, and this user still in control.

A test that breaks a file's privacy on Unix does it with a mode (`chmod`). Windows keeps no mode bits, and the same
statement is a line in the file's access list, which is what this writes. Only the tests use it: the product writes
access lists through the system layer alone.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import sys

from qorqut_system import private_files

WINDOWS = sys.platform == "win32"

DACL_SECURITY_INFORMATION = 0x00000004
SDDL_REVISION_1 = 1
# Add a file or a folder, and remove one: what a 0500 folder withholds from its owner.
ADDING_FILES = "0x46"
EVERYONE_SID = "S-1-1-0"
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
MAX_TOKEN_USER_BYTES = 1024


def _advapi32():
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG))
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    api.SetFileSecurityW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    api.SetFileSecurityW.restype = wintypes.BOOL
    api.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    api.ConvertSidToStringSidW.restype = wintypes.BOOL
    api.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    api.OpenProcessToken.restype = wintypes.BOOL
    api.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD))
    api.GetTokenInformation.restype = wintypes.BOOL
    return api


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    return kernel32


def user_sid():
    """The security identifier of the account this process runs as."""
    api, kernel32 = _advapi32(), _kernel32()
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        api.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(max(needed.value, MAX_TOKEN_USER_BYTES))
        if not api.GetTokenInformation(token, TOKEN_USER_CLASS, buffer, len(buffer), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        # The token's user is a SID and its length, and the SID is the first thing in the answer.
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
    finally:
        kernel32.CloseHandle(token)
    text = wintypes.LPWSTR()
    if not api.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        kernel32.LocalFree(text)


def set_access(path, sddl):
    """Set ``path``'s own access list from ``sddl``, as a mode is set on Unix; the list above it does not reach it."""
    api, kernel32 = _advapi32(), _kernel32()
    descriptor = ctypes.c_void_p()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, SDDL_REVISION_1,
                                                                    ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not api.SetFileSecurityW(str(path), DACL_SECURITY_INFORMATION, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.LocalFree(descriptor)


def deny_adding_files(path):
    """The rule a 0500 folder has on Unix, written as Windows reads it: this user may not add a file or folder to it.

    The refusal comes first, because the system reads the rules in order and stops once everything asked for is granted;
    it names the folder alone, so the files in it keep the rules they have.
    """
    set_access(path, "D:P(D;OICI;" + ADDING_FILES + ";;;" + user_sid() + ")(A;OICI;FA;;;" + user_sid() + ")")


def withhold_writing(case, folder, attempt):
    """Make the folder a copy is written in one this user may not write, as ``0o500`` does on Unix.

    On Windows the attempt folder itself is made private through the layer and given the refusal: the product seals a
    folder it makes as private with a list of its own, so a refusal on the folder above never reaches the copy.
    """
    if not WINDOWS:
        folder.mkdir(mode=0o500)
        case.addCleanup(folder.chmod, 0o700)
        return
    private_files.make_private_directory(folder, parents=True)
    private_files.make_private_directory(attempt)
    deny_adding_files(attempt)
    case.addCleanup(private_files.make_private_directory, attempt)


def access_text(path):
    """A file's own access rules as text, read through the layer the product reads them with."""
    security = private_files.stat_folder(path)._security
    if not security:
        return "its rules could not be read"
    entries = ", ".join(f"{sid} {'allow' if grants else 'deny'} {mask:#010x}"
                        for sid, mask, grants in security["entries"])
    return f"owner {security['owner']}, protected {security['protected']}, rules [{entries}]"


def why_writing_allowed(path):
    """Why a folder did not keep a test out: the rules it has, and what a file and a folder this test made in it did."""
    path = Path(path)
    if not WINDOWS:
        return f"its mode is {stat.S_IMODE(path.stat().st_mode):04o}"
    rules = access_text(path)
    answers = []
    for name, make, undo in (("a file", lambda probe: probe.write_bytes(b""), lambda probe: probe.unlink()),
                             ("a folder", lambda probe: probe.mkdir(), lambda probe: probe.rmdir())):
        probe = path / ("probe-" + name.split()[1])
        try:
            make(probe)
        except OSError as error:
            answers.append(f"this test could not add {name} to it: {error}")
            continue
        try:
            undo(probe)
        except OSError:
            pass
        answers.append(f"this test could add {name} to it")
    return rules + "; " + "; ".join(answers)


def let_everyone_read(path):
    """Let every account read ``path``, with this user keeping full control as the owner of a 0755 folder does.

    The list is protected, so the rules above it do not reach the file. It is what a mode of 0644 or 0755 means on
    Unix, and it is enough to make a private file or folder not private on Windows.
    """
    set_access(path, "D:P(A;;FA;;;" + user_sid() + ")(A;;GR;;;" + EVERYONE_SID + ")")


def open_to_others(path, mode):
    """Give ``path`` the access ``mode`` (such as 0o644 or 0o755) gives on Unix, so it is no longer private."""
    if WINDOWS:
        let_everyone_read(path)
    else:
        os.chmod(path, mode)


def assert_private(case, path, mode):
    """Assert that ``path`` has ``mode`` (0o600 for a file, 0o700 for a folder).

    Windows keeps no modes: there the same statement is an access list that names this user alone, read through the
    layer the product reads it with."""
    if WINDOWS:
        case.assertTrue(private_files.is_private_and_mine(private_files.stat_folder(path)), access_text(path))
    else:
        case.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode)