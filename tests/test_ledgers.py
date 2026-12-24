"""The team chooses where the record is kept. Nothing else may change."""
import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from shop import ANA, BEN, Bank, refund, shop
from vsl_core import ImmuDBConfig, ImmuDBLedgerStore, InMemoryLedgerStore, JsonlLedgerStore
from vsl_core.ledger import GENESIS_HASH, LedgerEntry, _seal
from vsl_signals_node import CannotStart, FileLedger, check_ledger

sys.path.insert(0, str(Path(__file__).parents[1] / "examples" / "ledgers"))
from database_ledger import DatabaseLedger  # noqa: E402


class FakeImmuDB:
    """Stands in for an immudb server."""

    def __init__(self):
        self.kept = {}

    def verifiedGet(self, key):
        return type("R", (), {"verified": True, "value": self.kept[key]}) if key in self.kept else None

    def verifiedSet(self, key, value):
        self.kept[key] = value
        return type("R", (), {"verified": True})


@pytest.fixture(params=["ours", "json", "database", "immudb"])
def open_store(request, tmp_path):
    server = FakeImmuDB()
    return {"ours": lambda: FileLedger(tmp_path / "o.jsonl", fsync=False),
            "json": lambda: JsonlLedgerStore(tmp_path / "l.jsonl"),
            "database": lambda: DatabaseLedger(tmp_path / "l.db"),
            "immudb": lambda: ImmuDBLedgerStore(tmp_path / "i.jsonl", ImmuDBConfig("u", "p"), client=server, fsync=False)
            }[request.param]


def test_every_ledger_passes_the_check(open_store):
    assert check_ledger(open_store) == []


def test_the_same_story_in_every_ledger(open_store, tmp_path):
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, look=bank.look, ledger=open_store())
    assert [refund(node, "A1", 80).status, refund(node, "B1", 5).status] == ["done", "refused"]
    again = shop(tmp_path, bank, look=bank.look, ledger=open_store())
    assert refund(again, "A1", 1).status == "refused"
    kinds = [next((k for k in ("started", "primitive_name", "action", "became", "stopped_by", "business") if k in e.payload),
                  e.entry_type.value) for e in open_store().all_entries()]
    refused = ["primitive_name", "stopped_by", "VERIFICATION"]
    assert kinds == ["started", "business"] + ["primitive_name"] * 5 + ["action"] + ["primitive_name"] * 2 + ["became"] \
        + refused + ["primitive_name"] * 4 + ["started"] + ["primitive_name"] + refused + ["primitive_name"] * 3
    assert again.ledger.verify_integrity() and again.ledger.audit().all_passed
    assert not (tmp_path / "state" / "evidence.jsonl").exists()


def test_two_teams_can_share_one_ledger(open_store, tmp_path):
    one = shop(tmp_path / "1", Bank(tmp_path), name="one", ledger=open_store())
    two = shop(tmp_path / "2", Bank(tmp_path), name="two", ledger=open_store())
    refund(one, "A1", 5), refund(two, "B1", 5, BEN), refund(one, "A1", 5)
    for n in ("1", "2"):
        shop(tmp_path / n, Bank(tmp_path), name={"1": "one", "2": "two"}[n], ledger=open_store())
    assert one.ledger.verify_integrity()


def test_a_lost_memory_is_noticed_in_any_ledger(open_store, tmp_path):
    refund(shop(tmp_path / "1", Bank(tmp_path), ledger=open_store()), "A1", 5)
    with pytest.raises(CannotStart, match="memory of it is gone"):
        shop(tmp_path / "new", Bank(tmp_path), ledger=open_store())
    shop(tmp_path / "2", Bank(tmp_path), name="other", ledger=open_store())
    with pytest.raises(CannotStart, match="has none of it"):
        shop(tmp_path / "2", Bank(tmp_path), ledger=open_store())


def test_a_different_ledger_is_noticed(tmp_path):
    refund(shop(tmp_path), "A1", 5)
    with pytest.raises(CannotStart, match="different ledger"):
        shop(tmp_path, ledger=InMemoryLedgerStore())


def test_a_ledger_rewritten_from_start_to_end_is_noticed(tmp_path):
    refund(shop(tmp_path), "B1", 5)
    file, last, out = tmp_path / "state" / "evidence.jsonl", GENESIS_HASH, []
    for i, line in enumerate(file.read_text().splitlines()):
        entry = LedgerEntry.from_dict(json.loads(line))
        entry = _seal(replace(entry, payload={**entry.payload, "drift_detected": False}), i, last)
        last = entry.entry_hash
        out.append(json.dumps(entry.to_dict()))
    file.write_text("\n".join(out) + "\n")
    assert JsonlLedgerStore(file).last_entry().entry_hash == last
    with pytest.raises(CannotStart, match="rewritten"):
        shop(tmp_path)


class Failing(InMemoryLedgerStore):
    left = 10**9

    def append(self, entry):
        if self.left <= 0:
            raise ConnectionError("the ledger is down")
        self.left -= 1
        return super().append(entry)


def test_nothing_happens_if_it_cannot_be_recorded(tmp_path):
    store, bank = Failing(), Bank(tmp_path)
    node = shop(tmp_path, bank, look=bank.look, ledger=store)
    for left in range(5):                                       # the ledger fails part-way through the checks
        store.left = left
        with pytest.raises(ConnectionError):
            refund(node, "A1", 80)
    assert bank.books() == []
    for left in (5, 6, 7, 8):                                   # it fails after paying
        store.left = left
        with pytest.raises(ConnectionError):
            refund(node, "A2", 10, call_id=f"c{left}")
    store.left = 10**9
    assert len(bank.books()) == 4 and refund(node, "A1", 80).status == "done"
    assert [o.status for o in node.resume()] == ["done"] * 4 and len(bank.books()) == 5
    assert set(e.value for e in node.ledger.enforcement_by_decision().values()) <= {"BEFORE_ACTION", "NOT_OBSERVED"}


def test_something_that_is_not_a_ledger(tmp_path):
    with pytest.raises(TypeError, match="cannot be used as a ledger"):
        shop(tmp_path, ledger=object())


def test_the_check_finds_bad_ledgers(tmp_path):
    class Forgets(JsonlLedgerStore):
        def append(self, entry):
            super().append(entry)

    class Unlocked(DatabaseLedger):
        def append(self, entry):
            import time
            from contextlib import closing

            from vsl_signals_node import seal
            sealed = seal(entry, self.last_entry())
            time.sleep(0.01)
            with closing(self._open()) as db:
                db.execute("INSERT OR REPLACE INTO ledger VALUES(?,?,?)",
                           (sealed.sequence, sealed.identity_key, json.dumps(sealed.to_dict())))
            return sealed
    assert check_ledger(lambda: Forgets(tmp_path / "a")) == ["append must return the sealed entry"]
    assert "Entries are lost when several write at once" in check_ledger(lambda: Unlocked(tmp_path / "b"))
    assert "does not give back" in check_ledger(InMemoryLedgerStore)[0]
    assert "not empty" in check_ledger(lambda: JsonlLedgerStore(tmp_path / "a"))[0]
    assert len(check_ledger(object)) == 4


def test_the_example_ledger_runs():
    file = Path(__file__).parents[1] / "examples" / "ledgers" / "database_ledger.py"
    done = subprocess.run([sys.executable, str(file)], capture_output=True, text=True, timeout=60)
    assert "ready to use" in done.stdout, done.stderr


def test_it_works_inside_an_async_application(tmp_path):
    node = shop(tmp_path)

    async def app():
        return refund(node, "A1", 5).status
    assert asyncio.run(app()) == "done"


@pytest.mark.parametrize("cut", [1, 40, 5000])
def test_a_power_cut_while_writing_does_no_harm(tmp_path, cut):
    refund(shop(tmp_path), "A1", 5)
    file = tmp_path / "state" / "evidence.jsonl"
    whole = file.read_bytes()
    with file.open("ab") as f:
        f.write((whole.splitlines()[-1] * 9)[:cut])             # the last write never finished
    node = shop(tmp_path)
    assert refund(node, "A1", 5).status == "done" and node.ledger.verify_integrity()
    assert file.read_bytes().startswith(whole)
    assert JsonlLedgerStore(file).last_entry() == FileLedger(file).last_entry()


def test_long_entries_are_read_back_whole(tmp_path):
    from vsl_core import LedgerEntryType
    store = FileLedger(tmp_path / "l", fsync=False)
    for size in (10, 65500, 70000, 200000, 3):
        store.append(LedgerEntry(LedgerEntryType.MONITOR, "a", payload={"x": "y" * size}))
        assert len(store.last_entry().payload["x"]) == size
    assert [len(e.payload["x"]) for e in store.all_entries()] == [10, 65500, 70000, 200000, 3]


def test_it_will_not_add_to_a_ledger_that_was_changed(tmp_path):
    from vsl_core.exceptions import LedgerIntegrityError
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank)
    file = tmp_path / "state" / "evidence.jsonl"
    file.write_text(file.read_text().replace("Test shop", "Best shop"))
    with pytest.raises(LedgerIntegrityError):
        refund(node, "A1", 5)
    assert bank.books() == []


def test_immudb_gets_every_entry_and_anything_it_missed(tmp_path):
    server, bank = FakeImmuDB(), Bank(tmp_path)
    node = shop(tmp_path, bank, ledger=ImmuDBLedgerStore(tmp_path / "i.jsonl", ImmuDBConfig("u", "p"), client=server))
    refund(node, "A1", 5)

    def same():
        return [json.loads(v) for _, v in sorted(server.kept.items())] == [
            e.to_dict() for e in node.ledger.store.all_entries()]
    assert same()
    for key in sorted(server.kept)[-3:]:                        # the connection dropped before these arrived
        del server.kept[key]
    refund(node, "A1", 5)
    assert same()


def test_it_waits_for_a_busy_ledger_and_shares_vsl_cores_lock(tmp_path):
    import threading
    import time

    from vsl_core.ledger import _CrossProcessFileLock
    store, held = FileLedger(tmp_path / "l", fsync=False), threading.Event()

    def busy():
        with _CrossProcessFileLock(store.path):
            held.set()
            time.sleep(0.5)
    other = threading.Thread(target=busy)
    other.start()
    held.wait()
    start = time.monotonic()
    from vsl_core import LedgerEntryType
    store.append(LedgerEntry(LedgerEntryType.MONITOR, "a", payload={}))
    assert 0.3 < time.monotonic() - start < 5
    other.join()
