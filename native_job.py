"""Windows process-tree containment used by the native runner."""
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path as P
import subprocess as sp


def need(condition, message):
    if not condition:
        raise RuntimeError(message)

class Job:
    """Kill only the owned process tree, with assignment before execution."""
    class BASIC(C.Structure):
        _fields_=[('PerProcessUserTimeLimit',C.c_longlong),('PerJobUserTimeLimit',C.c_longlong),('LimitFlags',W.DWORD),('MinimumWorkingSetSize',C.c_size_t),('MaximumWorkingSetSize',C.c_size_t),('ActiveProcessLimit',W.DWORD),('Affinity',C.c_size_t),('PriorityClass',W.DWORD),('SchedulingClass',W.DWORD)]
    class IO(C.Structure):_fields_=[(x,C.c_ulonglong) for x in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
    def __init__(self):
        class EXT(C.Structure):_fields_=[('BasicLimitInformation',Job.BASIC),('IoInfo',Job.IO),('ProcessMemoryLimit',C.c_size_t),('JobMemoryLimit',C.c_size_t),('PeakProcessMemoryUsed',C.c_size_t),('PeakJobMemoryUsed',C.c_size_t)]
        self.k=C.WinDLL('kernel32',use_last_error=True);self.n=C.WinDLL('ntdll');self.handle=None;self.proc=None
        for name,restype,types in [('CreateJobObjectW',W.HANDLE,[C.c_void_p,W.LPCWSTR]),('SetInformationJobObject',W.BOOL,[W.HANDLE,C.c_int,C.c_void_p,W.DWORD]),('AssignProcessToJobObject',W.BOOL,[W.HANDLE,W.HANDLE]),('CloseHandle',W.BOOL,[W.HANDLE]),('TerminateJobObject',W.BOOL,[W.HANDLE,W.UINT])]:
            f=getattr(self.k,name);f.restype=restype;f.argtypes=types
        self.handle=self.k.CreateJobObjectW(None,None);need(self.handle,'CreateJobObject failed')
        ext=EXT();ext.BasicLimitInformation.LimitFlags=0x2000 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.k.SetInformationJobObject(self.handle,9,C.byref(ext),C.sizeof(ext)):
            self.close();raise C.WinError(C.get_last_error())
    def launch(self,args,env,stdout):
        try:
            self.proc=sp.Popen(args,env=env,cwd=str(P(args[0]).parent),stdout=stdout,stderr=sp.STDOUT,creationflags=0x00000004|0x08000000) # CREATE_SUSPENDED | CREATE_NO_WINDOW
            need(self.k.AssignProcessToJobObject(self.handle,int(self.proc._handle)),'Cannot assign suspended runner to owned job')
            resume=self.n.NtResumeProcess;resume.argtypes=[W.HANDLE];resume.restype=C.c_long
            need(resume(int(self.proc._handle))==0,'Cannot resume owned runner')
            return self.proc
        except BaseException:
            if self.proc and self.proc.poll() is None:self.proc.kill();self.proc.wait(timeout=10)
            self.close();raise
    def close(self):
        if self.handle:self.k.CloseHandle(self.handle);self.handle=None
        if self.proc and self.proc.poll() is None:self.proc.wait(timeout=20)
