"""The few places where Windows and Linux differ, kept in one file.

Everything else in Anexis calls these instead of asking which system it is on.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import psutil

IS_WINDOWS = sys.platform == "win32"


def spawn_kwargs(detached: bool = False) -> dict:
    """Keyword arguments that give a new program its own process group, so a
    timeout or a stop can end everything it started. `detached` also cuts it
    loose from this window, for a server that outlives the chat."""
    if not IS_WINDOWS:
        return {"start_new_session": True}
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    if detached:
        flags |= subprocess.DETACHED_PROCESS
    return {"creationflags": flags}


def kill_tree(pid: int) -> None:
    """Ends a program and everything it started. Never raises for one that is
    already gone."""
    try:
        parent = psutil.Process(pid)
        family = parent.children(recursive=True)
    except psutil.Error:
        parent, family = None, []
    if not IS_WINDOWS:
        try:  # the whole group at once, which also catches children that were handed off
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for proc in [*family, *([parent] if parent else [])]:
        try:
            proc.kill()
        except psutil.Error:
            pass
    psutil.wait_procs([*family, *([parent] if parent else [])], timeout=5)


class KillOnClose:
    """A Windows Job Object that ends every process in it when this process
    ends, however it ends: closed, crashed, or killed from Task Manager.

    Linux gets the same from process groups and the supervisor's own
    shutdown, but Windows has no signal a dying parent can rely on, so
    without this a killed desktop app left its brain (and the tool servers and
    commands the brain started, which join the job with it) running on with
    nobody to stop them. Children of a process in the job are in it too.
    On other systems, or if Windows refuses, this does nothing and says so."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    PROCESS_SET_QUOTA, PROCESS_TERMINATE = 0x0100, 0x0001

    def __init__(self) -> None:
        self.handle = None
        self.error = ""
        if not IS_WINDOWS:
            self.error = "only needed on Windows"
            return
        try:
            self._k32 = self._kernel32()
            handle = self._k32.CreateJobObjectW(None, None)
            if not handle:
                raise OSError(ctypes_last_error())
            info = self._limits()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            import ctypes

            if not self._k32.SetInformationJobObject(handle, self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                     ctypes.byref(info), ctypes.sizeof(info)):
                self._k32.CloseHandle(handle)
                raise OSError(ctypes_last_error())
            self.handle = handle
        except (OSError, AttributeError) as e:
            self.error = f"no job object: {e}"

    def add(self, pid: int) -> bool:
        """Puts a running process in the job. False (and `error` set) when it could not."""
        if not self.handle:
            return False
        proc = self._k32.OpenProcess(self.PROCESS_SET_QUOTA | self.PROCESS_TERMINATE, False, pid)
        if not proc:
            self.error = f"could not open process {pid}: {ctypes_last_error()}"
            return False
        try:
            if not self._k32.AssignProcessToJobObject(self.handle, proc):
                self.error = f"could not add process {pid}: {ctypes_last_error()}"
                return False
            return True
        finally:
            self._k32.CloseHandle(proc)

    @staticmethod
    def _kernel32():
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes, k32.CreateJobObjectW.restype = [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.OpenProcess.argtypes, k32.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes, k32.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
        return k32

    @staticmethod
    def _limits():
        import ctypes
        from ctypes import wintypes

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        return ExtendedLimits()


def ctypes_last_error() -> str:
    import ctypes

    code = ctypes.get_last_error()
    return f"Windows error {code}: {ctypes.FormatError(code).strip()}" if IS_WINDOWS else str(code)


def powershell() -> str:
    """PowerShell 7 when it is installed, the one built into Windows otherwise."""
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell"


def shell_argv(command: str) -> list[str]:
    """How to run one line of shell on this system."""
    if IS_WINDOWS:
        # In PowerShell a line that starts with a quoted path is a string, not
        # a program: "C:\x\tool.exe" --flag prints the path. The call
        # operator makes it run, which is what anyone writing that meant.
        shell = powershell()
        if not os.path.basename(shell).lower().startswith("pwsh"):
            command = ps51_chains(command)  # Windows PowerShell 5.1 has no && or ||
        command = _call_operator(command)
        return [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
    return ["/bin/sh", "-c", command]


def _call_operator(command: str) -> str:
    stripped = command.lstrip()
    return "& " + stripped if stripped.startswith(('"', "'")) else command


def _split_chain(command: str) -> list[str]:
    """Splits a line on && and || outside quotes, keeping the operators."""
    parts, current, quote, i = [], [], "", 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif command[i:i + 2] in ("&&", "||"):
            parts += ["".join(current).strip(), command[i:i + 2]]
            current, i = [], i + 2
            continue
        current.append(ch)
        i += 1
    return [*parts, "".join(current).strip()]


def ps51_chains(command: str) -> str:
    """`a && b || c` the way Windows PowerShell 5.1 understands it:
    a; if ($?) { b; if (-not $?) { c } }. Models write && all the time, and
    5.1 rejects the whole line for it."""
    parts = _split_chain(command)
    if len(parts) == 1:
        return command
    out = _call_operator(parts[-1])
    for i in range(len(parts) - 2, 0, -2):
        test = "$?" if parts[i] == "&&" else "-not $?"
        out = f"{_call_operator(parts[i - 1])}; if ({test}) {{ {out} }}"
    return out


def program_argv(path: str) -> list[str]:
    """How to start a program given by path. A Python script runs with the
    Python Anexis itself runs on: Windows cannot start a .py file directly,
    and a script's own shebang may point at a Python without Anexis's packages."""
    if path.lower().endswith(".py") and os.path.isfile(path):
        return [sys.executable, path]
    return [path]


def interactive_shell() -> list[str]:
    """The shell a terminal panel opens."""
    if IS_WINDOWS:
        return [powershell(), "-NoLogo"]
    return [os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"]


def private_file(path) -> None:
    """Readable only by the owner. Windows keeps files in the user profile
    private already, and chmod means nothing there."""
    if not IS_WINDOWS:
        os.chmod(path, 0o600)


def _words(pid: int) -> list[str] | None:
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return [re.split(r"[\\/]", part)[-1].lower() for part in proc.cmdline()]
    except psutil.Error:
        return None


def is_running(pid: int) -> bool:
    return _words(pid) is not None


def is_anexis_server(pid: int) -> bool:
    """True only when that process really is `anexis serve`, so a stale pid
    file can never get some other program stopped."""
    words = _words(pid) or []
    return "serve" in words and any(w in ("anexis", "anexis.exe") for w in words)


def stop_process(pid: int, grace: float = 10.0) -> None:
    """Asks a program to stop, and ends it for real when it does not. Whatever
    it started (tool servers, a running command) is ended with it, so nothing
    is left behind without a parent."""
    try:
        proc = psutil.Process(pid)
        family = proc.children(recursive=True)
        proc.terminate()
        try:
            proc.wait(grace)
        except psutil.TimeoutExpired:
            kill_tree(pid)
    except psutil.Error:
        return
    for child in family:
        try:
            child.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(family, timeout=5)


def find_program(name: str, search_path: str | None = None) -> str:
    """The full path of a program given by name. On Windows a tool installed
    by npm is a .cmd file, which only starts when named in full."""
    if os.path.dirname(name):
        return name
    return shutil.which(name, path=search_path) or name


def memory_gb() -> float:
    return psutil.virtual_memory().total / 1024**3


def open_with_default_app(path: str) -> None:
    """Opens a file, folder or link the way a double click would. The path is
    handed over as one argument, never as part of a shell line."""
    if IS_WINDOWS:
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path], **spawn_kwargs())
    else:
        opener = shutil.which("xdg-open")
        if not opener:
            raise OSError("No program to open things with (xdg-open is missing)")
        subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **spawn_kwargs())


def bundled_runtime() -> Path | None:
    """The folder the Windows installer put Python, Node and uv in, when this
    is the installed app."""
    given = os.environ.get("ANEXIS_RUNTIME")
    return Path(given) if given and Path(given).is_dir() else None
