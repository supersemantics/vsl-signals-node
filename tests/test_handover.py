"""One agent has a case at all times, whatever is stopped, lost, late or repeated."""
import random
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from shop import ANA, BEN, FACTS, Bank, checked, look_up, refund, rules, who_is
from vsl_signals_node import Action, Ask, FolderPost, Node, RuleProblem, Say, hand_over_to
from vsl_signals_node.ledger import Together
from vsl_signals_node.memory import Memory

TO = {"desk": "payments", "payments": "desk"}


class Post:
    """In memory. Can lose letters, repeat them, or be down."""

    def __init__(self, lose=0.0, repeat=0.0, seed=0):
        self.box, self.old, self.lose, self.repeat = {}, [], lose, repeat
        self.random, self.down, self.tick = random.Random(seed), False, lambda: None

    def send(self, to, letter):
        self.tick()
        if self.down:
            raise ConnectionError("the post is down")
        self.old.append((to, letter))
        if self.random.random() >= self.lose:
            self.box.setdefault(to, {})[letter["kind"], letter["offer"]] = letter
        self.tick()

    def letters(self, name):
        self.tick()
        again = [x for to, x in self.old if to == name and self.random.random() < self.repeat]
        found = list(self.box.get(name, {}).values()) + again
        self.random.shuffle(found)
        return found

    def remove(self, name, letter):
        self.tick()
        self.box.get(name, {}).pop((letter["kind"], letter["offer"]), None)


def book(name, **changes):
    made = {**checked(), "handover": {"accept_from": [TO[name]]}, **changes}
    move = {"id": "move", "action": f"hand_over_to_{TO[name]}", "say": "Not for ever", "add_up": "times",
            "for_each": "caller.id", "never_more_than": 20}
    return {**made, "rule": made["rule"] + [move]}


def agent(folder, name, bank, post, model=None, rules=None, state=None, **options):
    pay = Action("refund", run=bank.pay, args={"order_id": "text", "amount": "number"}, facts=look_up, fact_names=FACTS,
                 safe_to_retry=True, happened=bank.look, happened_names=("amount", "order_id", "times"))
    return Node(name, rules=rules or book(name), actions=[pay, hand_over_to(TO[name])], state=Path(folder) / (state or name),
                who_is=who_is, durable=False, post=post, model=model, **options)


def give(note="please pay this"):
    return lambda name: Ask(f"hand_over_to_{TO[name]}", {"note": note})


def steps(name, *todo):
    """Does each step once, then says it's done. Counts its own asks in the messages, as a model would."""
    def model(messages, tools):
        n = sum("action" in m for m in messages if m["from"] == "model")
        if n < len(todo):
            return todo[n](name) if callable(todo[n]) else Ask("refund", dict(zip(("order_id", "amount"), todo[n])))
        return Say("done")
    return model


def settle(*nodes, rounds=60):
    quiet = 0
    for _ in range(rounds):
        moved = [r for n in nodes for r in n.carry_on()]
        quiet = 0 if moved else quiet + 1
        if quiet > 3 and not any(j.status in ("waiting", "running") for n in nodes for j in n.jobs()):
            break


def owners(folder, case="j"):
    """Read straight from the files, not through Signals."""
    states = {}
    for name in TO:
        file = Path(folder) / name / "memory.db"
        if file.exists():
            db = sqlite3.connect(file, timeout=5)
            try:
                states[name] = db.execute("SELECT state FROM cases WHERE id=?", (case,)).fetchone()
            except sqlite3.OperationalError:
                pass
            db.close()
    found = [s[0] for s in states.values() if s]
    return found


def check_owner(folder):
    found = owners(folder)
    assert found.count("own") <= 1, "two agents have the case"
    assert not found or "own" in found or "offered" in found, "nobody has the case"


@pytest.fixture
def bank(tmp_path):
    return Bank(tmp_path)


@pytest.fixture
def pair(tmp_path, bank):
    post = Post()
    return (agent(tmp_path, "desk", bank, post, steps("desk", give())),
            agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 80))), post)


def test_a_case_moves_and_still_belongs_to_whoever_asked(tmp_path, bank, pair):
    desk, payments, _ = pair
    run = desk.run("Refund A1", caller=ANA, run_id="j")
    assert run.status == "waiting" and run.waiting_for and desk.waiting() == []
    assert refund(desk, "A1", 5, case="j").status == "moved" and bank.books() == []
    settle(desk, payments)
    theirs, = payments.jobs()
    assert (desk.jobs()[0].status, theirs.status, len(bank.books())) == ("handed over", "finished", 1)
    first = theirs.messages[0]
    assert (first["text"], first["handed_over_by"], first["note"]) == ("Refund A1", "desk", "please pay this")
    call = next(e.decision_id for e in payments.ledger.store.all_entries() if e.payload.get("action") or "how" in e.payload)
    story = payments.trace(call)
    assert (story["asked_by"], story["agents"], len(set(story["through"]))) == (ANA, ["desk", "payments"], 2)
    # Both ledgers name the same person, without giving the name.
    who = [{e.payload["origin"]["asked_by"] for e in n.ledger.store.all_entries() if "origin" in e.payload} for n in (desk, payments)]
    assert who[0] == who[1] and len(who[0]) == 1
    assert all(n.ledger.audit().all_passed for n in (desk, payments))


def test_it_can_come_back(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", ("A2", 20), give("your turn"), ("A2", 30)))
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 10), give("back to you")))
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments)
    assert (desk.jobs()[0].status, payments.jobs()[0].status) == ("finished", "handed over") and len(bank.books()) == 3
    back = next(m for m in desk.jobs()[0].messages if m.get("handed_over_by"))
    assert [(x["by"], x["status"]) for x in back["so_far"]] == [("desk", "done"), ("payments", "done")]
    last = list(desk.ledger.store.all_entries())[-1]
    assert len(last.payload["origin"]["through"]) == 3 if "origin" in last.payload else True
    assert len({b[1] + str(b[2]) for b in bank.books()}) == 3


def test_limits_cannot_be_escaped_by_handing_over(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give()))
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 80), ("A2", 100)))
    assert refund(desk, "A2", 450).status == "done"             # an earlier job, of 500 a day
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments, rounds=5)
    job, = payments.jobs()
    assert [m["status"] for m in job.messages if m["from"] == "result"] == ["waiting", "refused"]
    assert len(bank.books()) == 1
    assert refund(payments, "B1", 50, BEN).status == "done"     # nobody else is affected


def test_refusals_are_carried_too(tmp_path, bank, pair):
    desk, payments, _ = pair
    for _ in range(2):
        assert refund(desk, "B1", 5).status == "refused"
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments, rounds=3)
    assert refund(payments, "B1", 5).status == "refused" and refund(payments, "A2", 5).status == "held"


def test_carried_refusals_can_place_a_hold_at_once(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give()))
    strict = book("payments", hold={"after_refusals": 2, "within": "1 day", "applies_to": "caller.id"})
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 5)), rules=strict)
    for _ in range(2):
        refund(desk, "B1", 5)
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments, rounds=3)
    assert payments.jobs()[0].status == "held" and bank.books() == [] and refund(payments, "B1", 5, BEN).status == "done"


def test_forgiven_refusals_are_not_carried(tmp_path, bank, pair):
    desk, payments, _ = pair
    for _ in range(3):
        refund(desk, "B1", 5)
    desk.release(desk.holds()[0]["key"], "lead-proof", why="A mistake")
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments, rounds=3)
    assert refund(payments, "B1", 5).status == "refused" and refund(payments, "A2", 5).status == "done"


def test_nothing_unsettled_can_be_handed_over(tmp_path, bank):
    desk = agent(tmp_path, "desk", bank, Post(), steps("desk", ("A2", 450), ("A1", 80), give()))
    run = desk.run("x", caller=ANA, run_id="j")
    assert [m["status"] for m in run.messages if m["from"] == "result"] == ["done", "waiting", "refused"]
    assert "have not settled: refund" in run.messages[-2]["reason"] and owners(tmp_path) == []


def test_a_held_agent_cannot_hand_over_or_accept(tmp_path, bank, pair):
    desk, payments, _ = pair
    payments.hold("checks", by="a tool")
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments, rounds=3)
    assert owners(tmp_path) == ["offered"]
    payments.release("agent:payments", "lead-proof", why="ok")
    settle(desk, payments)
    assert payments.jobs()[0].status == "finished"
    desk.hold("checks", by="a tool")
    assert desk.run("y", caller=ANA, run_id="k").status == "held" and owners(tmp_path, "k") == []


def test_what_every_job_needs_is_done_before_it_moves(tmp_path, bank):
    desk = agent(tmp_path, "desk", bank, Post(), steps("desk", give(), give(), give(), give(), ("A1", 5), give()),
                 rules=book("desk", job={"must_do": ["refund"]}))
    run = desk.run("x", caller=ANA, run_id="j")
    assert [m["status"] for m in run.messages if m["from"] == "result"] == ["refused"] * 4 + ["done", "unsure"]
    assert run.messages[2]["reason"] == "Not yet. Still to do: refund" and not desk.holds()


def test_taking_a_case_back(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give(), ("A1", 80)))
    post.down = True
    assert desk.run("x", caller=ANA, run_id="j").status == "waiting" and "down" in desk.post_trouble
    desk.take_back("j")
    desk.carry_on()
    assert owners(tmp_path) == ["offered"] and bank.books() == []       # no answer yet, so it does not touch it
    post.down = False
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 80)))
    settle(desk, payments)
    assert desk.jobs()[0].status == "finished" and payments.jobs() == [] and len(bank.books()) == 1
    with pytest.raises(ValueError, match="not on offer"):
        desk.take_back("j")


def test_too_late_to_take_back(tmp_path, bank, pair):
    desk, payments, _ = pair
    desk.run("x", caller=ANA, run_id="j")
    payments.carry_on()
    desk.take_back("j")
    settle(desk, payments)
    assert (desk.jobs()[0].status, payments.jobs()[0].status, len(bank.books())) == ("handed over", "finished", 1)


def test_the_business_says_who_may_send_cases(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give(), ("A1", 80)))
    payments = agent(tmp_path, "payments", bank, post, steps("payments"), rules=book("payments", handover={}))
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments)
    assert desk.jobs()[0].status == "finished" and payments.jobs() == []
    assert "does not take cases from desk" in next(m for m in desk.jobs()[0].messages if m["from"] == "update")["reason"]


def test_a_person_can_decide_whether_a_case_moves(tmp_path, bank):
    post, rules_ = Post(), book("desk")
    rules_["rule"][-1] = {"id": "move", "action": "hand_over_to_payments", "say": "Only Ben's cases", "otherwise": "ask a person",
                          "require": 'caller.id == "ben"'}
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give()), rules=rules_)
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 80)))
    run = desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments, rounds=3)
    assert owners(tmp_path) == [] and [w["status"] for w in desk.waiting()] == ["waiting"]
    desk.approve(run.waiting_for[0], "lead-proof")
    settle(desk, payments)
    assert payments.jobs()[0].status == "finished"


def test_only_the_other_agent_can_settle_it(tmp_path, pair):
    desk, _, _ = pair
    call, = desk.run("x", caller=ANA, run_id="j").waiting_for
    with pytest.raises(ValueError, match="take_back"):
        desk.settle(call, "lead-proof", happened=False)
    assert owners(tmp_path) == ["offered"]


def test_two_cases_with_the_same_name_are_kept_apart(tmp_path, bank, pair):
    desk, payments, _ = pair
    payments.model = steps("payments", ("B1", 5))
    payments.run("theirs", caller=BEN, run_id="j")
    desk.model = steps("desk", give(), ("A1", 80))
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments)
    assert desk.jobs()[0].status == "finished" and len(payments.jobs()) == 1 and len(bank.books()) == 2


@pytest.mark.parametrize("spoil", [
    {"caller": {}}, {"used": 5}, {"used": [{"id": 1}]}, {"goal": None}, {"through": "x"}, {"case": ["j"]},
    {"used": [{"id": "x/1", "action": "refund", "status": "done", "at": "soon", "request": 5, "fact": None, "caller": [],
               "really": 3, "case": 1}]}])
def test_a_letter_that_makes_no_sense_is_declined_and_blocks_nothing(tmp_path, bank, spoil):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give(), ("A1", 5)))
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A2", 5)))
    real = post.send
    post.send = lambda to, x: real(to, {**x, **spoil} if x["kind"] == "offer" and x["case"] == "j" else x)
    desk.run("x", caller=ANA, run_id="j")
    desk.model = steps("desk", give())
    desk.run("x", caller=BEN, run_id="k")
    desk.model = steps("desk", give(), ("A1", 5))
    settle(desk, payments)
    assert {j.id: j.status for j in desk.jobs()} == {"j": "finished", "k": "handed over"}


def test_an_answer_only_counts_from_the_agent_that_was_asked(tmp_path, pair):
    desk, _, post = pair
    desk.run("x", caller=ANA, run_id="j")
    offer = post.box["payments"].popitem()[1]["offer"]
    post.box["desk"] = {("declined", offer): {"kind": "declined", "offer": offer, "from": "stranger", "to": "desk", "why": ""}}
    desk.carry_on()
    assert owners(tmp_path) == ["offered"]


def test_agents_that_share_memory_do_not_count_twice(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", ("A2", 100), give()), state="one")
    payments = agent(tmp_path, "payments", bank, post, steps("payments", ("A2", 350)), state="one")
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments)
    assert payments.jobs()[0].status == "finished" and len(bank.books()) == 2       # 450 of 500, not 550
    assert refund(payments, "A1", 60).status == "waiting"


def test_going_round_and_round_ends(tmp_path, bank):
    post = Post()
    desk = agent(tmp_path, "desk", bank, post, steps("desk", *[give()] * 50), most_steps=5)
    payments = agent(tmp_path, "payments", bank, post, steps("payments", *[give()] * 50), most_steps=5)
    desk.run("x", caller=ANA, run_id="j")
    settle(desk, payments)
    assert "out of steps" in {j.status for n in (desk, payments) for j in n.jobs()}


def test_the_same_story_through_a_folder(tmp_path, bank):
    post = FolderPost(tmp_path / "post")
    desk = agent(tmp_path, "desk", bank, post, steps("desk", give()))
    payments = agent(tmp_path, "payments", bank, FolderPost(tmp_path / "post"), steps("payments", ("A1", 80)))
    desk.run("x", caller=ANA, run_id="j")
    (tmp_path / "post" / next((tmp_path / "post").iterdir()).name / "junk.json").write_text("{half a let")
    settle(desk, payments)
    assert (desk.jobs()[0].status, payments.jobs()[0].status, len(bank.books())) == ("handed over", "finished", 1)
    assert [f.name for f in (tmp_path / "post").rglob("*.json")] == ["junk.json"]


def test_it_is_checked_before_the_agent_starts(tmp_path, bank):
    with pytest.raises(ValueError, match="needs post="):
        agent(tmp_path, "desk", bank, None)
    with pytest.raises(RuleProblem, match="hand_over_to_payments is risky and has no rule"):
        agent(tmp_path, "desk", bank, Post(), rules={**checked()})
    with pytest.raises(RuleProblem, match="accept_from must be a list"):
        agent(tmp_path, "desk", bank, Post(), rules=book("desk", handover={"accept_from": "payments"}))


@pytest.mark.parametrize("who, how", [("desk", "sending"), ("payments", "sending"), ("payments", "before"), ("payments", "after")])
def test_two_real_programs_one_killed(tmp_path, who, how):
    code = """
import os, sys
sys.path.insert(0, 'tests')
from test_handover import *
who, how = sys.argv[2:]
class Dies(FolderPost):
    def send(self, to, letter):
        super().send(to, letter)
        os._exit(9)
folder = Path(sys.argv[1])
bank = Bank(folder, crash=how if how != 'sending' else None)
post = (Dies if how == 'sending' else FolderPost)(folder / 'post')
if who == 'desk':
    agent(folder, 'desk', bank, post, steps('desk', give())).run('x', caller=ANA, run_id='j')
else:
    agent(folder, 'payments', bank, post, steps('payments', ('A1', 80))).carry_on()
"""
    bank, post = Bank(tmp_path), FolderPost(tmp_path / "post")
    if who == "payments":
        agent(tmp_path, "desk", bank, post, steps("desk", give())).run("x", caller=ANA, run_id="j")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path), who, how], cwd=Path(__file__).parents[1],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 9, done.stderr
    nodes = [agent(tmp_path, "desk", bank, post, steps("desk", give())),
             agent(tmp_path, "payments", bank, post, steps("payments", ("A1", 80)))]
    for n in nodes:
        n.resume()
    settle(*nodes)
    assert [n.jobs()[0].status for n in nodes] == ["handed over", "finished"] and len(bank.books()) == 1
    check_owner(tmp_path)


class Stop(BaseException):
    """The power goes, at this exact point."""


def story(folder, bank, post, models):
    return [agent(folder, n, bank, post, m) for n, m in models.items()]


@pytest.mark.parametrize("part", range(8))
def test_stopped_at_every_point(tmp_path, monkeypatch, part):
    """Between any two saves, letters or payments. Then both start again."""
    count, stop_at, watched = 0, None, None

    def tick():
        nonlocal count, stop_at
        if watched:
            check_owner(watched)
        count += 1
        if count == stop_at:
            stop_at = None
            raise Stop
    real = Memory.change

    @contextmanager
    def change(self):
        tick()
        with real(self) as db:
            yield db
        tick()
    monkeypatch.setattr(Memory, "change", change)
    written = Together._save
    monkeypatch.setattr(Together, "_save", lambda self, entries: (written(self, entries), tick()))   # in the ledger, not in memory
    models = {"desk": steps("desk", ("A2", 20), give(), ("A2", 30)),
              "payments": steps("payments", ("A1", 10), give("back to you"))}

    def tell(folder, at):
        nonlocal count, stop_at, watched
        folder.mkdir()
        bank, post = Bank(folder), Post()
        pay = bank.pay
        bank.pay = lambda call: (tick(), pay(call), tick())[1]
        nodes = story(folder, bank, post, models)
        count, stop_at, watched, post.tick = 0, at, folder, tick
        try:
            nodes[0].run("x", caller=ANA, run_id="j")
            settle(*nodes)
        except Stop:
            nodes = story(folder, bank, post, models)
            for n in nodes:
                n.resume()
            if not nodes[0].jobs():
                nodes[0].run("x", caller=ANA, run_id="j")
            settle(*nodes)
        points, watched = count, None
        assert [n.jobs()[0].status for n in nodes] == ["finished", "handed over"], at
        assert sorted(b[2] for b in bank.books()) == [10, 20, 30], at
        assert all(n.ledger.audit().all_passed and n.ledger.verify_integrity() for n in nodes), at
        return points
    points = tell(tmp_path / "whole", None)
    assert points > 60
    for at in range(1 + part, points + 1, 8):
        tell(tmp_path / f"s{at}", at)


@pytest.mark.parametrize("seed", range(16))
def test_letters_lost_repeated_and_out_of_order(tmp_path, seed):
    bank, post = Bank(tmp_path), Post(lose=0.4, repeat=0.4, seed=seed)
    chance = random.Random(seed)
    nodes = story(tmp_path, bank, post, {"desk": steps("desk", ("A2", 20), give(), ("A2", 30), give(), ("A2", 5)),
                                         "payments": steps("payments", ("A1", 10), give(), ("A1", 15), give())})
    nodes[0].run("x", caller=ANA, run_id="j")
    for _ in range(150):
        node = chance.choice(nodes)
        if chance.random() < 0.15:
            try:
                node.take_back("j")
            except ValueError:
                pass
        node.carry_on()
        check_owner(tmp_path)
    settle(*nodes, rounds=100)
    check_owner(tmp_path)
    final = sorted(j.status for n in nodes for j in n.jobs())
    assert final in (["finished", "handed over"], ["finished"]), final
    paid = sorted(b[2] for b in bank.books())
    assert len(paid) == len(set(paid)) and all(n.ledger.verify_integrity() for n in nodes)


def test_one_agent_per_case_in_a_shared_memory(tmp_path):
    from shop import refund, shop
    one, two = shop(tmp_path), shop(tmp_path, name="two")
    order = {"order_id": "A1", "amount": 5}
    assert one.ask("refund", order, caller={"id": "ana"}, case="c").status == "done"
    assert two.ask("refund", order, caller={"id": "ana"}, case="c").status == "moved"
    assert one.ask("refund", order, caller={"id": "ana"}, case="c").status == "done"
    assert refund(two, "A1", 5).status == "done"
