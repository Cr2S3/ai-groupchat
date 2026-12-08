"""Own all Windows subprocesses launched for one executor, including CLI wrappers."""
import asyncio
import ctypes
from ctypes import wintypes as w


kernel = ctypes.WinDLL("kernel32", use_last_error=True)


def api(name, result, *args):
    fn = getattr(kernel, name)
    fn.restype = result
    fn.argtypes = args
    return fn


def checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


create_job = api("CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
set_info = api("SetInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
query = api("QueryInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID)
open_process = api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
assign = api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
terminate = api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
close = api("CloseHandle", w.BOOL, w.HANDLE)


snapshot_threads = api("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
thread_first = api("Thread32First", w.BOOL, w.HANDLE, w.LPVOID)
thread_next = api("Thread32Next", w.BOOL, w.HANDLE, w.LPVOID)
open_thread = api("OpenThread", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
resume_thread = api("ResumeThread", w.DWORD, w.HANDLE)


class ThreadEntry(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("tid", w.DWORD),
                ("pid", w.DWORD), ("priority", w.LONG), ("delta", w.LONG), ("flags", w.DWORD)]


class Limits(ctypes.Structure):
    _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", w.DWORD), ("working_set_min", ctypes.c_size_t),
                ("working_set_max", ctypes.c_size_t), ("process_limit", w.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [("limits", Limits), ("io_counters", ctypes.c_uint64 * 6),
                ("memory_limits_and_peaks", ctypes.c_size_t * 4)]


class Accounting(ctypes.Structure):
    _fields_ = [("times", ctypes.c_int64 * 4), ("faults", w.DWORD), ("total", w.DWORD),
                ("active", w.DWORD), ("terminated", w.DWORD)]


class WindowsJob:
    def __init__(self, allow_breakaway: bool = True):
        self.handle = checked(create_job(None, None))
        limits = ExtendedLimits()
        limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if allow_breakaway:
            # JOB_OBJECT_LIMIT_BREAKAWAY_OK：只有明确要求"脱离进程组"（CREATE_BREAKAWAY_FROM_JOB）的子进程才能出去。
            # Codex 的 Windows 沙箱可能需要这样启动它自己的命令执行进程；不允许的话会报"命令运行服务不可用"。
            # 普通子进程（cmd 外壳、node 等）仍然留在组里，停止时照样整组清理。
            limits.limits.flags |= 0x0800
        try:
            checked(set_info(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        except BaseException:
            close(self.handle)
            raise

    def attach(self, pid):
        process = checked(open_process(0x0101, False, pid))  # SET_QUOTA | TERMINATE
        try:
            checked(assign(self.handle, process))
        finally:
            close(process)
        # CREATE_SUSPENDED leaves the primary thread parked until job ownership is established.
        snapshot = snapshot_threads(4, 0)  # TH32CS_SNAPTHREAD
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = ThreadEntry()
            entry.size = ctypes.sizeof(entry)
            found = thread_first(snapshot, ctypes.byref(entry))
            while found:
                if entry.pid == pid:
                    thread = checked(open_thread(2, False, entry.tid))
                    try:
                        if resume_thread(thread) == 0xffffffff:
                            raise ctypes.WinError(ctypes.get_last_error())
                        return
                    finally:
                        close(thread)
                found = thread_next(snapshot, ctypes.byref(entry))
            raise RuntimeError("找不到执行者的初始线程")
        finally:
            close(snapshot)

    async def stop(self):
        checked(terminate(self.handle, 1))
        usage = Accounting()
        for _ in range(200):
            checked(query(self.handle, 1, ctypes.byref(usage), ctypes.sizeof(usage), None))
            if not usage.active:
                checked(close(self.handle))
                self.handle = None
                return
            await asyncio.sleep(.025)
        raise RuntimeError("Windows 仍有属于此执行者的进程在运行")
