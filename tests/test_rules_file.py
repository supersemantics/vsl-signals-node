import pytest
from pathlib import Path
from shop import rules, shop
from vsl_signals_node import Action, RuleProblem, load_rules

PAY = Action("refund", run=print, args={"order_id": "text", "amount": "number"}, fact_names=("order_id", "customer", "paid", "days"))


def problems(book, actions=(PAY,)):
    with pytest.raises(RuleProblem) as e:
        load_rules(book, actions)
    return " | ".join(e.value.problems)


def with_rule(**changes):
    book = rules()
    book["rule"][4] = {k: v for k, v in {**book["rule"][4], **changes}.items() if v is not None}
    return book


def test_good_rules_load():
    assert len(load_rules(rules(), [PAY]).rules) == 5


@pytest.mark.parametrize("book, says", [
    (rules(rule=[]), "risky and has no rule"),
    (rules(peeple={}), "misspelt"),
    (rules(business=None), "business is not filled in"),
    (rules(people={"approve": ["Lead"], "release": []}), "never be lifted"),
    (rules(people={"release": ["Lead"]}), "nobody is listed"),
    (rules(hold={"after_refusals": 0, "applies_to": "agent"}), "everyone starts on hold"),
    (rules(hold={"after_refusals": 1, "applies_to": "request.name"}), "applies_to must be"),
    (rules(hold={"after_refusals": 1, "applies_to": "agent", "within": "soon"}), "1 day"),
    (with_rule(id="own"), "Two rules are called own"),
    (with_rule(action="refnd"), "no action called"),
    (with_rule(require="fact.dayz <= 30"), "has no fact.dayz"),
    (with_rule(require="request.amount <= request.amount"), "compares the request with itself"),
    (with_rule(require="fact.days <= thirty"), "not a value"),
    (with_rule(require="fact.days <= 30\nx = 1"), "should look like"),
    (with_rule(require="__import__('os')"), "should look like"),
    (with_rule(otherwise="shrug"), "refuse"),
    (with_rule(never_more_than=3), "either require"),
    (with_rule(require=None), "either require"),
    (with_rule(require=None, add_up="request.amount", never_more_than="request.amount"), "fact. or caller."),
    (with_rule(require=None, add_up="request.amount", never_more_than=5, for_each="request.order_id"), "fact. or caller."),
    (with_rule(require=None, add_up="request.order_id", never_more_than=5), "not a number"),
    (with_rule(require=None, add_up="request.amount", never_more_than=-5), "more than 0"),
    (with_rule(prevents=["DC-X9"]), "not in the VSL drift catalog"),
    (with_rule(prevents=["DC-I10"]), "Paralytic Uncertainty) worse"),
])
def test_bad_rules_are_refused_in_plain_words(book, says):
    assert says in problems(book)


def test_every_problem_is_listed_at_once():
    text = problems(rules(business=None, extra=1, people={}))
    assert text.count("|") >= 3


def test_the_right_treatment_for_a_stuck_agent_is_accepted():
    load_rules(with_rule(prevents=["DC-I10"], otherwise="ask a person"), [PAY])


@pytest.mark.parametrize("name", ["shop", "bank"])
def test_the_example_files_load(name):
    folder = Path(__file__).parents[1] / "examples" / "refund"
    facts = ("order_id", "customer", "paid", "days_since_purchase")
    pay = Action("refund", run=print, args=PAY.args, fact_names=facts,
                 happened=print, happened_names=("customer", "amount"))
    see = Action("look_up_order", run=print, args={"order_id": "text"}, fact_names=facts, risky=False)
    assert load_rules(folder / f"{name}_rules.toml", [pay, see])
