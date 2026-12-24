"""A job is finished when everything it asked for has settled, not when the model says so."""
import threading

import pytest
from shop import ANA, Bank, checked, refund, rules, shop
from test_crash import child
from test_happened import Odd
from vsl_signals_node import Action, Ask, Node, RuleProblem, Say


def small_limit(limit=100):
    book = checked()
    book["rule"][2]["never_more_than"] = limit
    return book


def scripted(*asks):
    """Asks for each in turn, then says how it stands. Reads only the messages, as a model does."""
    def model(messages, tools):
        asked = sum("action" in m for m in messages if m["from"] == "model")
        if asked < len(asks):
            return Ask("refund", dict(zip(("order_id", "amount"), asks[asked])))
        last = [m["status"] for m in messages if "status" in m]
        return Say(" ".join(last))
    return model


@pytest.fixture
def bank(tmp_path):
    return Bank(tmp_path)


def test_it_waits_for_a_person_through_a_restart_then_finishes(tmp_path, bank):
    made = dict(look=bank.look, book=small_limit(), model=scripted(("A2", 200)))
    run = shop(tmp_path, bank, **made).run("x", caller=ANA, run_id="j")
    assert (run.status, run.waiting_for) == ("waiting", ("j:2",)) and bank.books() == []
    node = shop(tmp_path, bank, **made)                         # everything restarted
    node.resume()
    assert node.carry_on() == [] and node.jobs("waiting")[0].id == "j"
    assert node.run("x", caller=ANA, run_id="j").status == "waiting"
    node.approve("j:2", "lead-proof")
    run, = node.carry_on()
    assert (run.status, run.answer, run.waiting_for) == ("finished", "waiting done", ()) and len(bank.books()) == 1
    assert node.carry_on() == [] and node.jobs("waiting") == []


@pytest.mark.parametrize("end", ["declined", "refused"])
def test_the_model_hears_when_the_answer_is_no(tmp_path, bank, end):
    node = shop(tmp_path, bank, look=bank.look, book=small_limit(), model=scripted(("A2", 200)))
    call, = node.run("x", caller=ANA).waiting_for
    if end == "declined":
        node.decline(call, "lead-proof")
    else:
        node._actions["refund"].facts.__globals__["ORDERS"]["A2"]["days"] = 99
        try:
            assert node.approve(call, "lead-proof").status == "refused"
        finally:
            node._actions["refund"].facts.__globals__["ORDERS"]["A2"]["days"] = 5
    run, = node.carry_on()
    assert (run.status, run.answer) == ("finished", f"waiting {end}") and bank.books() == []


def test_a_late_payment_finishes_the_job(tmp_path):
    bank = Odd(tmp_path, "nothing")
    node = shop(tmp_path, bank, look=bank.look, model=scripted(("A1", 80)))
    run = node.run("x", caller=ANA)
    assert run.status == "waiting" and node.carry_on() == []
    call = run.waiting_for[0]
    Bank.pay(bank, type("C", (), {"id": call, "facts": {"customer": "ana", "order_id": "A1"}, "args": {"amount": 80}, "caller": ANA})())
    assert [r.answer for r in node.carry_on()] == ["unsure done"]


def test_it_waits_for_every_request(tmp_path, bank):
    node = shop(tmp_path, bank, look=bank.look, book=small_limit(10), model=scripted(("A1", 20), ("A2", 30), ("A1", 5)))
    run = node.run("x", caller=ANA)
    assert len(run.waiting_for) == 2 and len(bank.books()) == 1
    node.approve(run.waiting_for[0], "lead-proof")
    assert node.carry_on() == []
    node.decline(run.waiting_for[1], "lead-proof")
    assert [r.status for r in node.carry_on()] == ["finished"]


def test_a_held_job_carries_on_only_after_release(tmp_path):
    bank = Odd(tmp_path, "too much")
    node = shop(tmp_path, bank, look=bank.look, model=scripted(("A1", 5)))
    run = node.run("x", caller=ANA)
    assert run.status == "held" and node.carry_on() == []
    node.settle(run.waiting_for[0], "lead-proof", happened=True)
    assert node.carry_on() == []                                # put right, but not released
    node.release(node.holds()[0]["key"], "lead-proof", why="Fixed")
    assert [(r.status, r.answer) for r in node.carry_on()] == [("finished", "drift done")]


def test_two_copies_never_do_a_job_twice(tmp_path, bank):
    node = shop(tmp_path, bank, look=bank.look, book=small_limit(), model=scripted(("A2", 200), ("A1", 10)))
    run = node.run("x", caller=ANA)
    for call in run.waiting_for:
        node.approve(call, "lead-proof")
    together = threading.Barrier(4)
    copies = [shop(tmp_path, bank, look=bank.look, book=small_limit(), model=node.model) for _ in range(4)]

    def go(copy):
        together.wait()
        copy.carry_on()
    threads = [threading.Thread(target=go, args=(c,)) for c in copies]
    [t.start() for t in threads], [t.join() for t in threads]
    job, = node.jobs()
    assert job.status == "finished" and sum(m["from"] == "update" for m in job.messages) == len(run.waiting_for)


def test_a_crash_after_approval_is_picked_up(tmp_path):
    code = ("from test_jobs import *\nb = Bank(folder, crash='after')\n"
            "n = shop(folder, b, look=b.look, book=small_limit(), model=scripted(('A2', 200)))\n"
            "n.run('x', caller=ANA, run_id='j')\nn.approve('j:2', 'lead-proof')")
    assert child(tmp_path, code).returncode == 9
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, look=bank.look, book=small_limit(), model=scripted(("A2", 200)))
    assert node.jobs()[0].waiting_for == ("j:2",)
    node.resume()
    assert [r.status for r in node.carry_on()] == ["finished"] and len(bank.books()) == 1


def notes(tmp_path, model, **changes):
    done = []
    note = Action("write_note", run=lambda c: done.append(c.args["text"]), args={"text": "text"}, risky=False)
    node = Node("n", rules=rules(rule=[], **changes), actions=[note], state=tmp_path, durable=False, who_is=str, model=model,
                most_steps=5)
    return node, done


def test_the_business_can_say_what_every_job_needs(tmp_path):
    def forgetful(messages, tools):
        reminded = any("Still to do: write_note" in m.get("text", "") for m in messages if m["from"] == "update")
        wrote = any(m.get("action") == "write_note" for m in messages)
        return Ask("write_note", {"text": "hello"}) if reminded and not wrote else Say("All done")
    node, done = notes(tmp_path, forgetful, job={"must_do": ["write_note"]})
    assert node.run("x", caller=ANA).status == "finished" and done == ["hello"]


def test_a_model_that_never_does_it_does_not_finish(tmp_path):
    node, done = notes(tmp_path, lambda m, t: Say("All done"), job={"must_do": ["write_note"]})
    assert node.run("x", caller=ANA).status == "out of steps" and done == []


def test_must_do_is_checked_when_the_rules_are_read(tmp_path):
    with pytest.raises(RuleProblem, match="no action called 'fly'"):
        notes(tmp_path, None, job={"must_do": ["fly"]})


def test_a_job_survives_its_model_being_down(tmp_path, bank):
    up = []

    def model(messages, tools):
        if len(messages) > 2 and not up:
            raise ConnectionError("no answer")
        return scripted(("A1", 5))(messages, tools)
    node = shop(tmp_path, bank, look=bank.look, model=model)
    with pytest.raises(ConnectionError):
        node.run("x", caller=ANA, run_id="j")
    up.append(1)
    node.resume()
    assert node.jobs()[0].status == "finished" and len(bank.books()) == 1


def test_it_hears_what_was_settled_while_it_was_thinking(tmp_path, bank):
    def model(messages, tools):
        if messages[-1].get("status") == "waiting":
            node.approve("j:2", "lead-proof")                   # a person decides at this very moment
        return scripted(("A2", 200))(messages, tools)
    node = shop(tmp_path, bank, look=bank.look, book=small_limit(), model=model)
    run = node.run("x", caller=ANA, run_id="j")
    assert (run.status, run.answer) == ("finished", "waiting done")


def test_a_slow_copy_does_not_overwrite_a_faster_one(tmp_path, bank):
    fast = shop(tmp_path, bank, look=bank.look, model=scripted(("A1", 5)))
    finished = []

    def slow_model(messages, tools):
        if not finished:
            finished.append(fast.run("x", caller=ANA, run_id="j"))
        return Say("something else")
    run = shop(tmp_path, bank, look=bank.look, model=slow_model).run("x", caller=ANA, run_id="j")
    assert finished[0].status == "finished" and run.messages == finished[0].messages and len(bank.books()) == 1


def test_the_model_is_told_what_a_person_can_allow(tmp_path):
    from shop import shop as make
    from vsl_signals_node import Say as Stop
    seen = {}

    def model(messages, tools):
        seen.update({t["name"]: t.get("a_person_can_allow") for t in tools})
        return Stop("ok")
    node = make(tmp_path, model=model)
    node.run("x", caller={"id": "ana"})
    expected = [r.say for r in node.rules.before("refund") if r.otherwise == "ask a person"]
    assert expected and seen["refund"] == expected
    assert all(v is None for k, v in seen.items() if not any(
        r.otherwise == "ask a person" for r in node.rules.before(k)))
