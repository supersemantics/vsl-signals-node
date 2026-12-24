"""The smallest whole agent. Copy this folder to start your own. Coding agents: read AGENTS.md first.

    signals-check examples/start_here/rules.toml examples/start_here/agent.py
    python examples/start_here/agent.py
"""
import tempfile
from pathlib import Path

from vsl_signals_node import Action, Ask, Node, Say

RULES = Path(__file__).parent / "rules.toml"


class Shop:
    """Stands in for your real system. Replace it with calls to yours."""

    def __init__(self):
        self.orders, self.discounts = {"ana": 3, "new": 0}, {}

    def make_discount(self, request_id, customer, percent):
        self.discounts.setdefault(request_id, (customer, percent))      # the same ID never makes two
        return "made"


SHOP = Shop()


def facts(args, caller):
    """Looked up in the system, never taken from the model. An error means it could not be found."""
    return {"orders": SHOP.orders[caller["id"]]}


def give_discount(call):
    return SHOP.make_discount(call.id, call.caller["id"], int(call.args["percent"]))


def what_happened(call):
    """What the system shows now, or None if it shows nothing yet."""
    made = SHOP.discounts.get(call.id)
    return made and {"percent": made[1]}


ACTIONS = [
    Action("give_discount", about="Give this customer a discount code", args={"percent": "whole number"},
           facts=facts, fact_names=("orders",), run=give_discount, safe_to_retry=True,
           happened=what_happened, happened_names=("percent",)),
]


def who_is(proof):
    """Your real sign-in goes here. The model must never be able to reach it."""
    return {"manager-token": "Shop manager"}.get(proof)


def build(state, model=None):
    return Node("discount-agent", rules=RULES, actions=ACTIONS, state=state, who_is=who_is, model=model)


def pretend_model(messages, tools):
    """A fixed script. For a real model, see examples/models.py."""
    if len(messages) == 1:
        return Ask("give_discount", {"percent": 50})
    return Say(f"It is {messages[-1].get('status')}: {messages[-1].get('reason') or 'here is your code'}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as state:
        node = build(state, pretend_model)
        node.resume()
        run = node.run("Could I have half off?", caller={"id": "ana"})
        print(run.status, "-", run.answer)
        for request in node.waiting():
            print("The manager says yes:", node.approve(request["call_id"], "manager-token").status)
        for run in node.carry_on():
            print(run.status, "-", SHOP.discounts)
