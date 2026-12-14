"""Win32 handles for regular-file reads, file locks, and isolated build jobs."""

import ctypes
import errno
import msvcrt
import os
import stat
import subprocess
from contextlib import contextmanager
from ctypes import wintypes as win

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *arguments):
    function = getattr(_kernel, name)
    function.restype = result
    function.argtypes = arguments
    return function


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", win.DWORD), ("offset_high", win.DWORD), ("event", win.HANDLE),
    ]


class _FileAttributeTag(ctypes.Structure):
    _fields_ = [("attributes", win.DWORD), ("tag", win.DWORD)]


_create_file = _api(
    "CreateFileW", win.HANDLE, win.LPCWSTR, win.DWORD, win.DWORD, win.LPVOID,
    win.DWORD, win.DWORD, win.HANDLE,
)
_attributes = _api(
    "GetFileInformationByHandleEx", win.BOOL, win.HANDLE, ctypes.c_int, win.LPVOID, win.DWORD
)
_file_type = _api("GetFileType", win.DWORD, win.HANDLE)
_lock = _api(
    "LockFileEx", win.BOOL, win.HANDLE, win.DWORD, win.DWORD, win.DWORD, win.DWORD,
    ctypes.POINTER(_Overlapped),
)
_unlock = _api(
    "UnlockFileEx", win.BOOL, win.HANDLE, win.DWORD, win.DWORD, win.DWORD,
    ctypes.POINTER(_Overlapped),
)
_close = _api("CloseHandle", win.BOOL, win.HANDLE)
_open_process = _api("OpenProcess", win.HANDLE, win.DWORD, win.BOOL, win.DWORD)
_create_job = _api("CreateJobObjectW", win.HANDLE, win.LPVOID, win.LPCWSTR)
_assign = _api("AssignProcessToJobObject", win.BOOL, win.HANDLE, win.HANDLE)
_terminate = _api("TerminateJobObject", win.BOOL, win.HANDLE, win.UINT)

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_SHARE_READ_WRITE = 3
_SHARE_DELETE = 4
_OPEN_EXISTING = 3
_OPEN_ALWAYS = 4
_OPEN_REPARSE_POINT = 0x00200000
_DISK_FILE = 1
_ATTRIBUTE_TAG_INFO = 9
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_LOCK_VIOLATION = 33
_PROCESS_SET_QUOTA_AND_TERMINATE = 0x0101


def _regular_handle(path, *, create=False):
    handle = _create_file(
        str(path), _GENERIC_READ | (_GENERIC_WRITE if create else 0),
        _SHARE_READ_WRITE | (0 if create else _SHARE_DELETE),
        None, _OPEN_ALWAYS if create else _OPEN_EXISTING, _OPEN_REPARSE_POINT, None,
    )
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _FileAttributeTag()
        if _file_type(handle) != _DISK_FILE:
            raise OSError(errno.EINVAL, "Expected a regular file", path)
        if not _attributes(handle, _ATTRIBUTE_TAG_INFO, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError(errno.EINVAL, "Expected a regular file without a reparse point", path)
        return handle
    except BaseException:
        _close(handle)
        raise


def open_regular(path):
    handle = _regular_handle(path)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise


@contextmanager
def file_lock(path, *, exclusive, wait):
    handle = _regular_handle(path, create=True)
    try:
        offset = _Overlapped()
        flags = (2 if exclusive else 0) | (0 if wait else 1)
        if not _lock(handle, flags, 0, 1, 0, ctypes.byref(offset)):
            error = ctypes.get_last_error()
            if error == _LOCK_VIOLATION and not wait:
                raise BlockingIOError(errno.EAGAIN, "File is locked", path)
            raise ctypes.WinError(error)
        try:
            yield
        finally:
            _unlock(handle, 0, 1, 0, ctypes.byref(offset))
    finally:
        _close(handle)


def wait_for_build(command, *, cwd, env, timeout):
    # The initial interpreter starts without site files and waits for job assignment.
    gate = (
        "import subprocess, sys; "
        "sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL) "
        "if sys.stdin.buffer.read(1) == b'1' else 1)"
    )
    job = _create_job(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        with subprocess.Popen(
            [command[0], "-I", "-S", "-c", gate, *command],
            cwd=cwd, env=env, stdin=subprocess.PIPE,
        ) as process:
            try:
                handle = _open_process(_PROCESS_SET_QUOTA_AND_TERMINATE, False, process.pid)
                if not handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if not _assign(job, handle):
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    _close(handle)
                with process.stdin as pipe:
                    pipe.write(b"1")
                return process.wait(timeout=timeout)
            finally:
                _terminate(job, 1)
                if process.poll() is None:
                    process.kill()
    finally:
        _close(job)
