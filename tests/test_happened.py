"""The reply is not proof. What really happened is looked up."""

import pytest
from shop import ANA, BEN, Bank, checked, refund, rules, shop
from test_crash import child
from vsl_signals_node import Ask, DidNotHappen, RuleProblem, Say


def became(node, call):
    return [e.payload["became"] for e in node.ledger.store.all_entries() if e.decision_id == call and "became" in e.payload]


class Odd(Bank):
    """Says "paid", whatever it really does."""

    def __init__(self, folder, does):
        super().__init__(folder)
        self.does = does

    def pay(self, call):
        if self.does == "too much":
            super().pay(type(call)(call.id, {**call.args, "amount": 800}, call.facts, call.caller))
        if self.does == "twice":
            self.once = False
            super().pay(call), super().pay(call)
        return "paid"


def test_a_right_result_is_confirmed(tmp_path):
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, look=bank.look)
    out = refund(node, "A1", 80)
    assert (out.status, out.checked_by, became(node, out.call_id)) == ("done", "the other system", ["allowed"])
    assert node.ledger.enforcement(out.call_id).value == "BEFORE_ACTION" and node.ledger.audit().all_passed


def test_without_a_check_it_says_so(tmp_path):
    node = shop(tmp_path)
    out = refund(node, "A1", 80)
    assert (out.status, out.checked_by, became(node, out.call_id)) == ("done", None, ["not checked"])


@pytest.mark.parametrize("does", ["too much", "twice"])
def test_a_wrong_result_stops_the_agent_until_it_is_put_right(tmp_path, does):
    bank = Odd(tmp_path, does)
    node = shop(tmp_path, bank, look=bank.look)
    out = refund(node, "A1", 40)
    assert out.status == "drift" and became(node, out.call_id) == ["drift"]
    assert refund(shop(tmp_path, bank, look=bank.look), "B1", 10, BEN).status == "held"     # everyone, even after a restart
    assert not node.ledger.audit().all_passed
    key = node.holds()[0]["key"]
    with pytest.raises(ValueError, match="right first"):
        node.release(key, "lead-proof", why="It's fine")
    assert [w["status"] for w in node.waiting()] == ["drift"]
    with pytest.raises(PermissionError):
        node.settle(out.call_id, "other-proof", happened=True)
    node.settle(out.call_id, "lead-proof", happened=True)
    node.release(key, "lead-proof", why="The bank took the extra back")
    assert became(node, out.call_id) == ["drift", "allowed"] and node.ledger.audit().all_passed
    assert node.ledger.enforcement(out.call_id).value == "BEFORE_ACTION"
    bank.does = "too much"
    assert refund(node, "A1", 41).status == "refused"           # the 40 still counts


def test_the_business_can_hold_only_the_customer(tmp_path):
    bank = Odd(tmp_path, "too much")
    book = checked(hold={"after_refusals": 3, "applies_to": "caller.id", "wrong_result_holds": "caller.id"})
    node = shop(tmp_path, bank, look=bank.look, book=book)
    assert refund(node, "A1", 40).status == "drift"
    bank.does = "nothing"
    assert refund(node, "A1", 1).status == "held"
    assert refund(node, "B1", 1, BEN).status == "waiting"       # not held, but 800 of a shared 600 has really gone


def test_a_wrong_result_still_uses_up_the_shared_limit(tmp_path):
    bank = Odd(tmp_path, "twice")                               # nothing larger to see, so the 400 counts
    book = checked(hold={"after_refusals": 3, "applies_to": "caller.id", "wrong_result_holds": "caller.id"})
    node = shop(tmp_path, bank, look=bank.look, book=book)
    assert refund(node, "A2", 400).status == "drift"
    assert refund(node, "B1", 300, BEN).status == "waiting"     # 700 of a shared 600


@pytest.mark.parametrize("back", [True, False])
def test_what_really_went_counts_until_it_comes_back(tmp_path, back):
    bank = Odd(tmp_path, "too much")
    book = checked(hold={"after_refusals": 3, "applies_to": "caller.id", "wrong_result_holds": "caller.id"})
    node = shop(tmp_path, bank, look=bank.look, book=book)
    wrong = refund(node, "A1", 40)                              # 40 was allowed, 800 went
    ben = refund(node, "B1", 100, BEN)
    assert (wrong.status, ben.status) == ("drift", "waiting")
    book["rule"].append({"id": "new", "action": "refund", "say": "A limit added later", "add_up": "request.amount",
                         "for_each": "caller.id", "never_more_than": 700})
    good = Bank(tmp_path)
    late = shop(tmp_path, good, look=good.look, book=book)
    if back:                                                    # the bank took 760 back
        db = bank.db()
        with db:
            db.execute("UPDATE paid SET body=replace(body, '800.0', '40.0')")
        db.close()
    node.settle(wrong.call_id, "lead-proof", happened=True)
    node.release(node.holds()[0]["key"], "lead-proof", why="Put right")
    if not back:                                                # a person's word does not bring the money back
        assert refund(late, "B1", 100, BEN).status == "waiting" and refund(late, "A2", 1).status == "refused"
        return
    assert refund(late, "B1", 100, BEN).status == "done"
    assert refund(late, "A2", 400).status == "done"             # 440 of 500


def test_not_showing_yet_is_not_the_same_as_never(tmp_path):
    bank = Odd(tmp_path, "nothing")
    node = shop(tmp_path, bank, look=bank.look)
    out = refund(node, "A1", 80)
    assert out.status == "unsure" and refund(node, "A1", 1).status == "refused"     # still set aside
    size = len(list(node.ledger.store.all_entries()))
    assert node.look_again() == [] and len(list(node.ledger.store.all_entries())) == size
    Bank.pay(bank, type("C", (), {"id": out.call_id, "facts": {"customer": "ana", "order_id": "A1"},
                                  "args": {"amount": 80}, "caller": ANA})())        # it lands late
    assert [o.status for o in node.look_again()] == ["done"] and became(node, out.call_id) == ["not known", "allowed"]
    actions = [e for e in node.ledger.store.all_entries() if e.decision_id == out.call_id and "action" in e.payload]
    assert len(actions) == 1 and node.look_again() == []


def test_the_other_system_can_say_it_never_will(tmp_path):
    def never(call):
        raise DidNotHappen("Cancelled at the bank")
    bank = Odd(tmp_path, "nothing")
    out = refund(shop(tmp_path, bank, look=never), "A1", 80)
    assert (out.status, out.reason, out.checked_by) == ("failed", "Cancelled at the bank", "the other system")
    assert refund(shop(tmp_path, Bank(tmp_path), look=Bank(tmp_path).look), "A1", 80).status == "done"   # given back


def test_paid_although_the_reply_said_no(tmp_path):
    bank = Bank(tmp_path)
    real = bank.pay

    def pay(call):
        real(call)
        raise DidNotHappen("declined")
    bank.pay = pay
    assert refund(shop(tmp_path, bank, look=bank.look), "A1", 80).status == "done"


@pytest.mark.parametrize("answer", [{}, {"amount": "80", "times": 1}, [1, 2], {"amount": object()}, 7])
def test_a_muddled_answer_is_not_known(tmp_path, answer):
    node = shop(tmp_path, look=lambda call: answer)
    assert refund(node, "A1", 80).status == "unsure" and not node.holds()
    size = len(list(node.ledger.store.all_entries()))
    assert node.look_again() == [] and len(list(node.ledger.store.all_entries())) == size


def test_one_clear_fault_is_enough_even_if_the_rest_is_missing(tmp_path):
    assert refund(shop(tmp_path, look=lambda call: {"amount": 800}), "A1", 80).status == "drift"


def test_a_person_can_be_the_check(tmp_path):
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, look="ask a person")
    out = refund(node, "A1", 80)
    assert out.status == "unsure" and [o.status for o in node.resume()] == ["unsure"] and len(bank.books()) == 1
    assert node.settle(out.call_id, "lead-proof", happened=True).checked_by == "a person"


def test_after_a_crash_it_looks_before_paying_again(tmp_path):
    code = "b = Bank(folder, once=False, crash='after')\nrefund(shop(folder, b, look=b.look), 'A1', 80)"
    assert child(tmp_path, code).returncode == 9
    bank = Bank(tmp_path, once=False)                           # this bank would pay twice
    node = shop(tmp_path, bank, look=bank.look)
    out, = node.resume()
    assert out.status == "done" and len(bank.books()) == 1
    assert node.ledger.enforcement(out.call_id).value == "BEFORE_ACTION"


def test_a_run_stops_at_a_wrong_result(tmp_path):
    bank = Odd(tmp_path, "too much")
    model = lambda m, t: Ask("refund", {"order_id": "A1", "amount": 1}) if len(m) < 8 else Say("Done")
    run = shop(tmp_path, bank, look=bank.look, model=model).run("x", caller=ANA)
    assert run.status == "held" and len(bank.books()) == 1
    assert run.messages[-1]["status"] == "drift"                # it did not go on to ask for more


def test_the_rules_must_say_what_is_right(tmp_path):
    with pytest.raises(RuleProblem, match="no rule says what is right"):
        shop(tmp_path, look=lambda c: None, book=rules())
    with pytest.raises(RuleProblem, match="no rule that is checked before"):
        shop(tmp_path, look=lambda c: None, book={**checked(), "rule": checked()["rule"][5:]})
    with pytest.raises(RuleProblem, match="has no happened.amount"):
        shop(tmp_path, book=checked())
    odd = checked()
    odd["rule"][5] = {**odd["rule"][5], "otherwise": "ask a person"}
    with pytest.raises(RuleProblem, match="otherwise has no use"):
        shop(tmp_path, look=lambda c: None, book=odd)
    with pytest.raises(RuleProblem, match="never be settled"):
        book = checked(people={"release": ["Lead"]}, if_a_fact_is_missing="refuse")
        shop(tmp_path, look=lambda c: None, book={**book, "rule": [
            {k: v for k, v in r.items() if k != "otherwise"} for r in book["rule"]]})
    with pytest.raises(RuleProblem, match="happened must be"):
        shop(tmp_path, look="yes")
