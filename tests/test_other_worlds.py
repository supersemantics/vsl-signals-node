"""Nothing in the engine knows about refunds."""
from vsl_signals_node import Action, Node

PEOPLE = {"approve": ["Pilot"], "release": ["Pilot"]}
BY = {"id": "ops"}


def node(tmp_path, action, rule_list, hold=None):
    return Node("n", actions=[action], state=tmp_path, durable=False, who_is=lambda p: p,
                rules={"business": "B", "people": PEOPLE, "rule": rule_list,
                       "hold": hold or {"after_refusals": 9, "applies_to": "agent"}})


def test_a_drone(tmp_path):
    flown = []
    fly = Action("fly", run=lambda c: flown.append(c.args), args={"height": "number", "zone": "text"},
                 facts=lambda a, c: {"battery": 60, "allowed_zones": ["farm", "river"]}, fact_names=("battery", "allowed_zones"))
    n = node(tmp_path, fly, [
        {"id": "h", "action": "fly", "say": "Below 120 m", "require": "request.height <= 120"},
        {"id": "z", "action": "fly", "say": "Allowed zones", "require": "request.zone in fact.allowed_zones"},
        {"id": "b", "action": "fly", "say": "Enough battery", "require": "fact.battery >= 30"}])
    results = [n.ask("fly", {"height": h, "zone": z}, caller=BY).status
               for h, z in [(100, "farm"), (121, "farm"), (100, "airport")]]
    assert results == ["done", "refused", "refused"] and len(flown) == 1


def test_a_firewall(tmp_path):
    now = [0.0]
    change = Action("open_port", run=lambda c: None, args={"port": "number", "to_internet": "yes/no"})
    n = Node("n", actions=[change], state=tmp_path, durable=False, who_is=lambda p: p, clock=lambda: now[0],
             rules={"business": "B", "people": PEOPLE, "hold": {"after_refusals": 9, "applies_to": "agent"}, "rule": [
                 {"id": "p", "action": "open_port", "say": "Web ports only", "require": "request.port in [80, 443]"},
                 {"id": "i", "action": "open_port", "say": "Internet needs a person",
                  "require": "request.to_internet == false", "otherwise": "ask a person"},
                 {"id": "n", "action": "open_port", "say": "Two an hour", "add_up": "times",
                  "never_more_than": 2, "within": "1 hour"}]})

    def ask(port, out=False):
        return n.ask("open_port", {"port": port, "to_internet": out}, caller=BY).status
    assert [ask(22), ask(443, True), ask(443), ask(80), ask(80)] == ["refused", "waiting", "done", "done", "refused"]
    now[0] += 3601
    assert ask(80) == "done"
