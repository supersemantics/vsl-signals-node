"""Against a real immudb server. Skipped unless you name one that is only for tests:

    docker run -d --rm --name immudb-test -p 127.0.0.1:13322:3322 codenotary/immudb
    IMMUDB_TEST_PORT=13322 pytest tests/test_real_immudb.py
"""
import os
import uuid

import pytest
from shop import Bank, refund, shop
from vsl_core import ImmuDBConfig, ImmuDBLedgerStore
from vsl_core.exceptions import LedgerIntegrityError
from vsl_core.immudb_store import ImmuDBSyncError
from vsl_signals_node import check_ledger

PORT = os.environ.get("IMMUDB_TEST_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="IMMUDB_TEST_PORT is not set")


@pytest.fixture
def config():
    # A new immudb server's own published sign-in, and a new space for each test.
    return ImmuDBConfig("immudb", "immudb", host="127.0.0.1", port=int(PORT or 1), namespace=uuid.uuid4().hex)


def test_it_passes_the_check(tmp_path, config):
    assert check_ledger(lambda: ImmuDBLedgerStore(tmp_path / "l.jsonl", config)) == []


def test_it_works_and_every_entry_is_on_the_server(tmp_path, config):
    bank, store = Bank(tmp_path), ImmuDBLedgerStore(tmp_path / "l.jsonl", config)
    node = shop(tmp_path, bank, look=bank.look, ledger=store)
    assert [refund(node, "A1", 80).status, refund(node, "A1", 1).status] == ["done", "refused"]
    again = shop(tmp_path, bank, look=bank.look, ledger=ImmuDBLedgerStore(tmp_path / "l.jsonl", config))
    assert refund(again, "A2", 5).status == "done" and again.ledger.audit().all_passed
    assert store.sync() == 0                                    # it reads every entry, and none was missing


def test_nothing_happens_without_the_server_and_it_recovers(tmp_path, config):
    bank, store = Bank(tmp_path), ImmuDBLedgerStore(tmp_path / "l.jsonl", config)
    node = shop(tmp_path, bank, look=bank.look, ledger=store)
    store.close()
    store.config = ImmuDBConfig("immudb", "immudb", host="127.0.0.1", port=1, timeout=1)
    with pytest.raises(ImmuDBSyncError):
        refund(node, "A1", 80)
    assert bank.books() == []
    store.config = config
    assert refund(node, "A1", 80).status == "done" and store.sync() == 0


def test_a_server_that_disagrees_is_refused(tmp_path, config):
    bank = Bank(tmp_path)
    one = shop(tmp_path / "1", bank, ledger=ImmuDBLedgerStore(tmp_path / "1.jsonl", config))
    refund(one, "A1", 5)
    with pytest.raises(LedgerIntegrityError):                   # another machine, same space, its own file
        shop(tmp_path / "2", bank, ledger=ImmuDBLedgerStore(tmp_path / "2.jsonl", config))
