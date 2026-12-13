"""Interruptible, cross-process file change hints for a local Huddle mailbox.

Subscribe before looking at the mailbox. After each hint recheck the addressed seat;
changes can coalesce, include unrelated writes, or precede commit. A request claim
under BEGIN IMMEDIATE observes the writer's commit or rollback, including in WAL mode.
No timer, database connection, service, or sender-side configuration is needed.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import ctypes
import math
import os
from pathlib import Path
import select
import sys
import time


class MailChanges(ExitStack):
    """One receiver. stop() may interrupt wait() from another thread. Close after wait exits."""

    # A commit in the same timestamp tick as the last one scanned, with the file's size unchanged, leaves an
    # identical snapshot. TICK covers local clocks (Windows NTFS ~15.6 ms, Linux before 6.13 4-10 ms); a stamp
    # in whole seconds (HFS+, FAT, ext3) gets COARSE_TICK. Files stamped by another machine's clock more than a
    # tick away from this one, as on a network share, are not covered.
    TICK = 0.05
    COARSE_TICK = 2.0

    def __init__(self, root: Path):
        super().__init__()
        self._root = Path(root)
        self._directory = self._root.stat()
        try:
            if os.name == "nt":
                self._windows(self._root)
            else:
                read, write = os.pipe()
                self.callback(os.close, read)
                self.callback(os.close, write)
                os.set_blocking(write, False)

                def stop():
                    try:
                        os.write(write, b"x")  # Remains readable, even for a wait started after stop.
                    except BlockingIOError:
                        pass

                self._stop = stop
                stop_only = select.poll()
                stop_only.register(read, select.POLLIN)
                self._wait_stop = stop_only.poll
                if hasattr(select, "kqueue"):
                    self._kqueue(self._root, read)
                elif sys.platform.startswith("linux"):
                    self._inotify(self._root, read)
                else:
                    raise OSError("this system does not support mailbox change notifications")
            self._take(self._files())
        except BaseException:
            self.close()
            raise

    def _files(self):
        # A read-only WAL connection can create and remove empty sidecars of its own.
        # Only actual database/WAL writes warrant a new mailbox query.
        if not os.path.samestat(self._root.stat(), self._directory):
            raise OSError("watched mailbox directory was replaced")
        files = []
        for name in ("mailbox.sqlite3", "mailbox.sqlite3-wal", "network.sqlite3", "network.sqlite3-wal"):
            try:
                info = (self._root / name).stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if info.st_size:
                files.append((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        return files

    def _take(self, files) -> None:
        # Like git's racy-clean rule: a snapshot taken within a tick of a file's last write cannot vouch that
        # no later write landed in that tick, so the next hint wakes even if the snapshot looks the same.
        now = time.time_ns()
        self._last_files = files
        remaining = None  # nanoseconds until the snapshot settles
        coarse = False
        for *_, stamp in files:
            tick = (self.COARSE_TICK if stamp % 10**9 == 0 else self.TICK) * 1e9
            if abs(now - stamp) < tick:
                remaining = max(remaining or 0, stamp + tick - now)
                coarse = coarse or tick == self.COARSE_TICK * 1e9
        self._settled = remaining is None
        # When a snapshot left ambiguous by a whole-second stamp settles (monotonic); None on the fine-clock path.
        self._coarse = time.monotonic() + min(self.COARSE_TICK, remaining / 1e9) if coarse else None

    def stop(self) -> None:
        """Interrupt this receiver, including subsequent waits."""
        self._stop()

    def wait_stop(self, timeout: float) -> bool:
        """True on stop, False after the full delay. Leave pending mail for the next scan."""
        deadline = time.monotonic() + timeout
        while True:
            if self._wait_stop(math.ceil(timeout * 1000)):
                return True
            # A Windows wait can time out just before the monotonic deadline.
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return False

    def wait(self, timeout: float | None = None) -> bool:
        """True on a mailbox file change; False on timeout or stop. Quiescence blocks in the kernel."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._wait(None if deadline is None else max(0, deadline - time.monotonic())):
            files = self._files()
            if files == self._last_files:
                if self._settled:
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    continue
                if self._coarse is not None:
                    files = self._settle(self._coarse, deadline)
                    if files is None:
                        return False
                    self._take(files)
                    return True
                # A read can create and remove empty WAL sidecars. Coalesce identical hints
                # for one tick before rescanning so the scan cannot keep waking itself.
                # Only stop interrupts this wait. A commit during it is covered by the scan.
                delay = self.TICK if deadline is None else min(self.TICK, max(0, deadline - time.monotonic()))
                if self.wait_stop(delay):
                    return False
                files = self._files()
            self._take(files)
            return True
        return False

    def _settle(self, settled: float, deadline: float | None):
        """Wait out a whole-second snapshot's ambiguity, then return the files to rescan once; None on stop.

        Rescanning on every identical hint meanwhile would let a reader's own WAL sidecars wake it about twenty
        times a second. A changed snapshot ends the wait at once, and so does the caller's deadline.
        """
        end = settled if deadline is None else min(settled, deadline)
        # A timed receiver must still check the seat and reserve the request before its
        # deadline. Leave one fine tick for that work when the caller has time for it.
        if deadline is not None and deadline - time.monotonic() > self.TICK:
            end = min(end, deadline - self.TICK)
        while True:
            # A busy directory may always have another hint, even for a zero-time wait.
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None if self._wait_stop(0) else self._files()
            if not self._wait(remaining):
                if self._wait_stop(0):
                    return None
                continue  # A Windows wait can time out just before the monotonic deadline.
            files = self._files()
            if files != self._last_files:
                return files

    def _kqueue(self, root, stop_fd):
        queue = self.enter_context(closing(select.kqueue()))
        watched = {}

        def close_files():
            for fd in watched.values():
                os.close(fd)

        self.callback(close_files)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        self.callback(os.close, directory)
        flags = select.KQ_EV_ADD | select.KQ_EV_CLEAR
        changes = select.KQ_NOTE_WRITE | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE

        def observe(fd):
            return select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=flags, fflags=changes)

        stop = select.kevent(stop_fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)
        queue.control([observe(directory), stop], 0)

        # SQLite's rollback journal appears/disappears at commit; a pre-existing WAL
        # needs a vnode watch of its own. Never open/close a database or SHM fd
        # here: on POSIX that would release SQLite's locks in this process.
        def refresh():
            for name in ("mailbox.sqlite3-wal", "network.sqlite3-wal",
                         "mailbox.sqlite3-journal", "network.sqlite3-journal"):
                fd = watched.get(name)
                try:
                    entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    entry = None
                if fd is not None and entry is not None and os.path.samestat(os.fstat(fd), entry):
                    continue
                if fd is not None:
                    os.close(watched.pop(name))
                if entry is not None:
                    try:
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    except FileNotFoundError:
                        continue
                    watched[name] = fd
                    queue.control([observe(fd)], 0)

        refresh()

        def wait(timeout=None):
            events = queue.control(None, 16, timeout)
            if not events or any(e.ident == stop_fd for e in events):
                return False
            for e in events:
                if e.ident == directory:
                    if e.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE):
                        raise OSError("watched mailbox directory moved or removed")
                    refresh()
            return True

        self._wait = wait

    def _inotify(self, root, stop_fd):
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "cannot open inotify")
        self.callback(os.close, fd)
        # IN_MODIFY, MOVED_FROM/TO, CREATE, DELETE, DELETE_SELF, MOVE_SELF. Observing
        # directory contents includes WAL creation AND subsequent in-place writes.
        mask = 0x2 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800
        if libc.inotify_add_watch(fd, os.fsencode(root), mask) < 0:
            raise OSError(ctypes.get_errno(), "cannot watch mailbox directory")
        poll = select.poll()
        poll.register(stop_fd, select.POLLIN)
        poll.register(fd, select.POLLIN)

        def wait(timeout=None):
            ready = dict(poll.poll(None if timeout is None else math.ceil(timeout * 1000)))
            if stop_fd in ready or fd not in ready:
                return False
            os.read(fd, 65536)  # One or more hints. The mailbox query determines whether to wake.
            return True

        self._wait = wait

    def _windows(self, root):
        from ctypes import wintypes
        from _winapi import CloseHandle, WaitForMultipleObjects

        # Use the standard Windows wait wrapper for both the directory handle and the stop event.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        first = kernel.FindFirstChangeNotificationW
        first.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
        first.restype = wintypes.HANDLE
        again = kernel.FindNextChangeNotification
        again.argtypes = [wintypes.HANDLE]
        again.restype = wintypes.BOOL
        close = kernel.FindCloseChangeNotification
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        # FILE_NOTIFY_CHANGE_FILE_NAME | SIZE | LAST_WRITE
        changes = first(str(root.absolute()), False, 0x01 | 0x08 | 0x10)
        if changes == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.callback(close, changes)
        create = kernel.CreateEventW
        create.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        create.restype = wintypes.HANDLE
        set_event = kernel.SetEvent
        set_event.argtypes = [wintypes.HANDLE]
        set_event.restype = wintypes.BOOL
        stop_event = create(None, True, False, None)
        if not stop_event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.callback(CloseHandle, stop_event)
        self._stop = lambda: set_event(stop_event)
        self._wait_stop = lambda millis: WaitForMultipleObjects([stop_event], False, millis) == 0

        def wait(timeout=None):
            millis = 0xFFFFFFFF if timeout is None else min(math.ceil(timeout * 1000), 0xFFFFFFFE)
            result = WaitForMultipleObjects([stop_event, changes], False, millis)
            if result != 1:  # WAIT_OBJECT_0 (stop) or WAIT_TIMEOUT
                return False
            if not again(changes):  # rearm before the caller's next scan
                raise ctypes.WinError(ctypes.get_last_error())
            return True

        self._wait = wait
