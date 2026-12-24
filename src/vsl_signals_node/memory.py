"""What the agent must not forget: every request, every hold, every run.

Held in one SQLite file, so agents that share a folder share their limits.
Checking a limit and using it up happen in one step that no other agent can
interrupt.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from .rules import Missing, Rule, number

# These use up a limit. "unsure" does too: it may have happened.
COUNTS = ("started", "unsure", "done", "drift")
VERSION = "5"
UNSETTLED = ("started", "waiting", "unsure", "drift")

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, agent TEXT, action TEXT, status TEXT, reason TEXT, at REAL,
  request TEXT, fact TEXT, caller TEXT, asked TEXT, result TEXT,
  in_case TEXT, happened TEXT, checked_by TEXT, really TEXT);
CREATE INDEX IF NOT EXISTS calls_by_case ON calls(in_case);
CREATE INDEX IF NOT EXISTS calls_by_status ON calls(agent, status);
CREATE TABLE IF NOT EXISTS marks(call_id TEXT, key TEXT, kind TEXT, PRIMARY KEY(call_id, key, kind));
CREATE INDEX IF NOT EXISTS marks_by_key ON marks(key, kind);
CREATE TABLE IF NOT EXISTS measures(id TEXT PRIMARY KEY, action TEXT, add_up TEXT, for_each TEXT);
CREATE TABLE IF NOT EXISTS usage(call_id TEXT, measure TEXT, key TEXT, size TEXT, PRIMARY KEY(call_id, measure));
CREATE INDEX IF NOT EXISTS usage_by_key ON usage(measure, key);
CREATE TABLE IF NOT EXISTS holds(key TEXT PRIMARY KEY, why TEXT, placed_by TEXT, at REAL, entry TEXT, agent TEXT);
CREATE TABLE IF NOT EXISTS releases(key TEXT PRIMARY KEY, upto INTEGER);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, agent TEXT, caller TEXT, status TEXT, messages TEXT, turn INTEGER, at REAL,
  in_case TEXT);
CREATE INDEX IF NOT EXISTS runs_by_case ON runs(in_case, agent);
CREATE INDEX IF NOT EXISTS calls_by_caller ON calls(caller);
CREATE TABLE IF NOT EXISTS cases(id TEXT, agent TEXT, state TEXT, asked_by TEXT, through TEXT, agents TEXT, so_far TEXT,
  PRIMARY KEY(id, agent));
CREATE TABLE IF NOT EXISTS handovers(id TEXT, side TEXT, agent TEXT, in_case TEXT, other TEXT, answer TEXT, why TEXT,
  letter TEXT, asked_back INTEGER, PRIMARY KEY(id, side));
CREATE INDEX IF NOT EXISTS handovers_by_agent ON handovers(agent, side, answer);
CREATE TABLE IF NOT EXISTS agents(name TEXT PRIMARY KEY, identity TEXT, rules TEXT);
CREATE TABLE IF NOT EXISTS about(name TEXT PRIMARY KEY, value TEXT);
"""


def pack(value: Any) -> str:
    def other(v: Any) -> Any:
        if isinstance(v, Decimal):
            return {"$number": str(v)}
        raise TypeError(f"{type(v).__name__} cannot be stored. Use text, a number, yes/no, a list or a dict")
    return json.dumps(value, default=other, sort_keys=True)


def unpack(text: str | None) -> Any:
    def hook(d: dict) -> Any:
        return Decimal(d["$number"]) if set(d) == {"$number"} else d
    return None if text is None else json.loads(text, object_hook=hook)


class Memory:
    def __init__(self, folder: Path, durable: bool = True):
        self.file = folder / "memory.db"
        self.durable = durable
        with self.change() as db:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)

    @contextmanager
    def change(self) -> Iterator[sqlite3.Connection]:
        """One all-or-nothing change. Everyone else waits for it."""
        db = sqlite3.connect(self.file, timeout=60, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute(f"PRAGMA synchronous={'FULL' if self.durable else 'OFF'}")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def rows(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        db = sqlite3.connect(self.file, timeout=60)
        db.row_factory = sqlite3.Row
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()


def get(db: sqlite3.Connection, name: str) -> str | None:
    row = db.execute("SELECT value FROM about WHERE name=?", (name,)).fetchone()
    return row["value"] if row else None


def put(db: sqlite3.Connection, name: str, value: str) -> None:
    db.execute("INSERT INTO about VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, value))


# -- running tallies ----------------------------------------------------
#
# A measure is what a limit adds up: "request.amount, for each caller.id". It
# is stored by what it measures, not by rule ID, so renaming a rule or changing
# its limit never wipes the count.


def _key_text(value: Any) -> str:
    exact = number(value)
    return str(value) if exact is None else str(exact.normalize())


def _tally(db: sqlite3.Connection, call: sqlite3.Row, measure: str, rule: Rule) -> None:
    values = {k: unpack(call[k]) for k in ("request", "fact", "caller")}
    try:
        key, size = _key_text(rule.key(values)), rule.size(values)
        if call["status"] in ("drift", "done"):     # more may really have gone than was allowed
            size = max(size, number(unpack(call["really"] or "{}").get(rule.add_up)) or size)
        size = str(size)
    except Missing:
        key = size = None                           # can't be placed, so used() will ask a person
    db.execute("INSERT OR REPLACE INTO usage VALUES(?,?,?,?)", (call["id"], measure, key, size))


def _measure(rule: Rule) -> str:
    return f"{rule.action}|{rule.add_up}|{rule.for_each}"


def add_measures(db: sqlite3.Connection, rules: tuple[Rule, ...]) -> None:
    """Start tallying any new limit, counting what already happened."""
    for rule in rules:
        if rule.condition or db.execute("SELECT 1 FROM measures WHERE id=?", (_measure(rule),)).fetchone():
            continue
        db.execute("INSERT INTO measures VALUES(?,?,?,?)", (_measure(rule), rule.action, rule.add_up, rule.for_each))
        for call in db.execute("SELECT * FROM calls WHERE action=? AND status<>'invalid'", (rule.action,)).fetchall():
            _tally(db, call, _measure(rule), rule)


def tally(db: sqlite3.Connection, call_id: str) -> None:
    """Add one call to every tally, including those only other agents use."""
    call = db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    for m in db.execute("SELECT * FROM measures WHERE action=?", (call["action"],)).fetchall():
        _tally(db, call, m["id"], Rule("", m["action"], "", "refuse", add_up=m["add_up"], for_each=m["for_each"]))


def used(db: sqlite3.Connection, rule: Rule, key: Any, since: float) -> Decimal:
    """How much of a limit is already used, by any agent sharing this memory."""
    total = Decimal(0)
    for (size,) in db.execute(
            f"SELECT u.size FROM usage u JOIN calls c ON c.id=u.call_id WHERE u.measure=? AND (u.key=? OR u.key IS NULL) "
            f"AND c.at>? AND c.status IN ({','.join('?' * len(COUNTS))})", (_measure(rule), _key_text(key), since, *COUNTS)):
        if size is None:
            raise Missing(f"an earlier {rule.action} has no {rule.for_each} or {rule.add_up}")
        total += Decimal(size)
    return total
