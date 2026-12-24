"""Who the agent is, and who asked."""
from shop import ANA, BEN, Bank, refund, rules, shop
from vsl_core import Invariant
from vsl_signals_node import Ask, Say


def test_an_agent_keeps_its_identity_and_each_start_is_a_new_instance(tmp_path):
    first = shop(tmp_path)
    second = shop(tmp_path, book=rules(business="Renamed"), model=lambda m, t: Say("a new model"))
    other = shop(tmp_path, name="other")
    assert first.instance.identity_key == second.instance.identity_key != other.instance.identity_key
    assert len({n.instance.instance_id for n in (first, second, other)}) == 3


def test_every_entry_says_which_agent_and_who_asked(tmp_path):
    node = shop(tmp_path)
    ana, ben = refund(node, "A1", 5), refund(node, "B1", 5, BEN)
    entries = list(node.ledger.store.all_entries())
    assert {(e.identity_key, e.instance_id) for e in entries} == {
        (str(node.instance.identity_key), node.instance.instance_id)}
    asked = {c: {e.payload["origin"]["asked_by"] for e in entries if e.decision_id == c} for c in (ana.call_id, ben.call_id)}
    assert all(len(who) == 1 for who in asked.values()) and asked[ana.call_id] != asked[ben.call_id]
    assert node.trace(ana.call_id)["asked_by"] == ANA


def test_requests_from_one_job_share_a_case(tmp_path):
    def model(messages, tools):
        return Ask("refund", {"order_id": "A1", "amount": 1}) if len(messages) < 4 else Say("Done")
    node = shop(tmp_path, model=model)
    node.run("x", caller=ANA, run_id="job")
    assert {e.payload["origin"]["case"] for e in node.ledger.store.all_entries() if e.decision_id} == {"job"}
    assert node.trace("job:2")["case"] == "job" and node.trace("job:2")["through"] == [str(node.instance.identity_key)]


def test_a_person_stepping_in_does_not_change_who_asked(tmp_path):
    book = rules()
    book["rule"][2]["never_more_than"] = 100
    node = shop(tmp_path, Bank(tmp_path), book=book)
    out = refund(node, "A2", 200)
    node.approve(out.call_id, "lead-proof")
    origins = [e.payload["origin"] for e in node.ledger.store.all_entries() if e.decision_id == out.call_id]
    assert len(origins) > 8 and all(o == origins[0] for o in origins)


def test_every_rule_is_a_vsl_core_invariant(tmp_path):
    node = shop(tmp_path, look=lambda call: None)
    assert [(g.invariant.name, type(g.invariant)) for g in node._gates.values()] == [
        (r.id, Invariant) for r in node.rules.rules]
