"""Where the record is kept is up to the team running the agent.

Signals takes any VSL-Core ledger store: a JSON file, immudb, or a database
of your own. A store of your own needs four methods:

    append(entry)               seal the entry, save it, and return it sealed
    all_entries()               every entry, oldest first
    entries_for_identity(key)   the same, for one agent
    last_entry()                the newest entry, or None

`append` must find the last entry and save the new one in a single step that
no other writer can interrupt. Use `seal` to add the entry to the chain, and
`check_ledger` to test your store.

One more is optional, and makes Signals faster:

    append_many(entries)        the same for several, all or nothing
"""
from __future__ import annotations

import json
import os
import random
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from vsl_core import ImmuDBLedgerStore, JsonlLedgerStore, VerbaLedger
from vsl_core.exceptions import LedgerIntegrityError
from vsl_core.immudb_store import ImmuDBSyncError
from vsl_core.ledger import GENESIS_HASH, LedgerEntry, LedgerStore, _compute_entry_hash, _CrossProcessFileLock, _seal

METHODS = ("append", "all_entries", "entries_for_identity", "last_entry")


def seal(entry: LedgerEntry, last: LedgerEntry | None) -> LedgerEntry:
    """Give an entry its place in the chain, straight after `last`."""
    return _seal(entry, 0 if last is None else last.sequence + 1, GENESIS_HASH if last is None else last.entry_hash)


class _FileLock(_CrossProcessFileLock):
    """VSL-Core's lock on the same file, with more patience.

    On Windows, VSL-Core's tries once a second and gives up after ten, which
    several busy agents can reach. Elsewhere it already waits its turn.
    """

    LONGEST = 60.0                                  # seconds

    def __enter__(self) -> _FileLock:
        if sys.platform != "win32":
            super().__enter__()
            return self
        import msvcrt
        if not self._lock_path.exists() or self._lock_path.stat().st_size == 0:
            with open(self._lock_path, "ab") as new:
                new.write(b"\0")
        file = open(self._lock_path, "r+b")
        give_up = time.monotonic() + self.LONGEST
        while True:
            try:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                self._file = file
                return self
            except OSError:
                if time.monotonic() > give_up:
                    file.close()
                    raise TimeoutError("The ledger is being written by something else and never became free") from None
                time.sleep(random.uniform(0.002, 0.02))


class FileLedger(JsonlLedgerStore):
    """VSL-Core's JSON file, writing a decision's entries together.

    The file is the same, so either class can read it. If the power fails
    half-way through a write, the unfinished last line was never confirmed to
    anyone: it is ignored, and removed by the next write.
    """

    def __init__(self, path: Path | str, *, fsync: bool = True):
        super().__init__(path, fsync=fsync)

    def _whole(self) -> bytes:
        raw = self.path.read_bytes()
        return raw[:raw.rfind(b"\n") + 1]

    def all_entries(self) -> Iterator[LedgerEntry]:
        with self._lock:
            raw = self._whole()
        for line in raw.splitlines():
            if line.strip():
                yield LedgerEntry.from_dict(json.loads(line))

    def last_entry(self) -> LedgerEntry | None:
        with self._lock, self.path.open("rb") as file:
            return self._last(file)[0]

    @staticmethod
    def _last(file) -> tuple[LedgerEntry | None, int]:
        """The last whole entry, and where it ends."""
        position, tail = file.seek(0, os.SEEK_END), b""
        while True:
            end = tail.rfind(b"\n") + 1
            lines = tail[:end].rstrip()
            start = lines.rfind(b"\n") + 1
            if lines and (start or not position):
                return LedgerEntry.from_dict(json.loads(lines[start:])), position + end
            if not position:
                return None, end if lines else 0
            step = min(65536, position)
            position = file.seek(position - step)
            tail = file.read(step) + tail

    def append(self, entry: LedgerEntry) -> LedgerEntry:
        return self.append_many([entry])[0]

    def append_many(self, entries: Sequence[LedgerEntry]) -> list[LedgerEntry]:
        with self._lock, _FileLock(self.path):
            return self._write(entries)

    def _write(self, entries: Sequence[LedgerEntry]) -> list[LedgerEntry]:
        """Only call this while holding the file's lock."""
        with self.path.open("r+b") as file:
            last, end = self._last(file)
            _refuse_if_changed(last)
            sealed = []
            for entry in entries:
                last = seal(entry, last)
                sealed.append(last)
            file.seek(end)
            file.truncate()
            file.write("".join(json.dumps(e.to_dict(), sort_keys=True) + "\n" for e in sealed).encode())
            file.flush()
            if self.fsync:
                os.fsync(file.fileno())
        return sealed


def _save_to_immudb(store: ImmuDBLedgerStore, entries: Sequence[LedgerEntry]) -> None:
    """What VSL-Core's immudb store does, without reading the whole server every time.

    Each entry holds the hash of the one before, so if the newest entry on the
    server is ours, so was everything under it. `store.sync()` still reads and
    compares every entry, whenever you want that.
    """
    def key(sequence: int) -> bytes:
        return store._prefix + f"{sequence:020d}".encode("ascii")

    def value(entry: LedgerEntry) -> bytes:
        return json.dumps(entry.to_dict(), sort_keys=True, separators=(",", ":")).encode()

    with store._lock, store.local._lock, _FileLock(store.local.path):
        file = FileLedger(store.local.path, fsync=store.local.fsync)
        try:
            last, client = file.last_entry(), store._connect()
            _refuse_if_changed(last)
            if last is not None and store._remote_value(client, key(last.sequence)) != value(last):
                store._sync_locked()                # fills in what is missing, refuses what conflicts
            if store._remote_value(client, key(0 if last is None else last.sequence + 1)) is not None:
                raise LedgerIntegrityError("The immudb server has entries this machine does not. Restore the local file")
            for entry in file._write(entries):
                if not client.verifiedSet(key(entry.sequence), value(entry)).verified:
                    raise LedgerIntegrityError("The immudb server could not prove it saved an entry")
        except LedgerIntegrityError:
            raise
        except Exception as error:
            store.close()                           # so the next try signs in again
            raise ImmuDBSyncError() from error


def _refuse_if_changed(last: LedgerEntry | None) -> None:
    if last is not None and _compute_entry_hash(last) != last.entry_hash:
        raise LedgerIntegrityError("The ledger's last entry has been changed, so nothing more can be added")


class Together:
    """Collects the entries of one decision, then saves them in one go."""

    def __init__(self, store: LedgerStore):
        self.store = store
        self._waiting: list[LedgerEntry] | None = None

    @contextmanager
    def batch(self) -> Iterator[list[LedgerEntry]]:
        """Only one at a time: Signals calls this while it holds its memory."""
        self._waiting = waiting = []
        try:
            yield waiting
        finally:
            self._waiting = None
        if waiting:
            self._save(waiting)

    def _save(self, entries: list[LedgerEntry]) -> None:
        many = getattr(self.store, "append_many", None)
        if callable(many):
            many(entries)
            return
        if isinstance(self.store, ImmuDBLedgerStore):
            _save_to_immudb(self.store, entries)
            return
        _refuse_if_changed(self.store.last_entry())
        for entry in entries:
            self.store.append(entry)

    def append(self, entry: LedgerEntry) -> LedgerEntry:
        if self._waiting is None:
            raise RuntimeError("Entries are only written as part of a decision")
        self._waiting.append(entry)
        return entry

    def last_entry(self) -> None:
        return None                                 # checked once, in _save

    def all_entries(self) -> Iterator[LedgerEntry]:
        return self.store.all_entries()

    def entries_for_identity(self, identity_key: str) -> Iterator[LedgerEntry]:
        return self.store.entries_for_identity(identity_key)


def open_ledger(given: LedgerStore | VerbaLedger) -> VerbaLedger:
    ledger = given if isinstance(given, VerbaLedger) else VerbaLedger(given)
    missing = [m for m in METHODS if not callable(getattr(ledger.store, m, None))]
    if missing:
        raise TypeError(f"This cannot be used as a ledger. It has no {', '.join(missing)}")
    return ledger


def check_ledger(open_store: Callable[[], LedgerStore]) -> list[str]:
    """Test a store of your own. Returns what is wrong with it, or [].

    `open_store` must open the same ledger each time it is called. Point it
    at an empty one made for the test: this writes to it.
    """
    problems: list[str] = []
    store = open_store()
    missing = [m for m in METHODS if not callable(getattr(store, m, None))]
    if missing:
        return [f"It has no {m}" for m in missing]
    if store.last_entry() is not None or list(store.all_entries()):
        return ["It is not empty. Test with a new ledger, not one in use"]

    def add(who: str, to: LedgerStore | None = None):
        return VerbaLedger(to or open_store()).write_monitor(
            identity_key=who, drift_detected=False, decision_id="d", instance_id="i",
            extra_payload={"text": "é \n \"", "list": [1, 2.5, None, True]})

    def save(i: int) -> None:                       # as Signals does: one entry, or a few together
        store = open_store()
        drafts = Together(store)
        with drafts.batch():
            for _ in range(1 if i % 2 else 3):
                add(f"w{i % 8}", drafts)
        if callable(getattr(store, "close", None)):
            store.close()

    first, second = add("a", store), add("b", store)
    if not all(isinstance(e, LedgerEntry) and e.entry_hash for e in (first, second)):
        return ["append must return the sealed entry"]
    again = open_store()
    if list(again.all_entries()) != [first, second]:
        problems.append("Opened again, it does not give back exactly what was saved, oldest first")
    if again.last_entry() != second:
        problems.append("last_entry does not give the newest entry")
    if list(again.entries_for_identity("a")) != [first]:
        problems.append("entries_for_identity does not give one agent's entries")
    try:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(save, range(40)))
    except Exception as error:
        problems.append(f"It fails when several write at once ({type(error).__name__}: {error})")
    else:
        if len(list(open_store().all_entries())) != 2 + 20 + 20 * 3:
            problems.append("Entries are lost when several write at once")
    if not VerbaLedger(open_store()).verify_integrity():
        problems.append("The chain is broken after several write at once")
    return problems
