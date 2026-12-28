"""Private Windows files for signing and local receiver state. No ACL changes."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes as ct
from ctypes import wintypes as w
import msvcrt
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time


_kernel = ct.WinDLL('kernel32', use_last_error=True)
_advapi = ct.WinDLL('advapi32', use_last_error=True)
_ptr = ct.POINTER(w.LPVOID)


def _api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


class _Info(ct.Structure):  # BY_HANDLE_FILE_INFORMATION
    _fields_ = [('attributes', w.DWORD), ('created', w.FILETIME), ('accessed', w.FILETIME),
                ('modified', w.FILETIME), ('volume', w.DWORD), ('size_hi', w.DWORD),
                ('size_lo', w.DWORD), ('links', w.DWORD), ('index_hi', w.DWORD), ('index_lo', w.DWORD)]


class _AclSize(ct.Structure):
    _fields_ = [('count', w.DWORD), ('used', w.DWORD), ('free', w.DWORD)]


_open = _api(_kernel, 'CreateFileW', w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
             w.DWORD, w.DWORD, w.HANDLE)
_info = _api(_kernel, 'GetFileInformationByHandle', w.BOOL, w.HANDLE, ct.POINTER(_Info))
_file_type = _api(_kernel, 'GetFileType', w.DWORD, w.HANDLE)
_close = _api(_kernel, 'CloseHandle', w.BOOL, w.HANDLE)
_free = _api(_kernel, 'LocalFree', w.LPVOID, w.LPVOID)
_now = _api(_kernel, 'GetSystemTimeAsFileTime', None, w.LPFILETIME)
_set_time = _api(_kernel, 'SetFileTime', w.BOOL, w.HANDLE, w.LPFILETIME, w.LPFILETIME, w.LPFILETIME)
_process = _api(_kernel, 'GetCurrentProcess', w.HANDLE)
_token = _api(_advapi, 'OpenProcessToken', w.BOOL, w.HANDLE, w.DWORD, _ptr)
_token_info = _api(_advapi, 'GetTokenInformation', w.BOOL, w.HANDLE, w.DWORD,
                   w.LPVOID, w.DWORD, w.LPDWORD)
_security = _api(_advapi, 'GetSecurityInfo', w.DWORD, w.HANDLE, w.DWORD, w.DWORD,
                 _ptr, _ptr, _ptr, _ptr, _ptr)
_sid_text = _api(_advapi, 'ConvertSidToStringSidW', w.BOOL, w.LPVOID, ct.POINTER(w.LPWSTR))
_acl_info = _api(_advapi, 'GetAclInformation', w.BOOL, w.LPVOID, w.LPVOID, w.DWORD, w.DWORD)
_ace = _api(_advapi, 'GetAce', w.BOOL, w.LPVOID, w.DWORD, _ptr)


def _checked(ok):
    if not ok:
        raise ct.WinError(ct.get_last_error())


def _sid(pointer):
    text = w.LPWSTR()
    _checked(_sid_text(pointer, ct.byref(text)))
    try:
        return text.value
    finally:
        _free(text)


def _user():
    token = w.HANDLE()
    _checked(_token(_process(), 8, ct.byref(token)))  # TOKEN_QUERY
    try:
        length = w.DWORD()
        _token_info(token, 1, None, 0, ct.byref(length))  # TokenUser
        _checked(length.value)
        data = ct.create_string_buffer(length.value)
        _checked(_token_info(token, 1, data, length, ct.byref(length)))
        return _sid(w.LPVOID.from_buffer(data))
    finally:
        _close(token)


_USER = _user()
# Python's Windows mkdir(0700) grants OWNER RIGHTS, SYSTEM and Administrators.
_PRIVATE = {_USER, 'S-1-3-4', 'S-1-5-18', 'S-1-5-32-544'}


def _check_acl(handle):
    owner, acl, sd = w.LPVOID(), w.LPVOID(), w.LPVOID()
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    status = _security(handle, 1, 5, ct.byref(owner), None, ct.byref(acl), None, ct.byref(sd))
    if status:
        raise ct.WinError(status)
    try:
        if not owner or _sid(owner) != _USER or not acl:
            raise PermissionError('Private state requires the current owner and a non-null DACL')
        size = _AclSize()
        _checked(_acl_info(acl, ct.byref(size), ct.sizeof(size), 2))  # AclSizeInformation
        for i in range(size.count):
            entry = w.LPVOID()
            _checked(_ace(acl, i, ct.byref(entry)))
            kind = ct.c_ubyte.from_address(entry.value).value
            if kind == 1:  # ACCESS_DENIED_ACE does not grant access
                continue
            # Only ordinary ACCESS_ALLOWED_ACE: 4-byte header, DWORD mask, SID.
            if kind != 0 or _sid(entry.value + 8) not in _PRIVATE:
                raise PermissionError('Private state has an unexpected access grant')
    finally:
        _free(sd)


def _validate(handle, directory=False, *, ancestor=False):
    info = _Info()
    _checked(_info(handle, ct.byref(info)))
    if (_file_type(handle) != 1 or info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
            or (not directory and info.links != 1)):
        raise PermissionError('Expected private local state without links')
    # A shared ancestor such as C:\Users is not private. Only its name and
    # directory type must stay fixed. Always check the leaf and every file.
    if not (ancestor and directory):
        _check_acl(handle)


@contextmanager
def _handle(path, *, directory=False, ancestor=False, create=False, write_time=False, share=1):
    # OPEN_REPARSE_POINT opens the link, not its target. No delete sharing while
    # the caller opens the checked path with OpenSSL or SQLite.
    path = Path(path).absolute()
    if ':' in path.name or path.drive.startswith('\\\\'):
        raise PermissionError('Expected a local private path')
    # A metadata-only handle is exempt from Windows share checks. Include
    # FILE_READ_DATA (FILE_LIST_DIRECTORY on directories) to enforce sharing.
    access = 0x80 | 0x01  # FILE_READ_ATTRIBUTES | FILE_READ_DATA
    if not (ancestor and directory):
        access |= 0x20000  # READ_CONTROL to query the object's security descriptor
    if write_time:
        access |= 0x100  # FILE_WRITE_ATTRIBUTES
    flags = 0x00200000 | (0x02000000 if directory else 0)
    h = _open(str(path), access, share, None, 4 if create else 3, flags, None)
    if h == w.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        _validate(h, directory, ancestor=ancestor)
        yield h
    finally:
        _close(h)


@contextmanager
def private_directory(path):
    path = Path(path).absolute()
    if not path.is_absolute() or path.drive.startswith('\\\\') or '..' in path.parts:
        raise PermissionError('Unsafe private directory path')
    # OPEN_REPARSE_POINT covers only the final component. Pin each component
    # below the drive root before looking up its child; release in reverse.
    with ExitStack() as stack:
        for parent in reversed(path.parents):
            if parent.name:
                stack.enter_context(_handle(parent, directory=True, ancestor=True, share=3))
        stack.enter_context(_handle(path, directory=True, share=3))
        if path.resolve(strict=True) != path:
            raise PermissionError('Unsafe private directory path')
        yield


@contextmanager
def signing_file(path, generate=None):
    """Called inside the private directory and account lock. Never replace a key."""
    if generate is not None and not os.path.lexists(path):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                temp = Path(out.name)
                _validate(msvcrt.get_osfhandle(out.fileno()))
                out.write(generate())
                out.flush()
                os.fsync(out.fileno())
            os.rename(temp, path)  # Windows fails if the destination exists
            temp = None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    with _handle(path):
        yield


def _check_sidecar(path):
    # SQLite can have a journal delete-pending while another connection opens.
    # Retry only native open errors; never suppress a failed link or ACL check.
    for attempt in range(4):
        try:
            with _handle(path, share=7):
                return
        except FileNotFoundError:
            return
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 303) or attempt == 3:
                raise
            time.sleep(0.01)


def database(path, *, readonly=False):
    """Open the checked database, never a substitute created by sqlite3."""
    with private_directory(path.parent), _handle(path, create=not readonly, share=3):
        for suffix in ('-journal', '-wal', '-shm'):
            _check_sidecar(path.with_name(path.name + suffix))
        mode = 'ro' if readonly else 'rw'
        return sqlite3.connect(path.absolute().as_uri() + '?mode=' + mode, uri=True, timeout=10)


def touch(path):
    with private_directory(path.parent), _handle(path, create=True, write_time=True, share=3) as h:
        now = w.FILETIME()
        _now(ct.byref(now))
        _checked(_set_time(h, None, None, ct.byref(now)))
