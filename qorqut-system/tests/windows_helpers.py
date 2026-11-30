"""What the Windows tests share: a second process, a junction, a file another process holds open, and the access
rules of a file read from its own security settings.

Importing this module does not touch the system: everything that is Windows-only imports its system module inside the
function that runs it, and the tests that use it run on Windows only.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import time

WINDOWS = sys.platform == "win32"

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
SE_DACL_PROTECTED = 0x1000
TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_ERROR_INSUFFICIENT_BUFFER = 122
_SDDL_REVISION_1 = 1

# The principals a private file keeps on Windows, as Windows itself sets up an application data folder: the user,
# the system account and the administrators group (open decision 3 of the plan).
SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
EVERYONE_SID = "S-1-1-0"


# --------------------------------------------------------------------------------------------------- another process

def child(script, *arguments, env=None):
    """Start a second Python process that runs ``script`` and can import the layer, for a test that needs two."""
    environment = dict(os.environ if env is None else env)
    path = [part for part in sys.path if part]
    environment["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(path + environment.get("PYTHONPATH", "").split(os.pathsep)))
    return subprocess.Popen([sys.executable, "-c", script, *[str(argument) for argument in arguments]],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=environment)


def wait_for_line(process, expected, timeout=20.0):
    """Wait until the child prints ``expected``; fail with its own error text when it ends first."""
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        line = process.stdout.readline()
        if line:
            seen.append(line.strip())
            if line.strip() == expected:
                return
        elif process.poll() is not None:
            break
        else:
            time.sleep(0.01)
    _error, text = process.communicate(timeout=1)
    raise AssertionError(f"the second process did not print {expected!r}; it printed {seen} and wrote {text.strip()}")


HOLD = """
import os, sys, time
handle = os.open(sys.argv[1], os.O_RDWR)
print("held", flush=True)
time.sleep(float(sys.argv[2]))
os.close(handle)
"""


def hold_open(path, seconds=3.0):
    """Start a second process that opens ``path`` and keeps it open, as another program may hold a file.

    Windows needs the handle closed again before a file can be renamed over or removed, so this is what a caller sees
    when another program holds the file for a moment.
    """
    process = child(HOLD, path, seconds)
    wait_for_line(process, "held")
    return process


def close_child(process):
    """End a helper process and collect its output, so no test leaves one behind."""
    if process.poll() is None:
        process.kill()
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass


# ---------------------------------------------------------------------------------------------------- links

def make_junction(link, target):
    """Make ``link`` a junction to the folder ``target``; junctions need no administrator rights."""
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    return result.returncode == 0


def short_name(path):
    """The 8.3 name of ``path`` as the volume writes it, or ``None`` when this volume keeps no short names."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetShortPathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    kernel32.GetShortPathNameW.restype = wintypes.DWORD
    needed = kernel32.GetShortPathNameW(str(path), None, 0)
    if not needed:
        return None
    buffer = ctypes.create_unicode_buffer(needed)
    written = kernel32.GetShortPathNameW(str(path), buffer, needed)
    if not written:
        return None
    return buffer.value


# ------------------------------------------------------------------------------------- access rules of a file

class _ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]


class _ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [("Header", _ACE_HEADER), ("Mask", wintypes.DWORD), ("SidStart", wintypes.DWORD)]


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                ("AclBytesFree", wintypes.DWORD)]


class _TOKEN_USER_SID(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


def _advapi32():
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.GetNamedSecurityInfoW.argtypes = (wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                          ctypes.POINTER(ctypes.c_void_p))
    api.GetNamedSecurityInfoW.restype = wintypes.DWORD
    api.GetSecurityDescriptorControl.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
                                                 ctypes.POINTER(wintypes.DWORD))
    api.GetSecurityDescriptorControl.restype = wintypes.BOOL
    api.GetAce.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
    api.GetAce.restype = wintypes.BOOL
    api.GetAclInformation.argtypes = (ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int)
    api.GetAclInformation.restype = wintypes.BOOL
    api.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    api.ConvertSidToStringSidW.restype = wintypes.BOOL
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG))
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    api.SetFileSecurityW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    api.SetFileSecurityW.restype = wintypes.BOOL
    api.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    api.OpenProcessToken.restype = wintypes.BOOL
    api.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD))
    api.GetTokenInformation.restype = wintypes.BOOL
    return api


def _free(pointer):
    """Release a block the system allocated; LocalFree belongs to kernel32, not to advapi32."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree(pointer)


def _sid_text(api, sid):
    text = wintypes.LPWSTR()
    if not api.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        _free(text)


def user_sid():
    """The security identifier of the account this process runs as."""
    api = _advapi32()
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(ctypes.windll.kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        api.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        if not api.GetTokenInformation(token, _TOKEN_USER, buffer, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _sid_text(api, ctypes.cast(buffer, ctypes.POINTER(_TOKEN_USER_SID)).contents.Sid)
    finally:
        ctypes.windll.kernel32.CloseHandle(token)


def access_rules(path):
    """A file's own access rules: its owner, whether its access list is protected, and each entry.

    Each entry is ``(sid, mask, ace type, ace flags)``; a mask is the access the entry allows or denies. The five
    answers the call returns each need their own pointer: one pointer handed to all five positions makes every answer
    the same, and the access list then reads as the security descriptor itself.
    """
    api = _advapi32()
    owner, group, dacl, sacl, descriptor = (ctypes.c_void_p() for _ in range(5))
    status = api.GetNamedSecurityInfoW(str(path), SE_FILE_OBJECT,
                                       DACL_SECURITY_INFORMATION | 0x00000001,  # DACL and owner
                                       ctypes.byref(owner), ctypes.byref(group), ctypes.byref(dacl),
                                       ctypes.byref(sacl), ctypes.byref(descriptor))
    if status:
        raise OSError(status, "the access rules of the file cannot be read")
    try:
        control, revision = wintypes.WORD(0), wintypes.DWORD(0)
        if not api.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        entries = []
        if dacl:
            size = _ACL_SIZE_INFORMATION()
            if not api.GetAclInformation(dacl, ctypes.byref(size), ctypes.sizeof(size), 2):
                raise ctypes.WinError(ctypes.get_last_error())
            for index in range(size.AceCount):
                ace = ctypes.c_void_p()
                if not api.GetAce(dacl, index, ctypes.byref(ace)):
                    raise ctypes.WinError(ctypes.get_last_error())
                header = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
                allowed = ctypes.cast(ace, ctypes.POINTER(_ACCESS_ALLOWED_ACE)).contents
                sid = ctypes.c_void_p(ctypes.addressof(allowed) + _ACCESS_ALLOWED_ACE.SidStart.offset)
                entries.append((_sid_text(api, sid), allowed.Mask, header.AceType, header.AceFlags))
        return {"owner": _sid_text(api, owner) if owner else None,
                "protected": bool(control.value & SE_DACL_PROTECTED),
                "entries": entries}
    finally:
        _free(descriptor)


def set_access(path, sddl):
    """Write the access list of a file from its description in text, as another account's rules would look."""
    api = _advapi32()
    descriptor = ctypes.c_void_p()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, _SDDL_REVISION_1,
                                                                    ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not api.SetFileSecurityW(str(path), DACL_SECURITY_INFORMATION, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _free(descriptor)


def allow_everyone_read(path):
    """Give every account read access to a file or folder, and nothing on it is inherited."""
    set_access(path, "D:P(A;;GR;;;" + EVERYONE_SID + ")")


def allow_everyone_read_inside(path):
    """Let every account read what is created inside a folder, the way a shared parent folder hands rules down.

    The owner keeps full control, as the user of a folder made 0755 does on Unix, so the test can still write the
    files it is about to share."""
    set_access(path, "D:P(A;OICI;FA;;;" + user_sid() + ")(A;OICI;GR;;;" + EVERYONE_SID + ")")


def owner_is(path, sid_text):
    """Whether the file is owned by that security identifier; used to prove a file is not ours."""
    return access_rules(path)["owner"] == sid_text


def file_identity(path):
    """The volume and file number of a path, so a test can say that two names are one file."""
    info = os.stat(path)
    return info.st_dev, info.st_ino


def private_temporary_folder(name):
    """A folder under the current user's profile for a private file test, which is where a private folder may live."""
    profile = os.environ.get("USERPROFILE")
    if not profile:
        raise RuntimeError("this test needs the user's profile folder")
    root = Path(profile) / "QorqutLayerTests" / name
    root.mkdir(parents=True, exist_ok=True)
    return root
