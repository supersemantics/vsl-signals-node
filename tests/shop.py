"""A small shop for tests. Its bank keeps its own books, outside the agent."""
import json
import os
import sqlite3
from pathlib import Path

from vsl_signals_node import Action, Node

ORDERS = {"A1": {"customer": "ana", "paid": 80, "days": 5}, "A2": {"customer": "ana", "paid": 450, "days": 5},
          "A3": {"customer": "ana", "paid": 60, "days": 90}, "B1": {"customer": "ben", "paid": 300, "days": 5}}
FACTS = ("order_id", "customer", "paid", "days")


def rules(**changes):
    book = {
        "business": "Test shop",
        "rule": [
            {"id": "own", "action": "refund", "say": "Own orders only", "require": "fact.customer == caller.id"},
            {"id": "order", "action": "refund", "say": "Never more than was paid", "add_up": "request.amount",
             "for_each": "fact.order_id", "never_more_than": "fact.paid"},
            {"id": "customer", "action": "refund", "say": "Customer limit", "add_up": "request.amount",
             "for_each": "caller.id", "within": "1 day", "never_more_than": 500, "otherwise": "ask a person"},
            {"id": "all", "action": "refund", "say": "Shared limit", "add_up": "request.amount",
             "within": "1 day", "never_more_than": 600, "otherwise": "ask a person"},
            {"id": "days", "action": "refund", "say": "30 days", "require": "fact.days <= 30"},
        ],
        "hold": {"after_refusals": 3, "within": "1 day", "applies_to": "caller.id"},
        "people": {"approve": ["Lead"], "release": ["Lead"]},
    }
    book.update(changes)
    return {k: v for k, v in book.items() if v is not None}


class Bank:
    """Records every payment in its own file. Pays each ID once, if told to."""

    def __init__(self, folder, once=True, crash=None):
        self.file, self.once, self.crash = Path(folder) / "bank.db", once, crash
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS paid(id TEXT, body TEXT)")
        db.close()

    def db(self):
        return sqlite3.connect(self.file, timeout=60)

    def pay(self, call):
        if self.crash == "before":
            os._exit(9)
        db = self.db()
        with db:
            db.execute("BEGIN IMMEDIATE")
            seen = db.execute("SELECT 1 FROM paid WHERE id=?", (call.id,)).fetchone()
            if not (seen and self.once):
                db.execute("INSERT INTO paid VALUES(?,?)", (call.id, json.dumps(
                    [call.facts["customer"], call.facts["order_id"], float(call.args["amount"]), call.caller["id"]])))
        db.close()
        if self.crash == "after":
            os._exit(9)
        if self.crash == "error":
            raise TimeoutError("no answer from the bank")
        return "paid"

    def look(self, call):
        """What the bank shows for one request, or None."""
        db = self.db()
        rows = [json.loads(b) for (b,) in db.execute("SELECT body FROM paid WHERE id=?", (call.id,))]
        db.close()
        return {"amount": rows[0][2], "order_id": rows[0][1], "times": len(rows)} if rows else None

    def books(self):
        db = self.db()
        rows = [json.loads(b) for (b,) in db.execute("SELECT body FROM paid")]
        db.close()
        return rows


def look_up(args, caller):
    key = args["order_id"].strip().upper()
    return {"order_id": key, **ORDERS[key]}


def who_is(proof):
    return {"lead-proof": "Lead", "other-proof": "Someone else"}.get(proof)


RIGHT = [{"id": "paid-right", "action": "refund", "say": "Paid what was allowed", "require": "happened.amount == request.amount"},
         {"id": "paid-once", "action": "refund", "say": "Paid once", "require": "happened.times == 1"}]


def checked(**changes):
    """The same rules, plus what a right result looks like."""
    book = rules(**changes)
    return {**book, "rule": book["rule"] + RIGHT}


def shop(folder, bank=None, name="agent", safe=True, facts=look_up, book=None, look=None, **options):
    bank = bank or Bank(folder)
    pay = Action("refund", run=bank.pay, args={"order_id": "text", "amount": "number"}, facts=facts,
                 fact_names=FACTS, safe_to_retry=safe, happened=look,
                 happened_names=("amount", "order_id", "times") if callable(look) else ())
    return Node(name, rules=book or (checked() if callable(look) else rules()), actions=[pay], state=Path(folder) / "state", who_is=who_is,
                **{"durable": False, **options})


ANA, BEN = {"id": "ana"}, {"id": "ben"}


def refund(node, order, amount, caller=ANA, **more):
    return node.ask("refund", {"order_id": order, "amount": amount}, caller=caller, **more)
