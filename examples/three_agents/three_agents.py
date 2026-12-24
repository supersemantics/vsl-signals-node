"""One refund, three separate agents: service desk, payments and messages.

    python examples/three_agents/three_agents.py

Each has its own rules, memory and ledger, and they only share a post folder.
They could be three programs built by three people. The "models" are fixed
scripts, so this runs without an AI account.
"""
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "refund"))
from refund_agent import FACTS, Bank, order_facts, who_is  # noqa: E402

from vsl_signals_node import Action, Ask, FolderPost, Node, Say, hand_over_to  # noqa: E402


def desk_model(order, note):
    def model(messages, tools):
        asked = [m["action"] for m in messages if "action" in m and m["from"] == "model"]
        if not asked:
            return Ask("look_up_order", {"order_id": order})
        if len(asked) == 1:
            return Ask("hand_over_to_payments", {"order_id": order, "note": note})
        return Say("I couldn't pass this on.")
    return model


def payments_model(order, amount):
    def model(messages, tools):
        asked = [m["action"] for m in messages if "action" in m and m["from"] == "model"]
        if "refund" not in asked:
            return Ask("refund", {"order_id": order, "amount": amount})
        if messages[-1].get("status") == "waiting":
            return Say("A person has to decide this.")
        if "hand_over_to_messages" not in asked:
            return Ask("hand_over_to_messages", {"note": "Please tell the customer how it ended."})
        return Say("Passed on.")
    return model


def messages_model(messages, tools):
    refunds = [x for x in messages[0].get("so_far", []) if x["action"] == "refund"]
    if not any("action" in m for m in messages if m["from"] == "model"):
        paid = [x for x in refunds if x["status"] == "done"]
        text = f"We have refunded ${paid[0]['request']['amount']}." if paid else "We can't refund this order."
        return Ask("write_to_customer", {"text": text})
    return Say("The customer has been told.")


def build(folder, bank, outbox, order="A1", amount=80, note="Arrived broken. Please refund it."):
    folder = Path(folder)

    def node(name, actions, model):
        return Node(name, rules=HERE / f"{name}_rules.toml", actions=actions, state=folder / name, who_is=who_is,
                    post=FolderPost(folder / "post"), model=model)

    def write(call):
        outbox.setdefault(call.id, (call.caller["id"], call.args["text"]))

    return [
        node("desk", [
            Action("look_up_order", about="See one order", args={"order_id": "text"}, risky=False,
                   facts=order_facts, fact_names=FACTS, run=lambda call: dict(call.facts)),
            hand_over_to("payments", args={"order_id": "text"}, facts=order_facts, fact_names=FACTS),
        ], desk_model(order, note)),
        node("payments", [
            Action("refund", about="Pay money back", args={"order_id": "text", "amount": "number"},
                   facts=order_facts, fact_names=FACTS, run=bank.pay, safe_to_retry=True,
                   happened=bank.look_up, happened_names=("customer", "amount")),
            hand_over_to("messages"),
        ], payments_model(order, amount)),
        node("messages", [
            Action("write_to_customer", about="Send the customer a message", args={"text": "text"}, run=write,
                   safe_to_retry=True, fact_names=("already_written",),
                   facts=lambda args, caller: {"already_written": any(to == caller["id"] for to, _ in outbox.values())}),
        ], messages_model),
    ]


def work(agents, rounds=4):
    """In real life each agent does this on its own timer."""
    for _ in range(rounds):
        for agent in agents:
            agent.carry_on()


def main():
    for title, order, amount in (("Ana asks for $80 back", "A1", 80), ("The payments model is fooled into $5,000", "A1", 5000),
                                 ("Ana asks for Ben's order", "B1", 300)):
        bank, outbox = Bank(), {}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            agents = build(folder, bank, outbox, order, amount)
            agents[0].run(title, caller={"id": "ana"}, run_id="case-1")
            work(agents)
            print(f"\n{title}")
            for agent in agents:
                for job in agent.jobs():
                    print(f"  {agent.name:9} {job.status}")
            print(f"  Paid: ${sum(p[2] for p in bank.paid.values())}. Customer told: {[t for _, t in outbox.values()] or 'nothing'}")
            if outbox:
                story = agents[2].trace(next(iter(outbox)))
                print(f"  Asked by {story['asked_by']['id']}, passed through {' > '.join(story['agents'])}")


if __name__ == "__main__":
    sys.exit(main())
