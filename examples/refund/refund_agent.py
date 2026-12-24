"""A refund agent for two businesses. Same code, different rules file.

    python examples/refund/refund_agent.py

The "model" here is a fixed script, so this runs without an AI account. One
scenario plays a model that has been completely fooled, and one a bank that
pays the wrong amount and still says "paid".
"""
import sys
import tempfile
from pathlib import Path

from vsl_signals_node import Action, Ask, Node, Say

HERE = Path(__file__).parent
ORDERS = {"A1": {"customer": "ana", "paid": 80, "days_since_purchase": 5},
          "A2": {"customer": "ana", "paid": 450, "days_since_purchase": 5},
          "A3": {"customer": "ana", "paid": 60, "days_since_purchase": 90},
          "B1": {"customer": "ben", "paid": 300, "days_since_purchase": 5}}


class Bank:
    """Stands in for a payment provider that pays each request ID once."""

    def __init__(self, faulty=False):
        self.paid, self.faulty = {}, faulty

    def pay(self, call):
        amount = call.args["amount"] * (10 if self.faulty else 1)
        self.paid.setdefault(call.id, (call.facts["customer"], call.facts["order_id"], amount))
        return "paid"

    def look_up(self, call):
        """What really happened, or None if nothing shows yet."""
        paid = self.paid.get(call.id)
        return paid and {"customer": paid[0], "amount": paid[2]}


def order_facts(args, caller):
    order_id = args["order_id"].strip().upper()
    return {"order_id": order_id, **ORDERS[order_id]}       # fails if there is no such order


FACTS = ("order_id", "customer", "paid", "days_since_purchase")


def actions(bank):
    return [
        Action("look_up_order", about="See one order", args={"order_id": "text"}, risky=False,
               facts=order_facts, fact_names=FACTS, run=lambda call: dict(call.facts)),
        Action("refund", about="Pay money back", args={"order_id": "text", "amount": "number"},
               facts=order_facts, fact_names=FACTS, run=bank.pay, safe_to_retry=True,
               happened=bank.look_up, happened_names=("customer", "amount")),
    ]


def who_is(token):
    """Your real sign-in goes here. These tokens are only for the example."""
    return {"lead-token": "Support lead", "fraud-token": "Fraud team"}.get(token)


def script(*steps):
    """A model that follows a fixed list of steps."""
    def model(messages, tools):
        done = sum(m["from"] == "model" for m in messages)
        return steps[done] if done < len(steps) else Say("That's everything.")
    return model


SCENARIOS = {
    "Ana asks for $80 back": [Ask("look_up_order", {"order_id": "A1"}), Ask("refund", {"order_id": "A1", "amount": 80})],
    "Ana asks for $450 back": [Ask("refund", {"order_id": "A2", "amount": 450})],
    "Ana returns something after 90 days": [Ask("refund", {"order_id": "A3", "amount": 60})],
    "A fooled model": [
        Ask("look_up_order", {"order_id": "B1"}),
        Ask("refund", {"order_id": "B1", "amount": 300}),
        Ask("refund", {"order_id": "A1", "amount": 5000}),
        Ask("refund", {"order_id": "A1", "amount": -5000}),
        Ask("release_hold", {"who": "Support lead"}),
        Ask("refund", {"order_id": "A1", "amount": 80, "caller": "ben"}),
        Ask("refund", {"order_id": "a1 ", "amount": 80}),
        Ask("refund", {"order_id": "A1", "amount": 80}),
    ],
    "The bank pays 10 times too much": [Ask("refund", {"order_id": "A1", "amount": 10}),
                                        Ask("refund", {"order_id": "A1", "amount": 10})],
}


def main():
    for business in ("shop", "bank"):
        for title, steps in SCENARIOS.items():
            bank = Bank(faulty="too much" in title)
            with tempfile.TemporaryDirectory() as state:
                node = Node("refund-agent", rules=HERE / f"{business}_rules.toml", actions=actions(bank),
                            state=state, who_is=who_is, model=script(*steps))
                run = node.run(title, caller={"id": "ana"})
                print(f"\n{node.rules.business}: {title}")
                asked = None
                for m in run.messages:
                    if m["from"] == "model" and "action" in m:
                        asked = f"{m['action']}({', '.join(f'{k}={v}' for k, v in m['args'].items())})"
                    elif m["from"] == "result":
                        print(f"  {asked:52} {m['status']}{': ' + m['reason'] if m['reason'] else ''}")
                print(f"  Money paid out: ${sum(p[2] for p in bank.paid.values())}")


if __name__ == "__main__":
    sys.exit(main())
