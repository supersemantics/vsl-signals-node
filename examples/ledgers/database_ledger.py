"""Keep the ledger in your own database. This one uses SQLite.

Copy it and change the SQL for PostgreSQL, SQL Server or anything else. Then
test your copy with check_ledger, as below.

    python examples/ledgers/database_ledger.py

    node = Node(..., ledger=DatabaseLedger("records.db"))
"""
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from vsl_core import LedgerEntry
from vsl_signals_node import check_ledger, seal


class DatabaseLedger:
    def __init__(self, file):
        self.file = str(file)
        with closing(self._open()) as db:
            db.execute("CREATE TABLE IF NOT EXISTS ledger(sequence INTEGER PRIMARY KEY, identity TEXT, entry TEXT)")

    def _open(self):
        return sqlite3.connect(self.file, timeout=60, isolation_level=None)

    def append(self, entry):
        with closing(self._open()) as db:
            db.execute("BEGIN IMMEDIATE")           # nobody else can write between these two steps
            sealed = seal(entry, self._last(db))
            db.execute("INSERT INTO ledger VALUES(?,?,?)",
                       (sealed.sequence, sealed.identity_key, json.dumps(sealed.to_dict())))
            db.execute("COMMIT")
        return sealed

    def _last(self, db):
        return next(self._read(db, "ORDER BY sequence DESC LIMIT 1"), None)

    def _read(self, db, rest, *values):
        for (text,) in db.execute(f"SELECT entry FROM ledger {rest}", values):
            yield LedgerEntry.from_dict(json.loads(text))

    def last_entry(self):
        with closing(self._open()) as db:
            return self._last(db)

    def all_entries(self):
        with closing(self._open()) as db:
            return iter(list(self._read(db, "ORDER BY sequence")))

    def entries_for_identity(self, identity_key):
        with closing(self._open()) as db:
            return iter(list(self._read(db, "WHERE identity=? ORDER BY sequence", identity_key)))


def main():
    with tempfile.TemporaryDirectory() as folder:
        problems = check_ledger(lambda: DatabaseLedger(Path(folder) / "test.db"))
    print("\n".join(problems) or "This ledger is ready to use.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
