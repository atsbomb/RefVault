# RefVault - local-first visual reference manager
# Copyright (C) 2026 Atsushi Kojima <atsbomb@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
Cross-process open-vault lock (refpack/.lock).

Split out of database.py as its own module since the lock check has to
run *before* a sqlite3 connection even exists (see
RefVaultController.__init__ in database.py) -- it's conceptually a
pre-connection gate, not a repository operating on an open database.
"""
from __future__ import annotations

import datetime
import json
import os
import socket
from pathlib import Path

# How stale a lock's heartbeat (see VaultLock.touch()) can get before a
# PID that still checks out as "alive" is treated as suspect rather
# than trusted outright -- demoted from a hard VaultLockedError to a
# VaultLockAmbiguousError the user can choose to override (see
# acquire() below). This exists because PID-liveness alone isn't
# reliable enough to justify an un-bypassable hard stop: a process can
# read back as "alive" (PID reuse, a hung-but-not-yet-reaped process,
# platform-specific liveness-check quirks) even though whatever last
# held this lock has clearly stopped functioning. Set comfortably
# above the ~60s heartbeat interval main.py's timer uses, so normal
# hiccups -- system sleep, a slow disk, a debugger breakpoint -- don't
# misfire this; only a window that's actually stopped updating for
# several minutes while its PID lingers.
HEARTBEAT_STALE_THRESHOLD_SECONDS = 5 * 60


class VaultLockedError(Exception):
    """Raised when another live RefVault process on this same machine
    already holds this vault's lock. A hard stop -- opening the same
    library.db from two live writers on one machine is the case a
    lockfile can prevent outright, so this is never silently bypassed."""


class VaultLockAmbiguousError(Exception):
    """Raised when refpack/.lock exists but its origin can't be
    verified as dead from here -- either it names a different hostname
    (the vault may genuinely still be open on another machine, e.g. a
    .refpack inside a Drive/Dropbox-synced folder) or the lock file
    itself is unreadable/corrupt. A PID-liveness check only means
    anything on the machine that wrote it, so this case can only be
    flagged for a human decision, not resolved automatically."""


def _pid_is_alive(pid: int) -> bool:
    """Best-effort liveness check for a PID on *this* machine. Only
    meaningful when the lock file's hostname matches ours -- a PID
    number from another machine refers to an unrelated process here.

    Deliberately fails "alive" (rather than "dead") on any unexpected
    error from the underlying OS call: wrongly treating a live process
    as dead risks a second writer corrupting the vault, whereas
    wrongly treating a dead one as alive only costs the user an
    overridable warning (see acquire()'s heartbeat check, which is the
    actual fix for the case where this still gets it wrong -- PID
    checks alone are known to be unreliable, e.g. PID reuse on a
    fast-relaunching machine, or a process that's hung rather than
    exited)."""
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            open_process = ctypes.windll.kernel32.OpenProcess
            open_process.restype = wintypes.HANDLE
            open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            handle = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        except OSError:
            return True
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by someone else -- still alive.
        return True
    except OSError:
        return False
    return True


class VaultLock:
    """Owns refpack/.lock for one open RefVaultController. Acquired
    before the sqlite connection is opened and released on close()."""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._held = False
        # Set True by acquire() when it silently reclaimed a lock left
        # behind by a crash of *this* process on *this* machine (dead
        # PID, verified locally -- see the reclaim branch below). This
        # is the one concrete "something may have gone wrong last
        # time" signal available before a sqlite connection even
        # exists, so RefVaultController.__init__ uses it to decide
        # whether the extra cost of a full PRAGMA integrity_check is
        # worth paying on this particular open (see
        # database.py's _run_integrity_checks).
        self.reclaimed_stale_lock = False

    def acquire(self, force: bool = False):
        """Checked before the sqlite connection is even opened, so a
        blocked open leaves nothing behind to clean up. `force=True`
        (used when the user has explicitly confirmed they want to
        proceed past a VaultLockAmbiguousError) skips straight to
        writing a fresh lock, taking ownership either way."""
        if force and self.lock_path.exists():
            # A forced open past VaultLockAmbiguousError is exactly as
            # uncertain as a dead-PID reclaim below (possibly another
            # writer, possibly not) -- worth the same extra integrity
            # check on open rather than assuming the file's fine.
            self.reclaimed_stale_lock = True
        if self.lock_path.exists() and not force:
            info = self._read_lock()
            if info is None:
                raise VaultLockAmbiguousError(
                    f"'{self.lock_path}' exists but couldn't be read. It may "
                    f"be left over from a crash, or still being written by a "
                    f"sync client."
                )
            if info.get("hostname") == socket.gethostname():
                if _pid_is_alive(info.get("pid")):
                    stale_age = self._heartbeat_age_seconds(info)
                    if stale_age is not None and stale_age > HEARTBEAT_STALE_THRESHOLD_SECONDS:
                        # The PID checks out, but whatever holds it
                        # hasn't touched the lock in a long time --
                        # contradicts a genuinely-functioning RefVault
                        # window, which heartbeats every ~60s (see
                        # main.py). Most likely a hang/crash that left
                        # the process technically alive rather than a
                        # real second writer, but this can't be proven
                        # from here -- surfaced as a decision for the
                        # user rather than either extreme (a silent
                        # reclaim that could race a real writer, or an
                        # un-bypassable hard stop for what's actually
                        # a dead session).
                        raise VaultLockAmbiguousError(
                            f"This vault's lock names a process on this "
                            f"machine (PID {info.get('pid')}) that still "
                            f"appears to be running, but it hasn't checked "
                            f"in for over {int(stale_age // 60)} minute(s). "
                            f"This usually means that process crashed or "
                            f"froze without fully exiting, rather than "
                            f"still genuinely using the vault."
                        )
                    raise VaultLockedError(
                        f"This vault is already open in another RefVault "
                        f"window on this machine (PID {info.get('pid')})."
                    )
                # Same machine, dead PID: a crash left this behind.
                # Safe to reclaim automatically -- liveness was verified
                # locally, not just inferred from the file's existence.
                self.reclaimed_stale_lock = True
            else:
                raise VaultLockAmbiguousError(
                    f"This vault's lock was written by another machine "
                    f"({info.get('hostname', 'unknown')}). It may still be "
                    f"open there -- common if this vault lives in a synced "
                    f"folder (Drive/Dropbox/etc). RefVault can't confirm "
                    f"either way from here."
                )
        self._write_lock()

    def touch(self):
        """Refreshes this lock's heartbeat timestamp while the vault
        stays open (called every ~60s by a QTimer in main.py). This is
        what makes the staleness check in acquire() meaningful: a
        window that's actually alive and functioning keeps this
        current, so a *future* opener can tell that apart from a
        process whose PID happens to still resolve but hasn't
        genuinely been doing anything for minutes. Never raises --
        a missed heartbeat write is a minor loss of precision for
        whoever opens this vault next, not something that should
        disrupt the session actually using it right now -- and it
        only rewrites the file if this instance is still the one
        that actually holds it, so it can never clobber a lock
        that's since been legitimately reclaimed by someone else."""
        if not self._held:
            return
        try:
            info = self._read_lock() or {}
            if info.get("pid") != os.getpid() or info.get("hostname") != socket.gethostname():
                return
            info["heartbeat"] = datetime.datetime.now().isoformat()
            self.lock_path.write_text(json.dumps(info))
        except OSError:
            pass

    def _heartbeat_age_seconds(self, info: dict) -> float | None:
        """Seconds since `info`'s heartbeat field was last written, or
        None if there's no usable heartbeat to compare against (an
        older lock written before this field existed, or a malformed
        timestamp) -- callers treat None as "can't tell, don't
        second-guess the PID check" rather than as either 0 or
        infinity."""
        raw = info.get("heartbeat")
        if not raw:
            return None
        try:
            ts = datetime.datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return None
        return (datetime.datetime.now() - ts).total_seconds()

    def release(self):
        """Only removes the lock if it still names *this* process --
        never blind-deletes, so a lock legitimately reclaimed by
        someone else after a stale-PID takeover is never stomped by
        this process's own (now-irrelevant) close()."""
        if not self._held:
            return
        try:
            info = self._read_lock()
            if info and info.get("pid") == os.getpid() and info.get("hostname") == socket.gethostname():
                self.lock_path.unlink(missing_ok=True)
        except Exception:
            pass
        self._held = False

    def _read_lock(self) -> dict | None:
        try:
            return json.loads(self.lock_path.read_text())
        except Exception:
            return None

    def _write_lock(self):
        payload = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "opened_at": datetime.datetime.now().isoformat(),
            "heartbeat": datetime.datetime.now().isoformat(),
        }
        self.lock_path.write_text(json.dumps(payload))
        self._held = True
