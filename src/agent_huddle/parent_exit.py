"""Bind a host-owned one-shot listener to the process that started it, through an OS exit event, never a timer.

A host that runs `watch --requests-only --once --stop-with-parent` as a chat's background command expects it to
end with the chat. Some hosts end the chat but not its children: after host restarts, one-shot watches ran on
under init for days, holding their seat's listener lease and competing for the restarted chat's wakes. kqueue
(macOS, BSD), a pidfd (Linux 5.3 and later) or a process handle (Windows) reports the parent's exit; a pipe or an
event cancels the wait. The same handle answers "has it exited?" at once, so a listener can check before it
reserves a request instead of trusting that the exit event has already been seen.

The starter's pid is read when this module loads, which the CLI does first. A starter that exits later, while the
mailbox opens or the listener lease is taken, is still the one followed, and it is found gone at once.

Best effort, not a guarantee. Without an exit event alive() rereads the parent pid, so a listener never admits a
request for a starter that has gone, but nothing polls: a quiet listener holds its lease until mail wakes it. A
starter that exits before this module loads has already handed this process to an adopter: init (pid 1), and the
watch then reports no starter and runs unbound, or a Linux child subreaper, which it follows instead. On Windows a
venv's python.exe is a launcher that waits for this process; its parent, the host, is not inferred without a way
to check it, so such a watch says it is unbound. A hard guarantee needs the launcher to pass its own identity or
an inherited lifetime handle.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import os
import select
import sys
import threading

STARTER = os.getppid()  # the process that started this one, read as early as this process can


def _note(text: str) -> None:
    """One line on stderr. A watch that is not bound to its starter must say so, never claim it silently."""
    if sys.stderr is None:  # pythonw: no stderr
        return
    try:
        print(f"agent-huddle: --stop-with-parent: {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):  # a closed or broken stderr
        pass


class _ParentExit:
    """One cancellable wait for a process to exit. ProcessLookupError when it has already gone."""

    def __init__(self, pid: int):
        if os.name == "nt":
            self._windows(pid)
            return
        if hasattr(select, "kqueue"):
            queue = select.kqueue()
            try:
                queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, fflags=select.KQ_NOTE_EXIT,
                                             flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT)], 0)
            except BaseException:
                queue.close()
                raise
            self._exit, self._close_exit = queue.fileno(), queue.close  # readable once the exit event is due
        elif hasattr(os, "pidfd_open"):
            fd = os.pidfd_open(pid)  # OSError (ENOSYS) before Linux 5.3: the caller then reports an unbound watch
            self._exit, self._close_exit = fd, lambda: os.close(fd)
        else:
            raise OSError("this system has no process exit event")
        try:
            self._cancel_read, self._cancel_write = os.pipe()
        except BaseException:
            self._close_exit()
            raise

    def _windows(self, pid: int) -> None:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetCurrentProcess.argtypes = []
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        times = ctypes.POINTER(wintypes.FILETIME)
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, times, times, times, times]
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateEventW.restype = wintypes.HANDLE
        kernel.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                                  wintypes.DWORD]
        kernel.WaitForMultipleObjects.restype = wintypes.DWORD
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]

        def created(handle) -> int:
            start, _end, _kernel, _user = (wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle, ctypes.byref(start), ctypes.byref(_end), ctypes.byref(_kernel),
                                          ctypes.byref(_user)):
                raise ctypes.WinError(ctypes.get_last_error())
            return start.dwHighDateTime << 32 | start.dwLowDateTime

        process = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE, QUERY_LIMITED_INFORMATION
        if not process:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: no process has this ID
                raise ProcessLookupError(pid)
            raise ctypes.WinError(error)
        try:
            # Windows reuses process IDs and never reparents. A process created after this one cannot have
            # started it: the starter has exited and its ID now names another process.
            if created(process) > created(kernel.GetCurrentProcess()):
                raise ProcessLookupError(pid)
            cancel = kernel.CreateEventW(None, True, False, None)
            if not cancel:
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            kernel.CloseHandle(process)
            raise
        self._kernel, self._handles = kernel, (wintypes.HANDLE * 2)(process, cancel)

    def exited(self) -> bool:
        """Whether the process has exited, without waiting."""
        if os.name == "nt":
            return self._kernel.WaitForSingleObject(self._handles[0], 0) == 0  # WAIT_OBJECT_0
        return bool(select.select([self._exit], [], [], 0)[0])

    def wait(self) -> bool:
        """Block until the process exits (True) or cancel() is called (False)."""
        if os.name == "nt":
            return self._kernel.WaitForMultipleObjects(2, self._handles, False, 0xFFFFFFFF) == 0  # INFINITE
        ready, _, _ = select.select([self._exit, self._cancel_read], [], [])
        return self._exit in ready

    def cancel(self) -> None:
        if os.name == "nt":
            self._kernel.SetEvent(self._handles[1])
        else:
            os.write(self._cancel_write, b"x")

    def close(self) -> None:
        if os.name == "nt":
            for handle in self._handles:
                self._kernel.CloseHandle(handle)
            return
        self._close_exit()
        os.close(self._cancel_read)
        os.close(self._cancel_write)


@contextmanager
def stop_when_parent_exits(stop: Callable[[], None]):
    """While inside, call stop() once when the process that started this one exits; yield alive(), checked at once.

    The starter is STARTER, read when this module loaded. If it is already gone, stop() runs on entry. When it
    cannot be followed by an exit event (parent pid 1 or 0 when loaded, as for a detached start, a container's first
    process, or a starter that exited before this module loaded; a Windows venv launcher; no exit event on this
    system), a line on stderr says the watch is unbound. On POSIX alive() then still reports a starter that has
    since exited (this process was reparented), so a listener never takes a request for it. Each outcome other than
    a followed starter writes one line on stderr.
    """
    parent = STARTER
    waiter = None
    gone = None
    unbound = None
    if parent <= 1:
        unbound = ("there is no starting process to follow (it was started detached or by a container's init, "
                   "or its starter exited before the watch loaded)")
    elif os.name == "nt" and getattr(sys, "_base_executable", sys.executable) != sys.executable:
        unbound = "the process that started this watch is the venv launcher, which waits for it"
    else:
        try:
            waiter = _ParentExit(parent)
        except ProcessLookupError:
            gone = "the process that started this watch has exited"
        except OSError as error:
            unbound = f"cannot follow the process that started this watch ({type(error).__name__})"
    reparents = os.name != "nt" and parent > 1  # POSIX: a starter's exit reparents this process at once
    if gone is None and reparents and os.getppid() != parent:  # it exited while the wait was being set up
        gone = "the process that started this watch has exited"
    if gone is not None:
        if waiter is not None:
            waiter.close()
            waiter = None
        _note(gone + "; stopping")
        stop()
    elif unbound is not None:
        _note(unbound + ("; waiting unbound, checking it only before taking a request" if reparents
                         else "; waiting unbound"))
    worker = None
    if waiter is not None:
        def run():
            if waiter.wait():
                stop()

        worker = threading.Thread(target=run, name="huddle-parent-exit", daemon=True)
        worker.start()
    try:
        if gone is not None:
            yield lambda: False
        elif waiter is not None:
            yield lambda: not waiter.exited()
        elif reparents:
            yield lambda: os.getppid() == parent
        else:
            yield lambda: True
    finally:
        if waiter is not None:
            waiter.cancel()
            worker.join()
            waiter.close()
