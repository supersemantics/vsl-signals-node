"""The check command, and the folder people are told to copy."""
import copy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from vsl_signals_node import Node, RuleProblem
from vsl_signals_node.check import actions_in, check, main

START = Path(__file__).parents[1] / "examples" / "start_here"
ACTIONS = actions_in(START / "agent.py")
RULES = tomllib.loads((START / "rules.toml").read_text("utf-8"))


def changed(change):
    book = copy.deepcopy(RULES)
    change(book)
    return check(book, ACTIONS)


def test_the_starting_folder_is_ready(capsys):
    assert main([str(START / "rules.toml"), str(START / "agent.py")]) == 0
    said = capsys.readouterr().out
    assert "READY. Nothing was run" in said and "in any 30 days, at most 1; otherwise refuse" in said
    report = check(RULES, ACTIONS)
    assert len(report.examples) == 5 and not any("No example breaks" in c for c in report.confirm)
    assert sys.modules["agent"].SHOP.discounts == {}            # nothing was run


def test_the_starting_folder_works():
    done = subprocess.run([sys.executable, str(START / "agent.py")], capture_output=True, text=True, timeout=60)
    assert "waiting - It is waiting" in done.stdout and "says yes: done" in done.stdout and "50)}" in done.stdout, done.stderr


def test_an_unanswered_question_stops_everything(tmp_path):
    report = changed(lambda b: b.update(not_answered=["Who may go over 20%?"]))
    assert report.problems == ("The business has not answered: Who may go over 20%?",)
    assert len(report.examples) == 5 and report.meaning             # the rest is still checked
    assert len(changed(lambda b: (b.update(not_answered=["?"]), b["rule"].pop(4))).problems) == 2
    assert not changed(lambda b: b.update(not_answered="all of it")).ready
    with pytest.raises(RuleProblem, match="has not answered"):
        Node("a", rules={**RULES, "not_answered": ["?"]}, actions=ACTIONS, state=tmp_path, who_is=str)


@pytest.mark.parametrize("change, says", [
    (lambda b: b["rule"][0].update(require="request.percent <= 60"), 'half price: the business expects "ask a person", but the rules say "allowed"'),
    (lambda b: b["rule"][2].update(require="fact.orders >= 9"), 'asks for 10%: the business expects "allowed", but the rules say "refused"'),
    (lambda b: b["rule"][3].update(never_more_than=2), "A second discount"),
    (lambda b: b["example"][0].update(expect="yes"), "expect must be one of"),
    (lambda b: b["example"][0].update(action="fly"), "no action called 'fly'"),
    (lambda b: b["example"][0].update(fact={"order": 1}), "has no fact.order"),
    (lambda b: b["example"][0].update(request={"amount": 1}), "has no request.amount"),
    (lambda b: b["example"][0].update(request={}), "makes no sense"),
    (lambda b: b["example"][0].update(request=5), "must look like"),
    (lambda b: b["example"][4].update(earlier=[{"request": {"percent": 90}}]), "earlier request 1 was not allowed"),
    (lambda b: b["example"][4].update(earlier=[{"requests": {}}]), "earlier must be a list"),
    (lambda b: b["example"][0].update(expects="allowed"), "Is it misspelt"),
    (lambda b: b.update(example=["x"]), "under [[example]]"),
    (lambda b: b["rule"].pop(4), "no rule says what is right")])
def test_what_is_wrong_is_said_plainly(change, says):
    report = changed(change)
    assert not report.ready and says in "\n".join(report.problems)


def test_a_person_is_told_what_to_confirm():
    assert "nobody has shown" in "\n".join(changed(lambda b: b.pop("example")).confirm)
    assert "No example breaks CODE-03" in "\n".join(changed(lambda b: b["example"].pop(3)).confirm)
    assert any("only once" in c for c in check(RULES, ACTIONS).confirm)


def test_examples_do_not_change_the_rules_fingerprint():
    from vsl_signals_node import load_rules
    assert load_rules(RULES, ACTIONS).fingerprint == load_rules({**RULES, "example": []}, ACTIONS).fingerprint


@pytest.mark.parametrize("code, says", [("x = 1", "has no ACTIONS"), ("1/0", "ZeroDivisionError"), ("ACTIONS = lambda: [1]", "has no ACTIONS")])
def test_a_broken_agent_file(tmp_path, capsys, code, says):
    (tmp_path / "mine.py").write_text(code)
    shutil.copy(START / "rules.toml", tmp_path)
    assert main([str(tmp_path / "rules.toml"), str(tmp_path / "mine.py")]) == 1
    assert says in capsys.readouterr().out


def test_the_other_examples_can_be_checked_too():
    sys.path.insert(0, str(START.parent / "refund"))
    import refund_agent
    for rules in ("shop_rules.toml", "bank_rules.toml"):
        assert check(START.parent / "refund" / rules, refund_agent.actions(refund_agent.Bank())).ready


def test_a_number_with_no_lowest_value_is_pointed_out():
    report = changed(lambda b: (b["rule"].pop(1), b["example"].pop(2)))
    assert report.ready and any("no lowest" in c for c in report.confirm)
    assert not any("no lowest" in c for c in check(RULES, ACTIONS).confirm)


def test_the_example_in_the_instructions_works():
    from vsl_signals_node import Action
    text = (START.parents[1] / "AGENTS.md").read_text("utf-8")
    example = tomllib.loads(text.split("```toml")[1].split("```")[0])
    refund = Action("refund", run=print, args={"amount": "number"}, facts=lambda a, c: {}, fact_names=("customer", "paid"))
    limit = {"id": "r", "action": "refund", "say": "At most $500 a day", "add_up": "request.amount", "for_each": "caller.id",
             "within": "1 day", "never_more_than": 500}
    assert len(check({"business": "x", "rule": [limit], "people": {"approve": ["a"], "release": ["a"]}, **example}, [refund]).examples) == 1


@pytest.mark.parametrize("asked, status", [(10, "done"), (10.0, "done"), (2.5, "invalid"), ("10", "invalid"), (True, "invalid"),
                                           (float("nan"), "invalid"), (1e300, "waiting")])
def test_whole_numbers_only(tmp_path, asked, status):
    node = sys.modules["agent"].build(tmp_path)
    assert node.ask("give_discount", {"percent": asked}, caller={"id": "ana"}).status == status
    assert node.holds() == []


def test_traps_other_builders_fell_into_are_pointed_out():
    from dataclasses import replace
    part = [replace(ACTIONS[0], args={"percent": "number"})]
    assert any("like 2.5" in c for c in check(RULES, part).confirm)
    assert not any("like 2.5" in c for c in check(RULES, ACTIONS).confirm)
    assert any("only what this agent does" in c for c in check(RULES, ACTIONS).confirm)


def test_the_command_fails_while_not_ready(tmp_path, capsys):
    text = (START / "rules.toml").read_text("utf-8").replace("not_answered = []", 'not_answered = ["How much?"]')
    (tmp_path / "rules.toml").write_text(text, "utf-8")
    assert main([str(tmp_path / "rules.toml"), str(START / "agent.py")]) == 1
    assert "NOT READY" in capsys.readouterr().out
