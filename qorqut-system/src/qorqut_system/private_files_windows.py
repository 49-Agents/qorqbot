"""Owner-private files on Windows.

Windows has no mode bits and no calls relative to an open folder, so this version does three things instead.

**It opens by handle.** Every file and folder is opened with ``FILE_FLAG_OPEN_REPARSE_POINT``, so a symbolic link or a
junction at the name is opened as itself and refused, never followed. What was opened is then compared with what was
asked for: the final path of the handle must lie in the folder the caller opened and its last part must be exactly the
name that was asked for. That comparison is also what refuses the tricks this file system plays: a name in another case,
the short 8.3 name, and a name with a trailing dot or space all reach the same file under another spelling, and a name
holding a colon reaches an alternate data stream. A device name (``CON``, ``NUL``, ...) is refused before the system can
open a device instead of a file.

**It judges privacy by the file's own access rules.** A folder or file is private when this user owns it and its access
list names nobody but this user, the system account and the administrators group, which is how Windows itself sets up a
user's application data folder. "Set private" writes that list as a protected list, so the rules of the folder above no
longer reach the file. A list that could not be read in full is never taken as private, as this user's alone or as
writable by nobody else: an answer nothing proves is the answer that refuses.

**It retries a replacement.** Another program may hold a file open for a moment, and Windows refuses to rename over or
remove a file that is open without delete sharing. A replacement writes beside the file, flushes it, and retries the
rename a few times.

A folder has no flush on Windows; a created file is flushed through its own handle. A path longer than the 260
characters older Windows versions allowed is written in the extended form (``\\\\?\\``), so it needs no machine setting.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import errno
import io
from functools import lru_cache
import os
from pathlib import Path
import secrets
import shutil
import stat
import struct
import tempfile
import time

from .errors import PrivateFileError

DIRECTORY_MODE = 0o700
FILE_MODE = 0o600
REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
FILE_ATTRIBUTE_DIRECTORY = 0x10

# How a replacement waits for a file another program holds open for a moment.
REPLACE_RETRIES = 10
REPLACE_FIRST_WAIT = 0.05

SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
CREATOR_OWNER_SID = "S-1-3-0"                 # names the file's own owner, whoever that is

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_GENERIC_ALL = 0x10000000
_MAXIMUM_ALLOWED = 0x02000000
_READ_CONTROL = 0x00020000
_FILE_READ_ATTRIBUTES = 0x00000080
_FILE_EXECUTE = 0x00000020
_FILE_BASIC_INFO = 0                      # the information class of FILE_BASIC_INFO
_FILE_BASIC_INFO_RECORD = 36              # four 64-bit times and the attributes
_FILE_BASIC_INFO_LENGTH = 40              # ... laid out with the attributes padded to eight bytes
_FILETIME_EPOCH = 116444736000000000      # 1601-01-01 in the 100-nanosecond steps a file time counts in
_FILE_WRITE_DATA = 0x00000002
_FILE_APPEND_DATA = 0x00000004
_FILE_WRITE_EA = 0x00000010
_FILE_WRITE_ATTRIBUTES = 0x00000100
_DELETE = 0x00010000
_WRITE_DAC = 0x00040000
_WRITE_OWNER = 0x00080000
_FILE_SHARE_ALL = 0x00000007                # read, write and delete: a holder never deadlocks a replacement
_OPEN_EXISTING = 3
_CREATE_NEW = 1
_CREATE_ALWAYS = 2
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000     # a folder may be opened as an object of its own
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000   # open a link itself, never what it points at
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ACCESS_DENIED = 5
_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33
_ERROR_HANDLE_EOF = 38                          # a read that starts at or past the end of the file
_ERROR_ALREADY_EXISTS = 183
_ERROR_FILE_EXISTS = 80
_ERROR_DELETE_PENDING = 303
_ERROR_INVALID_PARAMETER = 87

# Replacing a name through a handle: ``FileRenameInfoEx`` replaces the destination even while it is open.
_FILE_RENAME_INFO_EX = 22
_FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x00000001
_FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x00000002

# Reaching a folder by its own identity: the file number a handle reported, on the volume it reported.
_FILE_ID_TYPE_FILE_ID_64 = 0

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SE_DACL_PROTECTED = 0x1000
_SDDL_REVISION_1 = 1
_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_ACL_SIZE_INFORMATION = 2

# The access entries the notes below read exactly: the simple allow and deny forms, and their object forms, whose
# identifier follows the object type names instead of lying where the simple form has it.
_ALLOWED_ACE = 0
_DENIED_ACE = 1
_ALLOWED_OBJECT_ACE = 5
_DENIED_OBJECT_ACE = 6
_OBJECT_TYPE_PRESENT = 0x1
_INHERITED_OBJECT_TYPE_PRESENT = 0x2

# Every right that lets its holder write, delete or change the rules of a file; these are what "writable by others"
# means. Read and execute rights are not among them, so an entry that only lets others read stays harmless.
_WRITE_ACCESS = (_FILE_WRITE_DATA | _FILE_APPEND_DATA | _FILE_WRITE_EA | _FILE_WRITE_ATTRIBUTES | _DELETE
                 | _WRITE_DAC | _WRITE_OWNER | _GENERIC_WRITE | _GENERIC_ALL | _MAXIMUM_ALLOWED)

# The names Windows reads as a device instead of a file, whatever extension follows them.
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
_RESERVED_NAMES |= {f"COM{number}" for number in range(1, 10)}
_RESERVED_NAMES |= {f"LPT{number}" for number in range(1, 10)}

_kernel32 = _advapi32 = None


def _refuse(message):
    return PrivateFileError(message)


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]


class _ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [("Header", _ACE_HEADER), ("Mask", wintypes.DWORD), ("SidStart", wintypes.DWORD)]


class _ACL_SIZE(ctypes.Structure):
    _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD), ("AclBytesFree", wintypes.DWORD)]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [("dwFileAttributes", wintypes.DWORD), ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME), ("ftLastWriteTime", wintypes.FILETIME),
                ("dwVolumeSerialNumber", wintypes.DWORD), ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD), ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD)]


class _FILE_ID_UNION(ctypes.Union):
    _fields_ = [("FileId", ctypes.c_longlong), ("ObjectId", ctypes.c_byte * 16), ("ExtendedFileId", ctypes.c_byte * 16)]


class _FILE_ID_DESCRIPTOR(ctypes.Structure):
    """The identity a folder is reached by: the kind, and the file number the volume gave it."""

    _anonymous_ = ("Value",)
    _fields_ = [("dwSize", wintypes.DWORD), ("Type", ctypes.c_int), ("Value", _FILE_ID_UNION)]


class _OVERLAPPED(ctypes.Structure):
    """The offset a single read or write starts at, in place of the moved file position the handle shares."""

    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]


def _api():
    """The two libraries and the shapes of the calls this module makes, set up once."""
    global _kernel32, _advapi32
    if _kernel32 is not None:
        return _kernel32, _advapi32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.POINTER(_SecurityAttributes), wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetFinalPathNameByHandleW.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION))
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandleEx.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                      wintypes.DWORD)
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.OpenFileById.argtypes = (wintypes.HANDLE, ctypes.POINTER(_FILE_ID_DESCRIPTOR), wintypes.DWORD,
                                      wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    kernel32.OpenFileById.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    # LocalFree is the memory manager of kernel32; advapi32 does not export it on every Windows version.
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.ReadFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                  ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.ReOpenFile.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)
    kernel32.ReOpenFile.restype = wintypes.HANDLE
    kernel32.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
    kernel32.FlushFileBuffers.restype = wintypes.BOOL
    kernel32.SetEndOfFile.argtypes = (wintypes.HANDLE,)
    kernel32.SetEndOfFile.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    advapi32.GetSecurityInfo.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                         ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                         ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                         ctypes.POINTER(ctypes.c_void_p))
    advapi32.GetSecurityInfo.restype = wintypes.DWORD
    advapi32.GetNamedSecurityInfoW.argtypes = (wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                               ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                               ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                               ctypes.POINTER(ctypes.c_void_p))
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.SetNamedSecurityInfoW.argtypes = (wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                               ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetSecurityDescriptorControl.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
                                                      ctypes.POINTER(wintypes.DWORD))
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                                                   ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL))
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = (ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int)
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG))
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD))
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    _kernel32, _advapi32 = kernel32, advapi32
    return _kernel32, _advapi32


def _error(path):
    """The error the system raised, as the error type the call sites expect."""
    number = ctypes.get_last_error()
    message = ctypes.FormatError(number).strip() or "the system refused the request"
    if number in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
        return FileNotFoundError(number, message, str(path))
    if number in (_ERROR_ALREADY_EXISTS, _ERROR_FILE_EXISTS):
        return FileExistsError(number, message, str(path))
    if number in (_ERROR_ACCESS_DENIED, _ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION, _ERROR_DELETE_PENDING):
        return PermissionError(number, message, str(path))
    return OSError(number, message, str(path))


def _native(path):
    """The extended form of an absolute path, so a path longer than 260 characters needs no machine setting."""
    text = str(path)
    if text.startswith("\\\\?\\"):
        return text
    text = os.path.abspath(text)
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _plain(native_path):
    """The ordinary form of a path that may be written in the extended form."""
    if native_path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + native_path[8:]
    if native_path.startswith("\\\\?\\"):
        return native_path[4:]
    return native_path


def _same(left, right):
    """Whether two paths name the same path, whatever their case and their extended form."""
    return os.path.normcase(_plain(str(left))) == os.path.normcase(_plain(str(right)))


def _same_folder(left, right):
    """Whether two spellings name the same folder, by the identity the system gives each file.

    One folder can be spelled two ways that no amount of comparing text brings together: the name a caller writes may
    be the short 8.3 form while the handle that was opened reports the long one, which is what a deep path under a
    user's profile runs into. The volume and file number of the two folders answer the question exactly."""
    try:
        first, second = os.stat(_native(left)), os.stat(_native(right))
    except OSError:
        return False
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _handle_path(handle):
    """The final path of an open handle, in the ordinary form."""
    kernel32, _ = _api()
    needed = kernel32.GetFinalPathNameByHandleW(handle, None, 0, 0)
    if not needed:
        raise _error("a file")
    buffer = ctypes.create_unicode_buffer(needed + 1)
    if not kernel32.GetFinalPathNameByHandleW(handle, buffer, needed + 1, 0):
        raise _error("a file")
    return _plain(buffer.value)


def _handle_index(handle):
    """The volume, the file number and the attributes of an open handle."""
    kernel32, _ = _api()
    information = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(information)):
        raise _error("a file")
    return (information.dwVolumeSerialNumber,
            (information.nFileIndexHigh << 32) | information.nFileIndexLow,
            information.dwFileAttributes)


def _handle_for(fd):
    """The system handle behind a descriptor this process holds."""
    import msvcrt
    return msvcrt.get_osfhandle(fd)


def _descriptor(handle, flags):
    """A descriptor for an open handle, for the callers that read and write through a file object.

    The C runtime a descriptor belongs to translates every line break it is given and hands the descriptor to a program
    this process starts, unless it is told otherwise: the bytes a caller reads and writes must be the file's own, as
    they are on Unix, and the descriptor must not be inherited. Both are set here, once, for every descriptor the
    layer hands out."""
    import msvcrt
    descriptor = msvcrt.open_osfhandle(handle, flags | getattr(os, "O_BINARY", 0))
    os.set_inheritable(descriptor, False)
    return descriptor


def _free(pointer):
    """Release a block the system allocated for one of the calls above."""
    _api()[0].LocalFree(pointer)


def _close(handle):
    if handle not in (None, _INVALID_HANDLE):
        _api()[0].CloseHandle(handle)


# ------------------------------------------------------------------------------------------------ names and paths

def _checked_name(name):
    """A name inside a folder, refused when Windows would read it as something other than that name.

    A name is a relative path of one or more components, as the Unix half lets the system resolve it: a caller that
    unpacks a build names each file by its place in it. The components are joined onto the folder's own opened path, and
    every one is checked on its own: a leading separator or a parent component would name something outside the folder,
    an empty or single-dot component names the same thing twice, and a stream, a trailing dot or space, or a device name
    is never what the caller meant."""
    if not isinstance(name, str) or not name or name[0] in ("/", "\\"):
        raise _refuse("Invalid private file name")
    parts = [part for part in name.replace("/", "\\").split("\\") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise _refuse("Invalid private file name")
    for part in parts:
        if ":" in part:
            raise _refuse("A private file name may not name a stream")
        if part != part.rstrip(" ."):
            raise _refuse("A private file name may not end with a dot or a space")
        if part.split(".")[0].upper() in _RESERVED_NAMES:
            raise _refuse("A private file name may not be a device name")
    return "\\".join(parts)


class Folder:
    """An opened folder: every later access is relative to it.

    Windows has no calls relative to an open folder, so this holds the folder's path, the final path of the handle it was
    opened with, and that handle's file number. Every later operation opens the folder again and refuses it when either
    no longer matches, which is what stops a folder that was swapped for a junction in the meantime.

    A folder that was opened through a link keeps that meaning when it is opened again, as the Unix half keeps the
    descriptor it opened: the root a caller was given may be a link, and the names below it are still never followed.
    """

    def __init__(self, path, final, index, follow_link=False):
        self.path = Path(path)
        self._final = final
        self._index = index
        self._follow_link = follow_link

    def close(self):
        """Nothing is held open between two operations."""

    def __repr__(self):
        return f"Folder({str(self.path)!r})"


def _takes_a_folder(function):
    """A folder position takes what the Unix half takes: an opened ``Folder``, or a path, opened here and closed after.

    The Unix half accepts both for every operation inside a folder, so a caller written once works on either system.
    Nothing changes for a caller that already holds the folder.

    A base path follows links exactly as it does on Unix, because that is what the Unix half does with a path; the name
    the operation reads or writes inside it is never followed on either system. The three operations that give a path a
    meaning of its own -- ``stat_folder``, ``scan_folder`` and ``walk_entries`` -- are not wrapped and keep their own
    path branches, and neither is ``read_link``, which reads the link itself."""
    def wrapper(folder, *args, **kwargs):
        if not isinstance(folder, (str, bytes, os.PathLike)):
            return function(folder, *args, **kwargs)
        opened = open_folder(folder, follow_link=True)     # a base path follows links, as it does on Unix
        try:
            return function(opened, *args, **kwargs)
        finally:
            opened.close()
    wrapper.__name__ = function.__name__
    wrapper.__doc__ = function.__doc__
    return wrapper


@contextmanager
def _opened_folder(value):
    """A second folder position a caller may give as a path: opened here, following a link at its base as Unix does.

    The Unix half takes a path in every folder position, so a caller that gives the other folder of a rename or a link
    by its path works on either system. A caller that already holds the folder is passed on as it is, so nothing
    changes for it, and what was opened here is closed after."""
    if not isinstance(value, (str, bytes, os.PathLike)):
        yield value
        return
    opened = open_folder(value, follow_link=True)
    try:
        yield opened
    finally:
        opened.close()


def scan_folder(folder):
    """The folder's entries as the system's own directory entries.

    Windows lists a folder by its path, which the opened folder carries, so the entries are the same objects the Unix
    half returns and a walk reads their kinds the same way."""
    if isinstance(folder, Folder):
        folder = _verified(folder)
        return os.scandir(folder.path)
    return os.scandir(folder)


@_takes_a_folder
def duplicate_folder(folder):
    """The same folder a second time.

    Windows keeps nothing open between two operations, so the second handle is the same path, final path and file
    number: a walk that closes its own leaves the caller's exactly as it was."""
    folder = _verified(folder)
    return Folder(folder.path, folder._final, folder._index, folder._follow_link)


def _folder_path(folder, name=None):
    if isinstance(folder, int):
        raise _refuse("A folder passed as a descriptor has no Windows version")
    base = folder.path if isinstance(folder, Folder) else Path(folder)
    return base / name if name is not None else Path(base)


def _open_folder(folder, name=None, *, follow_link=False):
    """Open a folder by handle and refuse a link or a junction where the folder belongs.

    A link where a folder belongs, and a file where one belongs, are refused with what the Unix call answers for the same
    case: ``ELOOP`` for the link, ``ENOTDIR`` for the file. A caller that handles ``OSError`` there needs no second
    handler for this system."""
    kernel32, _ = _api()
    path = _folder_path(folder, name)
    flags = _FILE_FLAG_BACKUP_SEMANTICS
    if not follow_link:
        flags |= _FILE_FLAG_OPEN_REPARSE_POINT
    handle = kernel32.CreateFileW(_native(path), _FILE_READ_ATTRIBUTES, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                                  _FILE_ATTRIBUTE_NORMAL | flags, None)
    if handle in (None, _INVALID_HANDLE):
        raise _error(path)
    try:
        volume, number, attributes = _handle_index(handle)
        if not follow_link and attributes & REPARSE_POINT:
            raise OSError(errno.ELOOP, "A private directory must be a real directory, not a symlink", str(path))
        if not attributes & FILE_ATTRIBUTE_DIRECTORY:
            raise NotADirectoryError(errno.ENOTDIR, "A private folder is not a folder", str(path))
        return handle, _handle_path(handle), (volume, number)
    except BaseException:
        _close(handle)
        raise


def _verified(folder):
    """Open the folder again and refuse it when it is no longer the folder that was opened."""
    if not isinstance(folder, Folder):
        raise _refuse("An operation inside a folder needs the folder that was opened")
    handle, final, index = _open_folder(folder, follow_link=folder._follow_link)
    _close(handle)
    if not _same(final, folder._final) or index != folder._index:
        raise _refuse("The folder was replaced while it was open")
    return folder


def _inside_folder(folder, name, final):
    """Whether an open handle's final path is exactly that name in the folder that was opened.

    The last component must be the name that was asked for, in the case that was asked for: the file system answers with
    the case it stored, and a name in another case, or an 8.3 short name, is not the name the caller asked for. The
    folders above it must be the folders that were named, whatever spelling either side is in -- a name may reach
    through several of them, and the system may answer with a path spelled otherwise."""
    expected, final = Path(folder._final) / name, Path(final)
    return final.name == Path(name).name and _same(_native(final.parent), _native(expected.parent))


# ---------------------------------------------------------------------------------------------------- access rules

@lru_cache(maxsize=1)
def _user_sid():
    """The security identifier of the account this process runs as."""
    kernel32, advapi32 = _api()
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise _error("this process's token")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(max(needed.value, 16))
        if not advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, buffer, len(buffer), ctypes.byref(needed)):
            raise _error("this process's token")
        return _sid_text(ctypes.cast(buffer, ctypes.POINTER(_TOKEN_USER)).contents.Sid)
    finally:
        kernel32.CloseHandle(token)


def _sid_text(sid):
    advapi32 = _api()[1]
    text = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise _error("a security identifier")
    try:
        return text.value
    finally:
        _free(text)


def _ace(pointer):
    """One access entry of a file's list: the identifier it names, its rights, and whether it grants them.

    Only the simple allow and deny forms and their object forms are read exactly, each with the identifier at the
    place its own form puts it. Any other form, or one too short for its own form, raises: the note that holds it is
    then incomplete instead of guessed at. A deny entry grants nothing, so it never makes a file less private.
    """
    ace_type, _flags, size = struct.unpack("<BBH", ctypes.string_at(pointer, 4))
    if ace_type in (_ALLOWED_ACE, _DENIED_ACE):
        offset = 8
    elif ace_type in (_ALLOWED_OBJECT_ACE, _DENIED_OBJECT_ACE):
        object_flags, = struct.unpack("<I", ctypes.string_at(pointer + 8, 4))
        offset = 12
        if object_flags & _OBJECT_TYPE_PRESENT:
            offset += 16
        if object_flags & _INHERITED_OBJECT_TYPE_PRESENT:
            offset += 16
    else:
        raise ValueError("an access entry of a type this version does not parse")
    if size < offset + 8:
        raise ValueError("an access entry does not hold the identifier its form asks for")
    mask, = struct.unpack("<I", ctypes.string_at(pointer + 4, 4))
    grants = ace_type in (_ALLOWED_ACE, _ALLOWED_OBJECT_ACE)
    return _sid_text(ctypes.c_void_p(pointer + offset)), mask, grants


def _security_of(*, path=None, handle=None):
    """A file's owner and its access list, as the file's own security settings hold them.

    ``None`` means the settings could not be read at all, which does not mean that nobody may read the file. The note
    also says whether the list is null (everyone, full access) or empty (nobody), and whether every entry was read
    exactly: an entry that could not be read is not proof that nobody else may write, so the checks below refuse
    instead of trusting it.
    """
    advapi32 = _api()[1]
    owner, group, dacl, sacl, descriptor = (ctypes.c_void_p() for _ in range(5))
    information = _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
    if handle is not None:
        status = advapi32.GetSecurityInfo(handle, _SE_FILE_OBJECT, information, ctypes.byref(owner),
                                          ctypes.byref(group), ctypes.byref(dacl), ctypes.byref(sacl),
                                          ctypes.byref(descriptor))
    else:
        status = advapi32.GetNamedSecurityInfoW(str(_native(path)), _SE_FILE_OBJECT, information,
                                                ctypes.byref(owner), ctypes.byref(group), ctypes.byref(dacl),
                                                ctypes.byref(sacl), ctypes.byref(descriptor))
    if status:
        return None
    try:
        control, revision = wintypes.WORD(0), wintypes.DWORD(0)
        protected = False
        if advapi32.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            protected = bool(control.value & _SE_DACL_PROTECTED)
        entries, complete = [], True
        if dacl.value:
            size = _ACL_SIZE()
            if not advapi32.GetAclInformation(dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION):
                complete = False
            else:
                for position in range(size.AceCount):
                    ace = ctypes.c_void_p()
                    if not advapi32.GetAce(dacl, position, ctypes.byref(ace)):
                        complete = False
                        continue
                    try:
                        entries.append(_ace(ace.value))
                    except (OSError, ValueError):
                        complete = False
        return {"owner": _sid_text(owner) if owner.value else None, "protected": protected,
                "null": not dacl.value, "complete": complete, "entries": entries}
    finally:
        _free(descriptor)


def _security_private(security):
    """Whether an access list names nobody but this user, the system account and the administrators.

    A list that could not be read in full is not private, and neither is a null one that lets everyone in; an empty one
    lets nobody in and stays private. Only allow entries grant, so a deny entry never makes a file less private."""
    if not security or not security["complete"] or security["null"]:
        return False
    allowed = {_user_sid(), SYSTEM_SID, ADMINISTRATORS_SID}
    return all(sid in allowed for sid, _mask, grants in security["entries"] if grants)


class _Noted:
    """A stat of this layer: the system's own stat, and what was read about the file's own access rules.

    A plain stat of Windows holds no owner and no access list, so every operation here returns this instead: the same
    answers as a stat, with the security settings kept beside them for the questions about privacy.
    """

    __slots__ = ("_info", "_security", "_path")

    def __init__(self, info, security=None, path=None):
        self._info = info
        self._security = security
        self._path = str(path) if path is not None else None

    def __getattr__(self, name):
        try:
            info = object.__getattribute__(self, "_info")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(info, name)

    def __getitem__(self, index):
        return tuple(self._info)[index]

    def __iter__(self):
        return iter(tuple(self._info))

    def __len__(self):
        return len(tuple(self._info))

    def __eq__(self, other):
        return tuple(self._info) == tuple(getattr(other, "_info", other))

    def __hash__(self):
        return hash(tuple(self._info))

    def __repr__(self):
        return repr(self._info)


def _note(info, *, path=None, handle=None, read_security=True):
    """A stat of this layer, with the file's access rules read through its path or its handle."""
    security = None
    if read_security:
        try:
            security = _security_of(path=path, handle=handle)
        except OSError:
            security = None
    return _Noted(info, security, path)


def _security_of_stat(info):
    return object.__getattribute__(info, "_security") if isinstance(info, _Noted) else None


def _is_link(info):
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & REPARSE_POINT)


# -------------------------------------------------------------------------------------------------------- opening

def _open_handle(path, *, access, disposition, flags=0):
    """Open a path by handle and return the handle; a link at the name is opened as itself, never followed."""
    kernel32, _ = _api()
    handle = kernel32.CreateFileW(_native(path), access, _FILE_SHARE_ALL, None, disposition,
                                  _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT | flags, None)
    if handle in (None, _INVALID_HANDLE):
        raise _error(path)
    return handle


def _open_entry(folder, name, *, access, disposition):
    """Open a name in a verified folder, refusing a link and refusing a name the file system rewrote."""
    name = _checked_name(name)
    _verified(folder)
    path = _folder_path(folder, name)
    handle = _open_handle(path, access=access, disposition=disposition)
    try:
        if _handle_index(handle)[2] & REPARSE_POINT:
            raise OSError(errno.ELOOP, "A private file must be a real file, not a symlink", str(path))
        final = _handle_path(handle)
        if not _inside_folder(folder, name, final):
            raise _refuse("The file that was opened is not the file that was asked for")
        return handle, Path(final)
    except BaseException:
        _close(handle)
        raise


# ---------------------------------------------------------------------------------------------------- the operations

def open_folder(folder, name=None, *, create=False, mode=DIRECTORY_MODE, follow_link=False):
    """Open a folder for relative access, creating it (with its parents) private when asked.

    ``name`` opens that folder inside an already opened one. ``follow_link`` opens the folder named by its own path even
    when that path is a symbolic link, for a root the caller already holds."""
    if name is not None and isinstance(folder, Folder):
        _verified(folder)
    path = _folder_path(folder, name)
    if create and not os.path.isdir(_native(path)):
        make_private_directory(path, parents=True)
    handle, final, index = _open_folder(path, follow_link=follow_link)
    _close(handle)
    return Folder(path, final, index, follow_link)


def _open_by_id(folder):
    """Open the folder that was opened, by its own file number, wherever its name is now.

    A ``Folder`` keeps a path, but its identity is the volume and file number its handle reported, and
    ``OpenFileById`` reaches that object after it was renamed -- which is what a descriptor keeps on Unix. A folder that
    was removed is no object any more, and the system answers ``FileNotFoundError``."""
    kernel32, _ = _api()
    volume, number = folder._index
    drive = os.path.splitdrive(folder._final)[0] + os.sep
    if not os.path.isabs(drive):
        raise _refuse("A private folder that is not on a drive cannot be reached again")
    volume_handle = kernel32.CreateFileW(_native(drive), 0, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                                         _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_BACKUP_SEMANTICS, None)
    if volume_handle in (None, _INVALID_HANDLE):
        raise _error(drive)
    try:
        descriptor = _FILE_ID_DESCRIPTOR(dwSize=ctypes.sizeof(_FILE_ID_DESCRIPTOR), Type=_FILE_ID_TYPE_FILE_ID_64)
        descriptor.FileId = number
        handle = kernel32.OpenFileById(volume_handle, ctypes.byref(descriptor), _FILE_READ_ATTRIBUTES,
                                       _FILE_SHARE_ALL, None, _FILE_FLAG_BACKUP_SEMANTICS)
        if handle in (None, _INVALID_HANDLE):
            if ctypes.get_last_error() == _ERROR_INVALID_PARAMETER and not os.path.lexists(_native(folder._final)):
                # A file number that named a removed folder no longer resolves, and the system calls that an incorrect
                # parameter; the plain answer a caller needs is that the folder is gone.
                raise FileNotFoundError(_ERROR_FILE_NOT_FOUND, "A private folder is no longer there", str(folder._final))
            raise _error(folder._final)
    finally:
        _close(volume_handle)
    return handle


def stat_folder(folder):
    """The identity of the folder that was opened, with its access rules; a descriptor is read as it is held.

    A ``Folder`` is reached by its own file number, so what it answers is the folder itself, as a descriptor keeps
    answering after the folder was renamed -- read-only: anything that writes through a folder that was replaced is
    refused before it happens."""
    if isinstance(folder, int):
        return _note(os.fstat(folder), handle=_handle_for(folder))
    if isinstance(folder, Folder):
        handle = _open_by_id(folder)
        try:
            final = _handle_path(handle)
            return _note(os.stat(_native(final)), path=Path(final))
        finally:
            _close(handle)
    path = Path(folder)
    return _note(os.lstat(_native(path)), path=path)


def _folder_parent_volume(folder):
    """The live volume of the parent of the folder that was opened.

    The folder is reached by its own file number and asked where it is now, so ``..`` read through a descriptor answers
    the same way as on Unix: a folder that moved gives the folder it moved into, and a name that now holds another
    folder changes nothing for the folder that was opened. A folder at a root has no other folder above it, so it
    answers its own volume, which is what ``..`` gives there too.

    Removing the folder is the one case where the answers differ: Unix still reads ``..`` through the descriptor it holds
    and names the parent, while a removed folder has no file number left to reach here, so this answers
    ``FileNotFoundError`` -- a refusal instead of a wrong answer."""
    if not isinstance(folder, Folder):
        raise _refuse("An operation inside a folder needs the folder that was opened")
    handle = _open_by_id(folder)
    try:
        final = _handle_path(handle)
    finally:
        _close(handle)
    return os.stat(_native(os.path.dirname(final) or final)).st_dev


@_takes_a_folder
def list_entries(folder):
    """The names in the open folder."""
    return os.listdir(_native(_verified(folder)._final))


def walk_entries(folder):
    """The names in the folder one at a time, so a caller that stops at its own bound does not list the rest.

    A path is opened here and closed when the caller stops reading, which a wrapper around a generator cannot do."""
    if not isinstance(folder, (str, bytes, os.PathLike)):
        scanned = os.scandir(_native(_verified(folder)._final))
        with scanned:
            for entry in scanned:
                yield entry.name
        return
    opened = open_folder(folder)
    try:
        yield from walk_entries(opened)
    finally:
        opened.close()


def changed_at(target, name=None):
    """When the file's own metadata last changed, in nanoseconds since the epoch.

    ``st_ctime`` is the creation time on this system; the change time is in the file's own record, which is read through
    the file's handle. ``target`` is an open file descriptor, a path, or a folder; with ``name`` it is that entry inside
    the folder."""
    if name is not None:
        path = _folder_path(target, name)
        handle = _open_handle(path, access=_FILE_READ_ATTRIBUTES, disposition=_OPEN_EXISTING)
        try:
            return _change_time(handle, path)
        finally:
            _close(handle)
    if isinstance(target, int):
        return _change_time(_handle_for(target), "a file")
    path = _folder_path(target)
    handle = _open_handle(path, access=_FILE_READ_ATTRIBUTES, disposition=_OPEN_EXISTING)
    try:
        return _change_time(handle, path)
    finally:
        _close(handle)


def _change_time(handle, path):
    """The change time of the file behind a handle, in nanoseconds since the epoch."""
    kernel32, _ = _api()
    record = ctypes.create_string_buffer(_FILE_BASIC_INFO_LENGTH)
    if not kernel32.GetFileInformationByHandleEx(handle, _FILE_BASIC_INFO, record, _FILE_BASIC_INFO_LENGTH):
        raise _error(path)
    _creation, _access, _write, changed, _attributes = struct.unpack(
        "<4qI", record.raw[:_FILE_BASIC_INFO_RECORD])
    return (changed - _FILETIME_EPOCH) * 100


@_takes_a_folder
def stat_entry(folder, name):
    """The identity of ``name`` inside the open folder, without following a final link."""
    name = _checked_name(name)
    _verified(folder)
    path = _folder_path(folder, name)
    info = os.lstat(_native(path))
    if getattr(info, "st_file_attributes", 0) & REPARSE_POINT:
        return _note(info, path=path, read_security=False)
    return _note(info, path=path)


@_takes_a_folder
def open_read(folder, name, *, nonblock=False):
    """Open a file inside the folder for reading.

    ``nonblock`` has no Windows form here: a caller that asks for it is given the ordinary open."""
    handle, _final = _open_entry(folder, name, access=_GENERIC_READ | _READ_CONTROL, disposition=_OPEN_EXISTING)
    return _descriptor(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))


def nonblocking_file_flag():
    """Nothing to add: opening a file here never waits for a peer."""
    return 0


def close_on_exec_flag():
    """Nothing to add: a descriptor the layer hands out is never inherited by a program this process starts."""
    return 0


def read_only_flags():
    """The flags for opening one regular file to read it.

    Windows has no waiting open of a file and no inherited handle from this call, so only the read access is asked."""
    return os.O_RDONLY | getattr(os, "O_BINARY", 0)


def _offset_in_parts(offset):
    """A 64-bit file offset as the two halves the system takes, refused when it points before the start."""
    if offset < 0:
        raise OSError(errno.EINVAL, "Invalid argument")
    return offset & 0xFFFFFFFF, (offset >> 32) & 0xFFFFFFFF


def _second_handle(descriptor, access):
    """A handle of its own on the file a descriptor holds, sharing it for reading, writing and deleting.

    The caller's handle is never sought, read or written: a program this process started can hold a copy of it, and
    its file position is shared with that copy, so moving it here would move where the caller's next read or write
    starts. This second handle has a position of its own and is closed after one operation."""
    kernel32, _ = _api()
    handle = kernel32.ReOpenFile(_handle_for(descriptor), access, _FILE_SHARE_ALL, 0)
    if handle in (None, _INVALID_HANDLE):
        raise _error("a private file")
    return handle


def read_at(descriptor, size, offset):
    """Up to ``size`` bytes of an opened file at ``offset``, leaving where the caller's next read starts as it was.

    A read that reaches the end of the file is short, and one that starts at or past it is empty."""
    low, high = _offset_in_parts(offset)
    if size < 0:
        raise OSError(errno.EINVAL, "Invalid argument")
    if size == 0:
        return b""
    kernel32, _ = _api()
    handle = _second_handle(descriptor, _GENERIC_READ)
    try:
        buffer = ctypes.create_string_buffer(size)
        overlapped = _OVERLAPPED(Offset=low, OffsetHigh=high)
        read = wintypes.DWORD(0)
        if not kernel32.ReadFile(handle, buffer, size, ctypes.byref(read), ctypes.byref(overlapped)):
            if ctypes.get_last_error() == _ERROR_HANDLE_EOF:
                return b""
            raise _error("a private file")
        return buffer.raw[:read.value]
    finally:
        _close(handle)


def write_at(descriptor, data, offset):
    """Write ``data`` to an opened file at ``offset``, leaving where the caller's next write starts as it was."""
    view = memoryview(data)
    _offset_in_parts(offset)
    if not view:
        return 0
    payload = bytes(view)
    kernel32, _ = _api()
    handle = _second_handle(descriptor, _GENERIC_WRITE)
    try:
        written = 0
        while written < len(payload):
            low, high = _offset_in_parts(offset + written)
            overlapped = _OVERLAPPED(Offset=low, OffsetHigh=high)
            moved = wintypes.DWORD(0)
            if not kernel32.WriteFile(handle, payload[written:], len(payload) - written,
                                      ctypes.byref(moved), ctypes.byref(overlapped)):
                raise _error("a private file")
            if not moved.value:
                raise OSError("The file accepted no data")
            written += moved.value
        return written
    finally:
        _close(handle)


@_takes_a_folder
def create_file(folder, name, *, mode=FILE_MODE):
    """Create a new file in the folder exclusively and return its open descriptor."""
    handle, final = _open_entry(folder, name, access=_GENERIC_WRITE, disposition=_CREATE_NEW)
    try:
        _adopt_security(final)
        return _descriptor(handle, os.O_WRONLY | getattr(os, "O_BINARY", 0))
    except BaseException:
        _close(handle)
        raise


@_takes_a_folder
def create_entry(folder, name, data, *, mode=FILE_MODE, sync=True):
    """Create a new file in the folder exclusively; an existing file is never replaced.

    ``name`` may be a relative path of more than one component, as on Unix, for a caller that unpacks a tree; the
    folders on the way must exist already and are never created here."""
    handle, final = _open_entry(folder, name, access=_GENERIC_WRITE, disposition=_CREATE_NEW)
    try:
        _adopt_security(final)
        _write_all(handle, data)
        if sync:
            _flush(handle)
    finally:
        _close(handle)


@_takes_a_folder
def replace_entry(folder, name, data, *, mode=FILE_MODE, sync=True, prefix=None, suffix="", token_bytes=8,
                  chmod=True):
    """Write a new file beside ``name``, flush it, then swap it in, retrying while another program holds the target."""
    name = _checked_name(name)
    _verified(folder)
    temporary = _folder_path(folder, (prefix or "." + name + ".") + secrets.token_hex(token_bytes) + suffix)
    try:
        handle = _open_handle(temporary, access=_GENERIC_WRITE, disposition=_CREATE_NEW)
        try:
            _adopt_security(temporary)
            _write_all(handle, data)
            if sync:
                _flush(handle)
        finally:
            _close(handle)
        _retry_rename(temporary, _folder_path(folder, name), replace=True)
    finally:
        try:
            os.unlink(_native(temporary))
        except OSError:
            pass


@_takes_a_folder
def ensure_entry(folder, name, *, mode=FILE_MODE):
    """Make sure a private file exists, keeping what a file that is there already holds."""
    name = _checked_name(name)
    _verified(folder)
    path = _folder_path(folder, name)
    try:
        info = os.lstat(_native(path))
    except FileNotFoundError:
        info = None
    if info is not None and getattr(info, "st_file_attributes", 0) & REPARSE_POINT:
        raise OSError(errno.ELOOP, "A private file must be a real file, not a symlink", str(path))
    handle = _open_handle(path, access=_GENERIC_READ | _GENERIC_WRITE, disposition=_OPEN_ALWAYS)
    try:
        final = _handle_path(handle)
        if not _inside_folder(folder, name, final):
            raise _refuse("The file that was opened is not the file that was asked for")
        _close(handle)
        handle = None
        if info is None:
            _adopt_security(Path(final))
    finally:
        _close(handle)


@_takes_a_folder
def append_entry(folder, name, data, *, mode=FILE_MODE):
    """Append to a file in the folder, creating it private when it is missing."""
    name = _checked_name(name)
    _verified(folder)
    created = not os.path.lexists(_native(_folder_path(folder, name)))
    handle, final = _open_entry(folder, name, access=_FILE_APPEND_DATA, disposition=_OPEN_ALWAYS)
    try:
        _write_all(handle, data)
        if created:
            _close(handle)
            handle = None
            _adopt_security(final)
    finally:
        _close(handle)


@_takes_a_folder
def remove_entry(folder, name, *, missing_ok=False):
    """Remove a file inside the folder."""
    name = _checked_name(name)
    _verified(folder)
    try:
        os.unlink(_native(_folder_path(folder, name)))
    except FileNotFoundError:
        if not missing_ok:
            raise


@_takes_a_folder
def sync_folder(folder):
    """Make written bytes durable. Windows does not flush a folder, so a folder is only verified; a file's own
    descriptor, which the Unix half hands to ``fsync``, is flushed through the handle it stands for."""
    if isinstance(folder, int):
        _flush(_handle_for(folder))
        return
    _verified(folder)


def sync_tree(path):
    """Make every file written under a folder durable, on a system that cannot flush a folder.

    Each file is flushed through a handle of its own: Windows has no call that flushes every file system at once, and it
    does not flush a folder. The rename that publishes the folder is what makes the folder's own entry durable."""
    folder = _native(path)
    if not os.path.isdir(folder):
        raise FileNotFoundError(2, "A folder to sync with its files is missing", str(path))
    for directory, _subfolders, names in os.walk(folder):
        for name in names:
            descriptor = os.open(os.path.join(directory, name), os.O_RDWR | os.O_BINARY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def is_mine(info):
    """Whether the stat names a file this user owns.

    A stat of this layer carries the file's own owner, so the owner is known. A stat taken elsewhere holds no owner at
    all on this system, and is refused rather than trusted: pass ``stat_folder`` or ``stat_entry`` instead."""
    security = _security_of_stat(info)
    return bool(security) and security["owner"] == _user_sid()


def is_private(info):
    """Whether a file's own access rules name nobody but this user, the system account and the administrators.

    A plain stat carries no access rules and no link's rules are read, so both answer no."""
    return _security_private(_security_of_stat(info))


def is_private_and_mine(info):
    """Whether a file is owned by this user and holds no access outside it."""
    return is_private(info) and is_mine(info)


def is_owner_only_writable(info):
    """Whether a file belongs to this user and nobody else may write it.

    Read access for other accounts is allowed, as on Unix. The rights that count are write, modify, delete, change the
    rules and full control, which are what an access entry may grant; a deny entry never grants anything. A list that
    could not be read in full, and a null list that lets everyone in, are not proof that nobody else may write.

    A rule for the creator owner names the file's own owner, which this check has just proved is this user, so it is
    this user's rule; a profile folder that hands its rules down writes one."""
    security = _security_of_stat(info)
    if not security or not security["complete"] or security["null"] or security["owner"] != _user_sid():
        return False
    allowed = {_user_sid(), SYSTEM_SID, ADMINISTRATORS_SID, CREATOR_OWNER_SID}
    return all(sid in allowed or not mask & _WRITE_ACCESS
               for sid, mask, grants in security["entries"] if grants)


def ownership_of(info):
    """The user and group that own a file; Windows names no group, so the second answer is ``None``."""
    security = _security_of_stat(info)
    if security is not None:
        return security["owner"], None
    return getattr(info, "st_uid", 0), getattr(info, "st_gid", 0)


def owner_of(info):
    """The user that owns the file a stat describes."""
    return ownership_of(info)[0]


def mode_of(info, *, mask=0o777):
    """The permission bits of a stat, limited to ``mask``.

    Windows has no mode bits; this is what the system's own stat carries, which a caller writes into its journal."""
    return stat.S_IMODE(info.st_mode) & mask


def is_executable(target, name=None):
    """Whether this user may run the file, as the file's own rules answer it.

    Windows keeps no mode bits, so the execute right is asked of the system: a handle opened for ``FILE_EXECUTE`` is
    granted only where the file's rules let this user run it. Any other refusal to open answers no. A link is followed,
    as running the file follows it, so the rules asked are the file's, not the link's. ``target`` is a path or a folder;
    with ``name`` it is that entry inside the folder."""
    path = _folder_path(target, name)
    kernel32, _ = _api()
    handle = kernel32.CreateFileW(_native(path), _FILE_EXECUTE, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                                  _FILE_ATTRIBUTE_NORMAL, None)
    if handle in (None, _INVALID_HANDLE):
        return False
    _close(handle)
    return True


def set_private(target, *, mode=FILE_MODE):
    """Write a protected access list that names this user, the system account and the administrators, and nobody else."""
    if isinstance(target, int):
        path = Path(_handle_path(_handle_for(target)))
    else:
        path = _folder_path(target)
    owner = (_security_of(path=path) or {}).get("owner") or _user_sid()
    _apply_dacl(path, owner, inherit=os.path.isdir(_native(path)))


def reopen_folder(path):
    """Let a closed folder be moved, emptied or removed again. Only its read-only attribute closes a folder here; its access
    rules stay as they are."""
    os.chmod(_native(path), stat.S_IWRITE)


def _apply_dacl(path, owner, *, inherit):
    """Set a protected access list with one owner and the two system principals, and nobody else.

    ``inherit`` writes each entry so that what is created inside a folder takes the same rules; a file's own list does
    not reach anything and is written without it."""
    advapi32 = _api()[1]
    # An access entry has six fields: (A;<inheritance flags>;<rights>;;;<trustee>).  The inheritance flags belong in
    # their own field; put in front of the rights, they shift everything by one and the system refuses the text.
    flags = "OICI" if inherit else ""
    sddl = "D:P" + "".join(f"(A;{flags};FA;;;{sid})" for sid in (owner, SYSTEM_SID, ADMINISTRATORS_SID))
    descriptor = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, _SDDL_REVISION_1,
                                                                        ctypes.byref(descriptor), None):
        raise _error(path)
    try:
        present, dacl, defaulted = wintypes.BOOL(0), ctypes.c_void_p(), wintypes.BOOL(0)
        if not advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl),
                                                  ctypes.byref(defaulted)):
            raise _error(path)
        status = advapi32.SetNamedSecurityInfoW(str(_native(path)), _SE_FILE_OBJECT,
                                               _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                                               None, None, dacl, None)
        if status:
            raise OSError(status, ctypes.FormatError(status).strip() or "the access list was refused", str(path))
    finally:
        _free(descriptor)


def _seal_if_private(path, mode):
    """A mode with no group or other bits means this user alone on Unix; on Windows it means the private list."""
    if mode & 0o077 == 0:
        _apply_dacl(Path(path), _user_sid(), inherit=os.path.isdir(_native(path)))


def _adopt_security(path):
    """A file this layer made takes the private access list, so its access does not depend on the folder above it."""
    try:
        _apply_dacl(Path(path), _user_sid(), inherit=os.path.isdir(_native(path)))
    except OSError:
        pass


@contextmanager
def private_umask(mode=0o077):
    """Windows has no mask: a file made here takes its access rules from its folder, and a file this layer makes takes
    the private list of its own."""
    yield


def make_private_directory(path, *, mode=DIRECTORY_MODE, parents=False):
    """Create a folder when it is missing and make it private; an existing folder is kept and made private."""
    path = Path(path)
    if not os.path.isdir(_native(path)):
        _make_folders(path, parents=parents)
    _apply_dacl(path, _user_sid(), inherit=True)
    return path


def _make_folders(path, *, parents):
    if parents:
        os.makedirs(_native(path), exist_ok=True)
    else:
        os.mkdir(_native(path))


def make_private_folders(path):
    """Make ``path`` and every missing folder above it, each private.

    Only a folder that this call makes gets rules: one that is there keeps its own, also one that another process made
    in the same moment."""
    missing = []
    for folder in (Path(path), *Path(path).parents):
        if os.path.isdir(_native(folder)):
            break
        missing.append(folder)
    for folder in reversed(missing):
        try:
            os.mkdir(_native(folder))
        except FileExistsError:
            if not os.path.isdir(_native(folder)):
                raise
            continue
        _apply_dacl(folder, _user_sid(), inherit=True)


def user_key():
    """A short, stable name for the user this process runs as; for a per-user file name."""
    return os.environ.get("USERNAME") or os.environ.get("USERPROFILE") or "user"


def read_link(folder, name=None):
    """What a link points at, as the caller wrote it; a missing link raises ``OSError``.

    ``name`` reads a link inside an opened folder, so a walk of a tree reads one without building a path. The link
    itself is read through the system's own call, never opened as the folder or file it points at, as on Unix.

    Windows keeps an absolute target as a path of its own and hands it back in the extended form (``\\\\?\\C:\\...``),
    while a relative target comes back as it was given. The answer is the plain form, which is the text the caller
    wrote and the text the Unix half answers; a caller that compares the target with a path it holds needs it.

    A relative target is written into the link with this system's own separator and is answered with ``/`` in place of
    ``\\``, so the caller reads back the text it wrote; an absolute target is answered as this system keeps it."""
    if isinstance(folder, Folder) and name is not None:
        _verified(folder)
    target = _plain(os.readlink(_native(_folder_path(folder, name))))
    if not os.path.isabs(target):
        target = target.replace("\\", "/")
    return target


def make_link(target, link, *, target_is_directory=False, folder=None):
    """Make ``link`` point at ``target``; an existing link is never replaced.

    The target is written with this system's separator. A link is followed with ``\\``, and a ``/`` inside a stored
    target is not taken as one, so a target that goes through another link would stop the walk at that link.

    ``folder``, a name inside an open folder, has no Windows form here and is refused."""
    if folder is not None:
        raise NotImplementedError("A link cannot be made inside an open folder on Windows")
    os.symlink(str(target).replace("/", "\\"), _native(link), target_is_directory=target_is_directory)


def replace_link(target, link):
    """Point ``link`` at ``target``, replacing a link that is already there.

    The new link is made beside the old one and renamed over it, so a reader sees the old target or the new one. On this
    system ``os.replace`` (``MoveFileExW``) refuses to replace a link that names a folder -- ``Access is denied``,
    measured in run 18 -- so the replacement goes through the new link's own handle (``FileRenameInfoEx`` with
    ``REPLACE_IF_EXISTS | POSIX_SEMANTICS``), which also replaces a link another program holds open. Where this system
    refuses that form too, the old link is renamed aside, the new one renamed in, and the old one removed: between those
    two renames a reader finds no link at all, which Unix never does."""
    link = Path(link)
    if os.path.lexists(link) and not os.path.islink(link) and os.path.isdir(link):
        # What the rename refuses on Unix: a folder is not replaced by a link, and a file on the name is.
        raise IsADirectoryError(errno.EISDIR, "Is a directory", str(link))
    temporary = link.with_name(f".{link.name}.{secrets.token_hex(8)}")
    make_link(target, temporary)
    try:
        try:
            _rename_link_over(temporary, link)
            return
        except OSError:
            pass
        aside = link.with_name(f".{link.name}.{secrets.token_hex(8)}")
        moved = False
        if os.path.islink(link):              # anything else is refused by the rename below, as Unix refuses it
            try:
                os.replace(link, aside)
                moved = True
            except FileNotFoundError:
                pass
        try:
            os.replace(temporary, link)
        except OSError:
            if moved:
                os.replace(aside, link)
            raise
        if moved:
            try:
                os.unlink(aside)
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(temporary)         # nothing is left beside the link when the replacement fails
        except OSError:
            pass
        raise


def _rename_link_over(source, target):
    """Rename the link ``source`` over ``target`` through the link's own handle, in one step.

    ``SetFileInformationByHandle`` with ``FileRenameInfoEx`` replaces the destination even while another program holds it
    open (``POSIX_SEMANTICS``), which ``MoveFileExW`` does not do for a link that names a folder."""
    kernel32, _ = _api()
    handle = _open_handle(source, access=_DELETE, disposition=_OPEN_EXISTING,
                        flags=_FILE_FLAG_BACKUP_SEMANTICS)   # a link that names a folder is opened as a folder
    try:
        name = _nt_name(target).encode("utf-16-le")
        # The system reads the name up to a terminating NUL as well as by its length, so the record carries one, in a
        # buffer of the record's full size (24 bytes on this system before the name). Without the NUL it read past the
        # name into whatever followed: run 28 left the link as `current5553` beside the old `current`.
        record = struct.pack("<I4xQI", _FILE_RENAME_FLAG_REPLACE_IF_EXISTS | _FILE_RENAME_FLAG_POSIX_SEMANTICS,
                             0, len(name)) + name + b"\0\0"
        record += b"\0" * max(0, 24 + len(name) - len(record))
        buffer = ctypes.create_string_buffer(record, len(record))
        if not kernel32.SetFileInformationByHandle(handle, _FILE_RENAME_INFO_EX, buffer, len(record)):
            raise _error(target)
    finally:
        _close(handle)


def _nt_name(path):
    """The name in the form the object manager reads, which a rename record carries: ``\\??\\C:\\...``."""
    text = _native(path)
    if text.startswith("\\\\?\\UNC\\"):
        return "\\??\\UNC\\" + text[8:]
    return "\\??\\" + text[4:]


def require_private_directory(path, *, create=False):
    """Refuse a path that is not a private folder of this user, making it first when ``create`` is set."""
    path = Path(path)
    if not path.is_absolute():
        raise _refuse("Private directories must be absolute paths")
    if create and not os.path.isdir(_native(path)):
        make_private_directory(path, parents=True)
    try:
        info = os.lstat(_native(path))
    except FileNotFoundError:
        raise _refuse("A private directory must exist") from None
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise _refuse("A private directory must be a real directory, not a symlink")
    security = _security_of(path=path)
    if not _security_private(security) or (security or {}).get("owner") != _user_sid():
        raise _refuse("A private directory must be owned by this user and hold no access outside it")
    return path


def read_private_file(path, *, max_bytes=65536, directory_check=True):
    """Read a private regular file; the file and, unless the caller says otherwise, its folder must both be private."""
    path = Path(path)
    if not path.is_absolute():
        raise _refuse("Private files must be absolute paths")
    if directory_check:
        require_private_directory(path.parent)
    handle = _open_handle(path, access=_GENERIC_READ | _READ_CONTROL, disposition=_OPEN_EXISTING)
    try:
        if _handle_index(handle)[2] & (REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY):
            raise _refuse("A private file must be a regular file")
        final = Path(_handle_path(handle))
        if final.name != path.name or not _same_folder(final.parent, path.parent):
            raise _refuse("The file that was opened is not the file that was asked for")
        security = _security_of(handle=handle)
        if not _security_private(security) or (security or {}).get("owner") != _user_sid():
            raise _refuse("A private file must be owned by this user and hold no access outside it")
        data = _read_all(handle, max_bytes + 1)
        if len(data) > max_bytes:
            raise _refuse("A private file is larger than its documented bound")
        return data
    finally:
        _close(handle)


def fsync_directory(path):
    """Windows does not flush a folder. A created file is flushed through its own handle before it is renamed."""
    if not os.path.isdir(_native(path)):
        raise FileNotFoundError(2, "A private directory is missing", str(path))


@_takes_a_folder
def open_private_file(folder, name, *, append=False):
    """Open (or create) a private file in the folder for writing; the caller closes the stream."""
    name = _checked_name(name)
    if isinstance(folder, Folder):
        _verified(folder)
    created = not os.path.lexists(_native(_folder_path(folder, name)))
    handle, final = _open_entry(folder, name, access=_GENERIC_WRITE | (_FILE_APPEND_DATA if append else 0),
                                disposition=_OPEN_ALWAYS)
    try:
        if not append:
            _truncate(handle)
        flags = os.O_WRONLY | (os.O_APPEND if append else 0) | getattr(os, "O_BINARY", 0)
        stream = os.fdopen(_descriptor(handle, flags), "ab" if append else "wb")
    except BaseException:
        _close(handle)
        raise
    if created:
        _adopt_security(final)
    return stream


def write_private_file(directory, name, data):
    """Create a new file exclusively, flush it and its folder. Existing files are never replaced.

    ``name`` is one component here, as it is on Unix: this operation is one file with one folder of its own."""
    directory = require_private_directory(directory)
    name = _checked_name(name)
    if os.sep in name or (os.altsep and os.altsep in name):
        raise _refuse("Invalid private file name")
    target = directory / name
    handle = _open_handle(target, access=_GENERIC_WRITE, disposition=_CREATE_NEW)
    try:
        _write_all(handle, data)
        _flush(handle)
    except BaseException:
        _close(handle)
        try:
            os.unlink(_native(target))
        except OSError:
            pass
        raise
    _close(handle)
    _adopt_security(target)
    return target


@_takes_a_folder
def open_child_folder(folder, name, *, create=False, mode=DIRECTORY_MODE, sync=True):
    """Open a folder inside the folder, creating it private when asked."""
    name = _checked_name(name)
    _verified(folder)
    path = _folder_path(folder, name)
    if create and not os.path.isdir(_native(path)):
        try:
            os.mkdir(_native(path))
        except FileExistsError:
            pass
        _adopt_security(path)
    handle, final, index = _open_folder(path)
    _close(handle)
    return Folder(path, final, index)


def make_folder_path(path, *, mode=DIRECTORY_MODE, parents=False):
    """Make the folder at ``path`` when it is missing, with the access rules its mode asks for."""
    path = Path(path)
    if os.path.isdir(_native(path)):
        return
    _make_folders(path, parents=parents)
    _seal_if_private(path, mode)


@_takes_a_folder
def make_folder(folder, name, *, mode=DIRECTORY_MODE):
    """Make a folder inside the folder, refusing an existing name, with the access rules its mode asks for."""
    name = _checked_name(name)
    _verified(folder)
    path = _folder_path(folder, name)
    os.mkdir(_native(path))
    _seal_if_private(path, mode)


@_takes_a_folder
def remove_folder(folder, name, *, missing_ok=False):
    """Remove an empty folder inside the folder."""
    name = _checked_name(name)
    _verified(folder)
    try:
        os.rmdir(_native(_folder_path(folder, name)))
    except FileNotFoundError:
        if not missing_ok:
            raise


@_takes_a_folder
def remove_tree(folder, name, *, ignore_errors=False):
    """Remove a folder inside the folder with everything it holds; the folder itself is not removed."""
    name = _checked_name(name)
    _verified(folder)
    shutil.rmtree(_native(_folder_path(folder, name)), ignore_errors=ignore_errors)


@_takes_a_folder
def open_entry(folder, name, flags, *, mode=FILE_MODE):
    """Open a name inside the folder with the caller's own flags, refusing a final link or junction."""
    name = _checked_name(name)
    _verified(folder)
    handle = _open_handle(_folder_path(folder, name), access=_access_for(flags),
                          disposition=_disposition_for(flags))
    try:
        if _handle_index(handle)[2] & REPARSE_POINT:
            raise _refuse("A private file must be a real file, not a symlink")
        final = _handle_path(handle)
        if not _inside_folder(folder, name, final):
            raise _refuse("The file that was opened is not the file that was asked for")
        if flags & os.O_TRUNC:
            _truncate(handle)
        return _descriptor(handle, flags & ~os.O_TRUNC)
    except BaseException:
        _close(handle)
        raise


@_takes_a_folder
def rename_entry(folder, source, target):
    """Give the name ``source`` in the folder the new name ``target``; an existing target is replaced."""
    source = _checked_name(source)
    target = _checked_name(target)
    _verified(folder)
    _retry_rename(_folder_path(folder, source), _folder_path(folder, target), replace=True)


@_takes_a_folder
def rename_entry_exclusive(folder, source, target, *, target_folder=None):
    """Give ``source`` in ``folder`` the new name ``target`` in ``target_folder``; an existing target is refused.

    ``target_folder`` takes a path as well, as it does on Unix."""
    source = _checked_name(source)
    target = _checked_name(target)
    _verified(folder)
    with _opened_folder(folder if target_folder is None else target_folder) as destination:
        if destination is not folder:
            _verified(destination)
        _retry_rename(_folder_path(folder, source), _folder_path(destination, target), replace=False)


@_takes_a_folder
def link_entry(folder, source, target, *, target_folder=None, follow_symlinks=False):
    """Make ``source`` in ``folder`` appear under the name ``target`` in ``target_folder``.

    A hard link names the file itself, so there is no link to follow; ``follow_symlinks`` is accepted so the shapes match
    and changes nothing here. An existing target is refused. ``target_folder`` takes a path as well, as it does on Unix.
    """
    source = _checked_name(source)
    target = _checked_name(target)
    _verified(folder)
    with _opened_folder(folder if target_folder is None else target_folder) as destination:
        if destination is not folder:
            _verified(destination)
        os.link(_native(_folder_path(folder, source)), _native(_folder_path(destination, target)))


# ------------------------------------------------------------------------------------------------------- the tools

def _access_for(flags):
    if flags & os.O_RDWR:
        return _GENERIC_READ | _GENERIC_WRITE
    if flags & os.O_WRONLY:
        return _GENERIC_WRITE
    return _GENERIC_READ


def _disposition_for(flags):
    if flags & os.O_CREAT:
        if flags & os.O_EXCL:
            return _CREATE_NEW
        return _CREATE_ALWAYS if flags & os.O_TRUNC else _OPEN_ALWAYS
    return _OPEN_EXISTING


def _write_all(handle, data):
    kernel32, _ = _api()
    buffer = bytes(data)
    offset = 0
    while offset < len(buffer):
        written = wintypes.DWORD(0)
        if not kernel32.WriteFile(handle, buffer[offset:], len(buffer) - offset, ctypes.byref(written), None):
            raise _error("a private file")
        if not written.value:
            raise OSError("The file accepted no data")
        offset += written.value


def _read_all(handle, limit):
    kernel32, _ = _api()
    buffer = ctypes.create_string_buffer(max(1, int(limit)))
    read = wintypes.DWORD(0)
    if not kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
        raise _error("a private file")
    return buffer.raw[:read.value]


def _flush(handle):
    """Flush a file's written bytes to the disk through its own handle."""
    if not _api()[0].FlushFileBuffers(handle):
        raise _error("a private file")


def _truncate(handle):
    if not _api()[0].SetEndOfFile(handle):
        raise _error("a private file")


def _retry_rename(source, target, *, replace):
    """Rename, waiting a moment while another program holds the target open or has just asked to delete it."""
    wait = REPLACE_FIRST_WAIT
    for attempt in range(REPLACE_RETRIES + 1):
        try:
            if replace:
                os.replace(_native(source), _native(target))
            else:
                os.rename(_native(source), _native(target))
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in (_ERROR_ACCESS_DENIED, _ERROR_SHARING_VIOLATION,
                                                        _ERROR_DELETE_PENDING) or attempt == REPLACE_RETRIES:
                raise
            time.sleep(wait)
            wait = min(wait * 1.5, 0.5)


# --- temporary names, files and folders ----------------------------------------------------------------------------
# ``tempfile`` treats a refusal as "a folder of that name is there" whenever the folder looks writable, and on this
# system a folder's writability is its read-only attribute, not its access rules: in a folder whose rules refuse this
# user it tries every name it can make, which is 2**31-1 of them, instead of refusing. The layer makes temporary names
# instead, and answers a refusal at once where the name it tried is free.

_TEMPORARY_CHARACTERS = "abcdefghijklmnopqrstuvwxyz0123456789_"   # the characters tempfile draws its names from
_TEMPORARY_NAMES = 238328                                        # TMP_MAX where this system has one


def _temporary_name(prefix, suffix):
    """A name as this system's temporary names are made: the prefix, eight characters, the suffix."""
    return (("tmp" if prefix is None else prefix) + "".join(secrets.choice(_TEMPORARY_CHARACTERS) for _ in range(8))
            + ("" if suffix is None else suffix))


def _made_temporarily(folder, prefix, suffix, make):
    """The first name ``make`` accepts in ``folder``, and what it made there.

    A name that is already taken is passed over. A name refused where nothing is there means the folder's own rules
    refuse this user, and no other name would help, so that refusal is answered at once."""
    folder = Path(os.path.abspath(folder if folder is not None else tempfile.gettempdir()))
    for _ in range(_TEMPORARY_NAMES):
        path = folder / _temporary_name(prefix, suffix)
        try:
            return path, make(path)
        except FileExistsError:
            continue
        except PermissionError:
            if not os.path.lexists(path):
                raise
    raise FileExistsError(errno.EEXIST, "no usable temporary name", str(folder))


_TEMPORARY_FLAGS = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOINHERIT", 0)


def _open_temporary(folder, prefix, suffix, flags):
    """A new file opened with ``flags`` under the first free name, and its path."""
    def make(path):
        return os.open(_native(path), flags, 0o600)

    path, descriptor = _made_temporarily(folder, prefix, suffix, make)
    return descriptor, str(path)


def make_temporary_file(folder=None, *, prefix=None, suffix=None, text=False):
    """Create a new file and return its descriptor and its path, as ``tempfile.mkstemp`` does."""
    return _open_temporary(folder, prefix, suffix, _TEMPORARY_FLAGS | getattr(os, "O_TEXT" if text else "O_BINARY", 0))


def make_temporary_folder(folder=None, *, prefix=None, suffix=None):
    """Create a new folder and return its path, as ``tempfile.mkdtemp`` does."""
    def make(path):
        os.mkdir(_native(path))

    path, _made = _made_temporarily(folder, prefix, suffix, make)
    return str(path)


def _forget_read_only(path):
    """Clear the read-only attribute of everything inside, which keeps this system from removing it."""
    for directory, folders, files in os.walk(_native(Path(path))):
        for entry in folders + files:
            try:
                os.chmod(os.path.join(directory, entry), stat.S_IWRITE)
            except OSError:
                pass


def _remove_temporary_folder(path, *, ignore_errors):
    """Remove a temporary folder and what it holds, clearing the read-only attribute that stops this system."""
    try:
        shutil.rmtree(_native(Path(path)))
    except OSError:
        _forget_read_only(path)
        shutil.rmtree(_native(Path(path)), ignore_errors=ignore_errors)


@contextmanager
def temporary_folder(folder=None, *, prefix=None, suffix=None, ignore_cleanup_errors=False):
    """A folder removed when the block ends, as ``tempfile.TemporaryDirectory`` gives; the block's name is its path."""
    path = make_temporary_folder(folder, prefix=prefix, suffix=suffix)
    try:
        yield path
    finally:
        _remove_temporary_folder(path, ignore_errors=ignore_cleanup_errors)


def temporary_file(folder=None, *, mode="w+b", buffering=-1, encoding=None, newline=None, prefix=None, suffix=None):
    """A file removed when it is closed, as ``tempfile.TemporaryFile`` gives on this system: it is opened to be deleted
    when its last handle closes, so the system removes it even when this process ends without closing it."""
    flags = _TEMPORARY_FLAGS | getattr(os, "O_BINARY", 0) | getattr(os, "O_TEMPORARY", 0)
    descriptor, path = _open_temporary(folder, prefix, suffix, flags)
    try:
        return io.open(path, mode, buffering=buffering, encoding=encoding, newline=newline,
                       opener=lambda _path, _flags: descriptor)
    except BaseException:
        os.close(descriptor)
        raise
