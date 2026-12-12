"""Bind a host-owned one-shot listener to the process that started it, through an OS exit event, never a timer.

A host that runs `watch --requests-only --once --stop-with-parent` as a chat's background command expects it to
end with the chat. Some hosts end the chat but not its children: after host restarts, one-shot watches ran on
under init for days, holding their seat's listener lease and competing for the restarted chat's wakes. kqueue
(macOS, BSD), a pidfd (Linux 5.3 and later) or a process handle (Windows) reports the parent's exit; a pipe or an
event cancels the wait. The same handle answers "has it exited?" at once, so a listener can check before it
reserves a request instead of trusting that the exit event has already been seen.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import os
import select
import threading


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
            fd = os.pidfd_open(pid)  # OSError (ENOSYS) before Linux 5.3: the caller then follows nothing
            self._exit, self._close_exit = fd, lambda: os.close(fd)
        else:
            raise OSError("this system has no process exit event")
        self._cancel_read, self._cancel_write = os.pipe()

    def _windows(self, pid: int) -> None:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateEventW.restype = wintypes.HANDLE
        kernel.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                                  wintypes.DWORD]
        kernel.WaitForMultipleObjects.restype = wintypes.DWORD
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        process = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not process:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: no process has this ID
                raise ProcessLookupError(pid)
            raise ctypes.WinError(error)
        cancel = kernel.CreateEventW(None, True, False, None)
        if not cancel:
            kernel.CloseHandle(process)
            raise ctypes.WinError(ctypes.get_last_error())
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
    """While inside, call stop() once if the process that started this one exits; yield alive(), checked at once.

    A parent already gone when the wait begins calls stop() on entry. Started by init (parent pid 1, as a detached
    start or a container's first process is), or on a system with no exit event, nothing is followed and alive()
    stays true: a parent pid of 1 alone does not show the starter is gone. Windows may give a long-gone parent's ID
    to a new process; the listener then follows that one instead.
    """
    parent = os.getppid()
    waiter = None
    gone = False
    if parent > 1:
        try:
            waiter = _ParentExit(parent)
        except ProcessLookupError:
            gone = True
        except OSError:
            pass
    if waiter is not None and os.name != "nt" and os.getppid() != parent:  # it exited while the wait was set up
        waiter.close()
        waiter, gone = None, True
    if gone:
        stop()
    worker = None
    if waiter is not None:
        def run():
            if waiter.wait():
                stop()

        worker = threading.Thread(target=run, name="huddle-parent-exit", daemon=True)
        worker.start()
    try:
        yield (lambda: False) if gone else (lambda: True) if waiter is None else (lambda: not waiter.exited())
    finally:
        if waiter is not None:
            waiter.cancel()
            worker.join()
            waiter.close()
