"""The local channel on Windows: a named pipe only its creator may make, and the one account it admits.

Windows has no socket file, so a channel is a named pipe whose name is derived from the path the callers already pass;
no file is created and two different paths never share a pipe. The pipe is made by its listener and every instance is
created as the first instance of that name, so a second listener is refused instead of joining the first one's name.
Its access rule names the object's owner and nobody else, and the caller's account is then read from the connection and
compared with ours, so a caller from another account is refused even if it somehow opened the pipe.

The connection object offers the methods the callers use (``sendall``, ``recv``, ``settimeout``, ``close`` and the
``with`` block). Reads and writes are overlapped, so a timeout the caller set is a ``socket.timeout`` and not a hung
process, and an accept that times out leaves its wait ready for the next call.

The control token is the same as on Unix (see ``qorqut_system.channel``): it is what a caller checks after the account.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import os
import socket
import threading
import time

from .errors import UnsupportedSystem

CHANNEL_MODE = None          # a named pipe has an access rule instead of a mode; the argument is accepted and unused
BUFFER_BYTES = 65536
_CONNECT_TIMEOUT_MS = 20     # how long one attempt to open a busy pipe waits before it tries again

_ERROR_ACCESS_DENIED = 5
_ERROR_BROKEN_PIPE = 109
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_PIPE_BUSY = 231
_ERROR_PIPE_CONNECTED = 535
_ERROR_PIPE_NOT_CONNECTED = 233
_ERROR_SEM_TIMEOUT = 121
_ERROR_IO_PENDING = 997
_ERROR_OPERATION_ABORTED = 995
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_INFINITE = 0xFFFFFFFF
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_PIPE_ACCESS_DUPLEX = 0x00000003
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_PIPE_TYPE_BYTE, _PIPE_READMODE_BYTE, _PIPE_WAIT = 0x0, 0x0, 0x0
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# A protected access rule that allows the owner of the object and nobody else.
_ACCESS_RULE = "D:P(A;;GA;;;OW)"

_kernel32 = _advapi32 = None


class _SecurityAttributes(ctypes.Structure):
    """``SECURITY_ATTRIBUTES``: the access rule a new pipe is created with."""
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class _Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]


class _TokenUser(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


def _api():
    global _kernel32, _advapi32
    if _kernel32 is not None:
        return _kernel32, _advapi32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.CreateNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                          ctypes.POINTER(_SecurityAttributes))
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    kernel32.ConnectNamedPipe.argtypes = (wintypes.HANDLE, ctypes.POINTER(_Overlapped))
    kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.WaitNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                  ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_Overlapped))
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.WriteFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_Overlapped))
    kernel32.WriteFile.restype = wintypes.BOOL
    kernel32.GetOverlappedResult.argtypes = (wintypes.HANDLE, ctypes.POINTER(_Overlapped),
                                             ctypes.POINTER(wintypes.DWORD), wintypes.BOOL)
    kernel32.GetOverlappedResult.restype = wintypes.BOOL
    kernel32.CancelIoEx.argtypes = (wintypes.HANDLE, ctypes.POINTER(_Overlapped))
    kernel32.CancelIoEx.restype = wintypes.BOOL
    kernel32.CreateEventW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetNamedPipeClientProcessId.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    kernel32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    kernel32.GetNamedPipeServerProcessId.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    kernel32.GetNamedPipeServerProcessId.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG))
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD))
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _kernel32, _advapi32 = kernel32, advapi32
    return _kernel32, _advapi32


def _pipe_name(path) -> str:
    """The pipe behind one path: the same path gives the same pipe, and no two paths share one."""
    digest = hashlib.sha256(os.fsencode(str(path))).hexdigest()[:32]
    return "\\\\.\\pipe\\qorqut-" + digest


def _access_rule():
    """The security attributes of a pipe only its owner may open; the descriptor stays alive with them."""
    _kernel32, advapi32 = _api()
    descriptor = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(_ACCESS_RULE, 1, ctypes.byref(descriptor),
                                                                         None):
        raise ctypes.WinError(ctypes.get_last_error())
    attributes = _SecurityAttributes()
    attributes.nLength = ctypes.sizeof(attributes)
    attributes.lpSecurityDescriptor = descriptor
    attributes.bInheritHandle = False
    attributes._descriptor = descriptor              # keep the descriptor alive with the attributes
    return attributes


def _user_sid(process_handle=None):
    """The security identifier of a process's own account; this process when none is given."""
    kernel32, advapi32 = _api()
    process = process_handle or kernel32.GetCurrentProcess()
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(max(needed.value, 16))
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, buffer, len(buffer), ctypes.byref(needed)):
            return None
        text = wintypes.LPWSTR()
        sid = ctypes.cast(buffer, ctypes.POINTER(_TokenUser)).contents.Sid
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            return None
        try:
            return text.value
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(token)


def _overlapped_with_event():
    """An overlapped structure with an event of its own, so a wait can be timed."""
    kernel32, _ = _api()
    event = kernel32.CreateEventW(None, True, False, None)
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    overlapped = _Overlapped()
    overlapped.hEvent = event
    return overlapped, event


def _wait(handle, overlapped, event, timeout):
    """Wait for an overlapped operation; ``socket.timeout`` when the caller's timeout runs out."""
    kernel32, _ = _api()
    milliseconds = _INFINITE if timeout is None else max(1, int(timeout * 1000))
    result = kernel32.WaitForSingleObject(event, milliseconds)
    if result == _WAIT_TIMEOUT:
        kernel32.CancelIoEx(handle, ctypes.byref(overlapped))
        kernel32.WaitForSingleObject(event, _INFINITE)      # the cancellation completes the operation
        raise socket.timeout("the channel was quiet for too long")
    if result != _WAIT_OBJECT_0:
        raise ctypes.WinError(ctypes.get_last_error())


class _Connection:
    """One end of a connection: ``sendall``, ``recv``, ``settimeout`` and ``close`` as a socket has them.

    ``caller`` records that this is the end the caller opened, so the process on the far side is the pipe's server; the
    end a listener accepted has the caller on the far side instead."""

    def __init__(self, handle=None, path=None, *, caller=False):
        self._handle, self.path, self._timeout, self._caller = handle, path, None, caller

    def __enter__(self):
        return self

    def __exit__(self, *_exception):
        self.close()

    def settimeout(self, seconds):
        """Remember the timeout the caller wants; ``None`` waits without a bound."""
        self._timeout = seconds

    def _connected(self):
        if self._handle is None:
            raise OSError("The channel is not connected")
        return self._handle

    def sendall(self, data):
        kernel32, _ = _api()
        self._connected()
        buffer = bytes(data)
        offset = 0
        while offset < len(buffer):
            overlapped, event = _overlapped_with_event()
            written = wintypes.DWORD(0)
            try:
                if not kernel32.WriteFile(self._handle, buffer[offset:], len(buffer) - offset,
                                          ctypes.byref(written), ctypes.byref(overlapped)):
                    error = ctypes.get_last_error()
                    if error != _ERROR_IO_PENDING:
                        raise ctypes.WinError(error)
                    _wait(self._handle, overlapped, event, self._timeout)
                    if not kernel32.GetOverlappedResult(self._handle, ctypes.byref(overlapped),
                                                        ctypes.byref(written), False):
                        raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel32.CloseHandle(event)
            if not written.value:
                raise OSError("The channel accepted no data")
            offset += written.value

    def recv(self, size):
        kernel32, _ = _api()
        self._connected()
        buffer = ctypes.create_string_buffer(max(1, int(size)))
        overlapped, event = _overlapped_with_event()
        read = wintypes.DWORD(0)
        try:
            if not kernel32.ReadFile(self._handle, buffer, len(buffer), ctypes.byref(read),
                                     ctypes.byref(overlapped)):
                error = ctypes.get_last_error()
                if error in (_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED):
                    return b""                              # the other end has gone, as a socket reports it
                if error != _ERROR_IO_PENDING:
                    raise ctypes.WinError(error)
                _wait(self._handle, overlapped, event, self._timeout)
                if not kernel32.GetOverlappedResult(self._handle, ctypes.byref(overlapped), ctypes.byref(read),
                                                    False):
                    error = ctypes.get_last_error()
                    if error in (_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED):
                        return b""
                    raise ctypes.WinError(error)
            return buffer.raw[:read.value]
        finally:
            kernel32.CloseHandle(event)

    def close(self):
        if self._handle is not None:
            _api()[0].CloseHandle(self._handle)
            self._handle = None


class _Listener:
    """A listening pipe: ``accept()`` gives the next connection, ``settimeout`` and ``close`` as a socket has them.

    One thread waits for a client at a time, and the thread that started the wait owns its overlapped operation and the
    event beside it: nobody else frees them. ``close`` only records that the channel is closing and asks the wait to
    stop, so a wait and a close may run at the same time without either using something the other has freed.
    """

    # How long close() waits for a running wait to report that its operation has ended before the pipe is closed.
    CLOSE_WAIT_SECONDS = 2.0

    def __init__(self, path, backlog):
        self.path, self._backlog, self._handle, self._timeout = path, backlog, None, None
        self._lock = threading.Lock()             # guards _pending, _waiting, _closing and the handover of _handle
        self._pending = None                      # (overlapped, event, done) of the wait that is running right now
        self._waiting = False                     # a client is connected on this instance and accept() has not taken it
        self._closing = False
        self._open(first=True)

    def _open(self, *, first=False):
        """Listen on one more instance of the pipe. Only the first refuses a name another listener already holds."""
        kernel32, advapi32 = _api()
        attributes = _access_rule()
        try:
            handle = kernel32.CreateNamedPipeW(_pipe_name(self.path),
                                               _PIPE_ACCESS_DUPLEX | _FILE_FLAG_OVERLAPPED
                                               | (_FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0),
                                               _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT
                                               | _PIPE_REJECT_REMOTE_CLIENTS,
                                               max(1, int(self._backlog)), BUFFER_BYTES, BUFFER_BYTES, 0,
                                               ctypes.byref(attributes))
        finally:
            kernel32.LocalFree(attributes.lpSecurityDescriptor)      # the pipe keeps its own copy of the rule
        if handle in (None, _INVALID_HANDLE_VALUE):
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle

    def settimeout(self, seconds):
        """Remember the timeout the caller wants for the next client; ``None`` waits without a bound."""
        self._timeout = seconds

    def _begin(self):
        """Start waiting for the next client on the current instance; True when one is already connected.

        Called under the lock. An operation that has to wait is recorded in ``_pending`` together with the event it will
        signal and a ``done`` event the accept thread sets once it has freed both.
        """
        kernel32, _ = _api()
        overlapped, event = _overlapped_with_event()
        if kernel32.ConnectNamedPipe(self._handle, ctypes.byref(overlapped)):
            kernel32.CloseHandle(event)
            return True
        error = ctypes.get_last_error()
        if error == _ERROR_PIPE_CONNECTED:                # a client was there before the wait began
            kernel32.CloseHandle(event)
            return True
        if error == _ERROR_IO_PENDING:
            self._pending = (overlapped, event, threading.Event())
            return False
        kernel32.CloseHandle(event)
        raise ctypes.WinError(error)

    def _wait_for_client(self, pending, handle):
        """Wait for the operation in ``pending``, then free it: only this thread touches its event and ``OVERLAPPED``."""
        kernel32, _ = _api()
        overlapped, event, done = pending
        milliseconds = _INFINITE if self._timeout is None else max(1, int(self._timeout * 1000))
        result = kernel32.WaitForSingleObject(event, milliseconds)
        if result == _WAIT_TIMEOUT:
            # The wait stays ready: the next call continues it, so a client is never lost to a timeout.
            raise socket.timeout("no client came in time")
        if result != _WAIT_OBJECT_0:
            raise ctypes.WinError(ctypes.get_last_error())
        transferred = wintypes.DWORD(0)
        connected = kernel32.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), True)
        error = None if connected else ctypes.get_last_error()
        kernel32.CloseHandle(event)                       # the operation is over, so its event goes with it
        with self._lock:
            self._pending = None
            closing = self._closing
            self._waiting = bool(connected) and not closing
            done.set()
        if closing or error == _ERROR_OPERATION_ABORTED:   # close() cancelled this wait: the answer a closed Unix socket gives
            raise OSError("The channel is closed")
        if not connected:
            raise ctypes.WinError(error)

    def accept(self):
        with self._lock:
            if self._closing or self._handle is None:
                raise OSError("The channel is closed")
            if not self._waiting and self._pending is None:
                self._waiting = self._begin()
            pending, handle = self._pending, self._handle
        if pending is not None and not self._waiting:
            self._wait_for_client(pending, handle)
        with self._lock:
            if self._closing or self._handle is None:
                raise OSError("The channel is closed")
            connection, self._handle = self._handle, None
            self._waiting = False
            try:
                self._open()                              # ready for the next client
            except OSError:
                pass                                      # this connection is made; the next accept reports it
        return _Connection(connection, self.path), str(self.path)

    def close(self):
        """Stop listening: a wait that is running is cancelled, and then the pipe is closed.

        The wait's event and overlapped structure are freed by the thread that started them, never here. A second close
        does nothing.
        """
        kernel32, _ = _api()
        with self._lock:
            if self._closing:
                return
            self._closing = True
            pending, handle = self._pending, self._handle
            if pending is not None and handle is not None:
                kernel32.CancelIoEx(handle, ctypes.byref(pending[0]))
        if pending is not None:
            pending[2].wait(self.CLOSE_WAIT_SECONDS)      # the waiting thread frees the operation and answers "closed"
        with self._lock:
            if self._handle is not None:
                kernel32.CloseHandle(self._handle)
                self._handle = None


def path_fits(path) -> bool:
    """Every path fits: the pipe's name is derived from it, so the folder's own length never matters."""
    return True


def listen(path, *, backlog=16, mode=CHANNEL_MODE, timeout=None):
    """Listen on the pipe of ``path``, open to this user only; ``OSError`` when one is already listening there."""
    listener = _Listener(path, backlog)
    if timeout is not None:
        listener.settimeout(timeout)
    return listener


def listen_here(path, *, backlog=16, mode=CHANNEL_MODE, timeout=None):
    """This system has one listener form: bind the pipe, open to this user only."""
    return listen(path, backlog=backlog, timeout=timeout)


def new_socket():
    """A connection this caller connects itself, as the form the managed client uses: no handle until it connects."""
    return _Connection(caller=True)


def connect_socket(connection, path, *, timeout=None):
    """Connect that connection to the channel at ``path``; ``socket.timeout`` or ``OSError`` as a socket reports them."""
    handle = _open_pipe(path, timeout=timeout)
    connection._handle, connection.path, connection._caller = handle, path, True


def connect(path, *, timeout=None):
    """Connect to the channel at ``path``; ``OSError`` when nobody is listening there."""
    return _Connection(_open_pipe(path, timeout=timeout), path, caller=True)


def _open_pipe(path, *, timeout=None):
    """Open the client end of the pipe, waiting for a busy instance while the caller's time is left."""
    kernel32, _ = _api()
    name = _pipe_name(path)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        handle = kernel32.CreateFileW(name, _GENERIC_READ | _GENERIC_WRITE, 0, None, _OPEN_EXISTING,
                                      _FILE_FLAG_OVERLAPPED, None)
        if handle not in (None, _INVALID_HANDLE_VALUE):
            return handle
        error = ctypes.get_last_error()
        if error != _ERROR_PIPE_BUSY:
            raise ctypes.WinError(error)
        wait = _CONNECT_TIMEOUT_MS
        if deadline is not None:
            left = int((deadline - time.monotonic()) * 1000)
            if left <= 0:
                raise socket.timeout("connecting to the channel timed out")
            wait = max(1, min(wait, left))
        if not kernel32.WaitNamedPipeW(name, wait):
            error = ctypes.get_last_error()
            if error not in (_ERROR_SEM_TIMEOUT, _ERROR_PIPE_BUSY):
                raise ctypes.WinError(error)
        if deadline is not None and time.monotonic() >= deadline:
            raise socket.timeout("connecting to the channel timed out")


def listen_in_directory(dir_fd, name, *, mode=CHANNEL_MODE, backlog=8, timeout=0.2):
    """Not available here: a named pipe is not a name inside a folder, so it has no directory-descriptor form."""
    raise UnsupportedSystem("A local channel inside a retained directory is available on Linux only")


def connect_in_directory(dir_fd, name, *, mode=CHANNEL_MODE, timeout=None):
    """Not available here: a named pipe is not a name inside a folder, so it has no directory-descriptor form."""
    raise UnsupportedSystem("A local channel inside a retained directory is available on Linux only")


def remove_in_directory(dir_fd, name, identity):
    """Not available here: a named pipe is not a name inside a folder, so it has no directory-descriptor form."""
    raise UnsupportedSystem("A local channel inside a retained directory is available on Linux only")


def peer(connection):
    """``(pid, account)`` of the other end: the process the pipe reports and the account of its token.

    The pipe reports the process on one named side of it, never "the other one": from an accepted end that is its
    client, and from the end a caller opened it is the server, which is the process the caller is talking to."""
    kernel32, _ = _api()
    handle = getattr(connection, "_handle", None)
    if handle is None:
        return None, None
    value = wintypes.ULONG(0)
    lookup = kernel32.GetNamedPipeServerProcessId if getattr(connection, "_caller", False) \
        else kernel32.GetNamedPipeClientProcessId
    if not lookup(handle, ctypes.byref(value)):
        return None, None
    pid = int(value.value) or None
    if pid is None:
        return None, None
    process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return pid, None
    try:
        return pid, _user_sid(process)
    finally:
        kernel32.CloseHandle(process)


def check_caller(connection, *, uid=None, pid=None, read_peer=None) -> bool:
    """Whether the other end is this account and, when ``pid`` is given, that exact process.

    A caller whose process the pipe cannot name is refused: the account is the whole point of the check.
    ``read_peer`` replaces the peer lookup for a caller that brings its own reader."""
    found_pid, account = (read_peer or peer)(connection)
    if found_pid is None:
        return False
    if account is not None and account != _user_sid():
        return False
    if uid is not None and account != uid:
        return False
    return pid is None or found_pid == pid