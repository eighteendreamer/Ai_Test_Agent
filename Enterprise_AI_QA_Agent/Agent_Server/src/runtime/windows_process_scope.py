"""Windows creation-time Job membership; no post-spawn assignment or PID kill."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as W
import logging
import os
import subprocess
import threading
import time
from datetime import datetime,timezone
from uuid import uuid4

LOGGER=logging.getLogger(__name__)


class _StartupInfo(ctypes.Structure):
    _fields_=[("cb",W.DWORD),("lpReserved",W.LPWSTR),("lpDesktop",W.LPWSTR),("lpTitle",W.LPWSTR),
        *((name,W.DWORD) for name in ("dwX","dwY","dwXSize","dwYSize","dwXCountChars","dwYCountChars",
            "dwFillAttribute","dwFlags")),("wShowWindow",W.WORD),("cbReserved2",W.WORD),
        ("lpReserved2",ctypes.c_void_p),("hStdInput",W.HANDLE),("hStdOutput",W.HANDLE),("hStdError",W.HANDLE)]


class _StartupInfoEx(ctypes.Structure):
    _fields_=[("StartupInfo",_StartupInfo),("lpAttributeList",ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_=[("hProcess",W.HANDLE),("hThread",W.HANDLE),("dwProcessId",W.DWORD),("dwThreadId",W.DWORD)]


def _creation_api():
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    signatures={
        "CreateJobObjectW":([ctypes.c_void_p,W.LPCWSTR],W.HANDLE),
        "QueryInformationJobObject":([W.HANDLE,ctypes.c_int,ctypes.c_void_p,W.DWORD,ctypes.POINTER(W.DWORD)],W.BOOL),
        "InitializeProcThreadAttributeList":([ctypes.c_void_p,W.DWORD,W.DWORD,ctypes.POINTER(ctypes.c_size_t)],W.BOOL),
        "UpdateProcThreadAttribute":([ctypes.c_void_p,W.DWORD,ctypes.c_size_t,ctypes.c_void_p,ctypes.c_size_t,
            ctypes.c_void_p,ctypes.c_void_p],W.BOOL),
        "DeleteProcThreadAttributeList":([ctypes.c_void_p],None),
        "CreateProcessW":([W.LPCWSTR,W.LPWSTR,ctypes.c_void_p,ctypes.c_void_p,W.BOOL,W.DWORD,
            ctypes.c_void_p,W.LPCWSTR,ctypes.POINTER(_StartupInfoEx),ctypes.POINTER(_ProcessInformation)],W.BOOL),
    }
    for name,(args,result) in signatures.items():
        function=getattr(kernel,name)
        function.argtypes=args
        function.restype=result
    return kernel


def _require(result,operation):
    if not result:
        code=ctypes.get_last_error()
        raise OSError(code,f"Windows contained process {operation} failed (winerror={code})")


class WindowsChildProcess:
    def __init__(self,handle,pid,stdin,stdout,scope):
        self._handle,self.pid,self.stdin,self.stdout,self.scope=handle,pid,stdin,stdout,scope

    def wait(self,timeout=10):
        import win32event
        import win32process
        if self._handle is None:
            raise RuntimeError("Windows child process handle is closed")
        status=win32event.WaitForSingleObject(self._handle,max(0,int(timeout*1000)))
        if status!=win32event.WAIT_OBJECT_0:
            raise TimeoutError("Windows contained child did not exit")
        return win32process.GetExitCodeProcess(self._handle)

    def close(self):
        import win32api
        if self._handle is not None:
            self.wait()
            self.stdin.close()
            self.stdout.close()
            win32api.CloseHandle(self._handle)
            self._handle=None


class WindowsProcessScope:
    def __init__(self):
        if os.name!="nt":
            raise OSError("Windows process scope is unavailable on this platform")
        import win32job
        import pywintypes
        handle=_creation_api().CreateJobObjectW(None,None)
        _require(handle,"create_job")
        self._job=pywintypes.HANDLE(handle)
        self._lock=threading.RLock()
        self.closed=False
        self._closing=False
        self._exit_handles=[]
        self.scope_id=uuid4().hex
        self.spawned_roots=0
        self._closure=None
        try:
            limits=win32job.QueryInformationJobObject(self._job,win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"]=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self._job,win32job.JobObjectExtendedLimitInformation,limits)
        except BaseException:
            self._job.Close()
            self.closed=True
            raise

    def active_processes(self):
        import win32job
        with self._lock:
            if self.closed:
                return 0
            return win32job.QueryInformationJobObject(self._job,
                win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]

    def descriptor(self):
        import psutil
        return {"scope_id":self.scope_id,"method":"windows_job_at_creation",
            "owner":{"pid":os.getpid(),"created_at":psutil.Process().create_time()}}

    def closure(self):
        if self._closure is None:
            raise RuntimeError("Native process scope has no confirmed closure")
        return dict(self._closure)

    def terminate(self):
        import win32job
        with self._lock:
            if not self.closed and not self._closing:
                self._exit_handles=self._member_handles()
                win32job.TerminateJobObject(self._job,1)
                self._closing=True

    def _member_handles(self):
        """Capture wait handles while Job membership still names the originals."""
        import pywintypes
        import win32api
        import win32con
        import win32job
        kernel=_creation_api()
        capacity=max(1,self.active_processes())+16
        deadline=time.monotonic()+10
        while True:
            data=ctypes.create_string_buffer(8+capacity*ctypes.sizeof(ctypes.c_size_t))
            length=W.DWORD()
            if kernel.QueryInformationJobObject(int(self._job),3,data,len(data),ctypes.byref(length)):
                break
            if ctypes.get_last_error()!=234 or time.monotonic()>=deadline:
                _require(False,"query_members")
            capacity=max(capacity*2,ctypes.cast(data,ctypes.POINTER(W.DWORD))[0]+16)
        count=ctypes.cast(data,ctypes.POINTER(W.DWORD))[1]
        members=(ctypes.c_size_t*count).from_buffer(data,8)
        handles=[]
        try:
            for pid in members:
                try:
                    handle=win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION|win32con.SYNCHRONIZE,False,pid)
                except pywintypes.error as exc:
                    if getattr(exc,"winerror",None)==87:
                        continue  # The captured member has already disappeared.
                    raise
                try:
                    if win32job.IsProcessInJob(handle,self._job):
                        handles.append(handle)
                        handle=None
                finally:
                    if handle is not None:
                        handle.Close()  # Reused PID or membership query failure.
            return handles
        except BaseException:
            for handle in handles: handle.Close()
            raise

    def close(self,*,timeout=10):
        with self._lock:
            if self.closed:
                return
            self.terminate()
            deadline=time.monotonic()+timeout
            import win32event
            for handle in self._exit_handles:
                status=win32event.WaitForSingleObject(handle,max(0,int((deadline-time.monotonic())*1000)))
                if status!=win32event.WAIT_OBJECT_0:
                    raise TimeoutError("Windows browser Job member has not signalled exit")
            while self.active_processes():
                if time.monotonic()>=deadline:
                    raise TimeoutError("Windows browser Job still has active processes")
                time.sleep(.01)
            self._job.Close()
            self._closure={"scope_id":self.scope_id,"method":"windows_job_wait_handles_and_accounting_zero",
                "closed_at":datetime.now(timezone.utc).isoformat().replace("+00:00","Z"),"active_processes":0,
                "waited_processes":len(self._exit_handles),"spawned_roots":self.spawned_roots}
            for handle in self._exit_handles: handle.Close()
            self._exit_handles=[]
            self.closed=True
            LOGGER.info("browser_process_scope_closed",extra={"active_processes":0,"scope_method":"windows_job"})

    def spawn(self,argv,*,env,stderr_fd=2):
        """CreateProcessW assigns JOB_LIST before the initial thread can run.

        CPython 3.11 and locked pywin32 312 expose no STARTUPINFOEX job list.
        Keep this narrow ctypes boundary; existing pywin32 owns Job lifecycle.
        References: Microsoft UpdateProcThreadAttribute / CreateProcessW and
        local codex utils/pty/src/win/job.rs (post-spawn fallback not adopted).
        """
        import msvcrt
        import win32api
        import win32con
        with self._lock:
            if self.closed or self._closing:
                raise RuntimeError("Windows process scope is closed")
            kernel=_creation_api()
            size=ctypes.c_size_t()
            kernel.InitializeProcThreadAttributeList(None,2,0,ctypes.byref(size))
            if not size.value:
                _require(False,"size_attributes")
            storage=ctypes.create_string_buffer(size.value)
            _require(kernel.InitializeProcThreadAttributeList(storage,2,0,ctypes.byref(size)),"initialize_attributes")
            descriptors=[]
            streams=[]
            process=_ProcessInformation()
            try:
                child_in,parent_in=os.pipe()
                descriptors.extend((child_in,parent_in))
                parent_out,child_out=os.pipe()
                descriptors.extend((parent_out,child_out))
                child_err=os.dup(stderr_fd) if stderr_fd is not None else os.open(os.devnull,os.O_WRONLY)
                descriptors.append(child_err)
                for descriptor in (child_in,child_out,child_err):
                    os.set_inheritable(descriptor,True)
                inherited=(W.HANDLE*3)(*(msvcrt.get_osfhandle(fd) for fd in (child_in,child_out,child_err)))
                jobs=(W.HANDLE*1)(int(self._job))
                # WinBase.h ProcThreadAttributeValue: INPUT | HandleList(2) / JobList(13).
                for attribute,values in ((0x20002,inherited),(0x2000D,jobs)):
                    _require(kernel.UpdateProcThreadAttribute(storage,0,attribute,values,
                        ctypes.sizeof(values),None,None),"set_creation_attribute")
                startup=_StartupInfoEx()
                startup.StartupInfo.cb=ctypes.sizeof(startup)
                startup.StartupInfo.dwFlags=win32con.STARTF_USESTDHANDLES|win32con.STARTF_USESHOWWINDOW
                startup.StartupInfo.hStdInput,startup.StartupInfo.hStdOutput,startup.StartupInfo.hStdError=inherited
                startup.lpAttributeList=ctypes.cast(storage,ctypes.c_void_p)
                command=ctypes.create_unicode_buffer(subprocess.list2cmdline(list(argv)))
                environment=ctypes.create_unicode_buffer("\0".join(f"{key}={env[key]}" for key in sorted(env,key=str.upper))+"\0\0")
                _require(kernel.CreateProcessW(str(argv[0]),command,None,None,True,
                    win32con.CREATE_NO_WINDOW|win32con.CREATE_UNICODE_ENVIRONMENT|0x80000,
                    environment,None,ctypes.byref(startup),ctypes.byref(process)),"create")
                self.spawned_roots+=1
                win32api.CloseHandle(process.hThread)
                process.hThread=None
                stdin=os.fdopen(parent_in,"wb",buffering=0)
                streams.append(stdin)
                descriptors.remove(parent_in)
                stdout=os.fdopen(parent_out,"rb",buffering=0)
                streams.append(stdout)
                descriptors.remove(parent_out)
                LOGGER.info("browser_driver_process_created",extra={"process_pid":process.dwProcessId,
                    "scope_method":"windows_job_at_creation"})
                return WindowsChildProcess(process.hProcess,process.dwProcessId,stdin,stdout,self)
            except BaseException:
                try:
                    if process.hProcess:
                        self.close()
                finally:
                    for stream in streams: stream.close()
                    if process.hProcess: win32api.CloseHandle(process.hProcess)
                raise
            finally:
                if process.hThread:
                    win32api.CloseHandle(process.hThread)
                for descriptor in descriptors:
                    os.close(descriptor)
                kernel.DeleteProcThreadAttributeList(storage)
