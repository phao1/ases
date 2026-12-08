"""Windows calls loaded only on Windows."""

import ctypes as ct
import os
from ctypes import wintypes as wt
from pathlib import Path
from typing import BinaryIO

import msvcrt

from ases.platform import KILLED_EXIT_CODE

_kernel32 = ct.WinDLL("kernel32", use_last_error=True)
_INVALID_HANDLE = wt.HANDLE(-1).value
CREATE_SUSPENDED = 0x00000004


def _api(name: str, restype: type, *argtypes: type) -> ct._CFuncPtr:
    function = getattr(_kernel32, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


class _ThreadEntry(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("thread_id", wt.DWORD),
                ("process_id", wt.DWORD), ("base_priority", wt.LONG), ("delta_priority", wt.LONG),
                ("flags", wt.DWORD)]


class _BasicLimits(ct.Structure):
    _fields_ = [("process_time", ct.c_longlong), ("job_time", ct.c_longlong), ("flags", wt.DWORD),
                ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t), ("active_processes", wt.DWORD),
                ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling_class", wt.DWORD)]


class _JobLimits(ct.Structure):
    _fields_ = [("basic", _BasicLimits), ("io_counters", ct.c_ulonglong * 6),
                ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
                ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t)]


class _MemoryStatus(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("load", wt.DWORD), ("total", ct.c_ulonglong), ("available", ct.c_ulonglong),
                ("pagefile", ct.c_ulonglong * 2), ("virtual", ct.c_ulonglong * 3)]


_create_job = _api("CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
_set_job = _api("SetInformationJobObject", wt.BOOL, wt.HANDLE, wt.INT, wt.LPVOID, wt.DWORD)
_assign_job = _api("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
_terminate_job = _api("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
_open_process = _api("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_snapshot = _api("CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD)
_first_thread = _api("Thread32First", wt.BOOL, wt.HANDLE, ct.POINTER(_ThreadEntry))
_next_thread = _api("Thread32Next", wt.BOOL, wt.HANDLE, ct.POINTER(_ThreadEntry))
_open_thread = _api("OpenThread", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_resume_thread = _api("ResumeThread", wt.DWORD, wt.HANDLE)
_close = _api("CloseHandle", wt.BOOL, wt.HANDLE)
_create_file = _api("CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
_file_type = _api("GetFileType", wt.DWORD, wt.HANDLE)
_file_info = _api("GetFileInformationByHandleEx", wt.BOOL, wt.HANDLE, wt.INT, wt.LPVOID, wt.DWORD)
_memory_status = _api("GlobalMemoryStatusEx", wt.BOOL, ct.POINTER(_MemoryStatus))


def _resume_initial_thread(pid: int) -> None:
    # Popen closes CreateProcess's thread handle. The suspended process has yet to run any code.
    snapshot = _snapshot(0x04, 0)  # TH32CS_SNAPTHREAD
    if snapshot == _INVALID_HANDLE:
        raise ct.WinError(ct.get_last_error())
    try:
        entry = _ThreadEntry(size=ct.sizeof(_ThreadEntry))
        found = _first_thread(snapshot, ct.byref(entry))
        while found:
            if entry.process_id == pid:
                thread = _open_thread(0x0002, False, entry.thread_id)  # THREAD_SUSPEND_RESUME
                if not thread:
                    raise ct.WinError(ct.get_last_error())
                try:
                    if _resume_thread(thread) == 0xFFFFFFFF:
                        raise ct.WinError(ct.get_last_error())
                finally:
                    _close(thread)
                return
            entry.size = ct.sizeof(_ThreadEntry)
            found = _next_thread(snapshot, ct.byref(entry))
        raise OSError("Could not find the suspended process thread")
    finally:
        _close(snapshot)


class Job:
    def __enter__(self) -> "Job":
        self.handle = _create_job(None, None)
        if not self.handle:
            raise ct.WinError(ct.get_last_error())
        limits = _JobLimits()
        limits.basic.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _set_job(self.handle, 9, ct.byref(limits), ct.sizeof(limits)):  # JobObjectExtendedLimitInformation
            error = ct.WinError(ct.get_last_error())
            self.close()
            raise error
        return self

    def start(self, pid: int) -> None:
        process = _open_process(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not process:
            raise ct.WinError(ct.get_last_error())
        try:
            if not _assign_job(self.handle, process):
                raise ct.WinError(ct.get_last_error())
        finally:
            _close(process)
        _resume_initial_thread(pid)

    def kill(self) -> None:
        if self.handle and not _terminate_job(self.handle, KILLED_EXIT_CODE):
            error = ct.WinError(ct.get_last_error())
            self.close()
            raise error

    def close(self) -> None:
        if self.handle:
            _close(self.handle)
            self.handle = None

    def __exit__(self, *_exc: object) -> None:
        self.close()


def open_nofollow(path: Path) -> BinaryIO:
    name = str(path.absolute())
    if not name.startswith("\\\\?\\"):
        name = "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name
    # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT
    handle = _create_file(name, 0x80000000, 7, None, 3, 0x00200000, None)
    if handle == _INVALID_HANDLE:
        raise ct.WinError(ct.get_last_error())
    try:
        if _file_type(handle) != 1:  # FILE_TYPE_DISK
            raise ValueError("Expected a regular file")
        attributes = (wt.DWORD * 2)()
        if not _file_info(handle, 9, ct.byref(attributes), ct.sizeof(attributes)):  # FileAttributeTagInfo
            raise ct.WinError(ct.get_last_error())
        if attributes[0] & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise ValueError("Expected a regular file")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise
    return os.fdopen(fd, "rb")  # The descriptor now owns the Windows handle.


def physical_memory() -> tuple[int, int]:
    status = _MemoryStatus(size=ct.sizeof(_MemoryStatus))
    if not _memory_status(ct.byref(status)):
        raise ct.WinError(ct.get_last_error())
    return status.total, status.available
