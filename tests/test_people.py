import pytest
from shop import ANA, BEN, Bank, refund, rules, shop


def held(tmp_path, **options):
    node = shop(tmp_path, **options)
    for _ in range(3):
        assert refund(node, "B1", 5).status == "refused"
    return node


def test_a_hold_outlives_restarts_other_agents_and_time(tmp_path):
    now = [1000.0]
    held(tmp_path, clock=lambda: now[0])
    now[0] += 10 * 86400
    for name in ("agent", "a-new-copy"):
        assert refund(shop(tmp_path, name=name, clock=lambda: now[0]), "A1", 10).status == "held"


def test_one_customers_hold_does_not_stop_another(tmp_path):
    assert refund(held(tmp_path), "B1", 10, BEN).status == "done"


def test_only_the_named_person_can_release(tmp_path):
    node = held(tmp_path)
    key = node.holds()[0]["key"]
    for proof in ("other-proof", "Lead", "", None):
        with pytest.raises(PermissionError):
            node.release(key, proof, why="please")
    with pytest.raises(ValueError):
        node.release(key, "lead-proof", why=" ")
    assert not node.ledger.audit().all_passed         # an open hold shows in the audit
    node.release(key, "lead-proof", why="Spoke to the customer")
    assert refund(node, "A1", 10).status == "done"
    assert refund(node, "B1", 5).status == "refused" and not node.holds()   # the count started again
    assert node.ledger.audit().all_passed


def test_refusals_stop_counting_when_the_business_says(tmp_path):
    now = [1000.0]
    node = shop(tmp_path, clock=lambda: now[0])
    for _ in range(4):
        refund(node, "B1", 5)
        now[0] += 86400 * 0.6
    assert not node.holds()


def test_another_tool_can_hold_the_agent(tmp_path):
    node = shop(tmp_path)
    node.hold("Looks odd", by="monitoring")
    assert refund(node, "A1", 1, BEN).status == "held"


def test_a_person_decides_what_is_over_the_limit(tmp_path):
    book = rules()
    book["rule"][2]["never_more_than"] = 100
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, book=book)
    out = refund(node, "A2", 200)
    assert out.status == "waiting" and bank.books() == []
    with pytest.raises(PermissionError):
        node.approve(out.call_id, "other-proof")
    assert node.approve(out.call_id, "lead-proof").status == "done"
    with pytest.raises(ValueError):
        node.approve(out.call_id, "lead-proof")
    assert len(bank.books()) == 1


def test_approval_covers_only_what_the_person_saw(tmp_path):
    book = rules()
    book["rule"][2]["never_more_than"] = 100
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, book=book)
    first, second = refund(node, "A2", 300), refund(node, "A2", 300)
    assert node.approve(first.call_id, "lead-proof").status == "done"
    assert node.approve(second.call_id, "lead-proof").status == "refused"   # 600 on a 450 order
    assert len(bank.books()) == 1


def test_a_missing_fact_goes_to_a_person_and_nobody_can_wave_it_through(tmp_path):
    down = [True]

    def facts(args, caller):
        if down[0]:
            raise ConnectionError
        from shop import look_up
        return look_up(args, caller)
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, facts=facts)
    out = refund(node, "A1", 80)
    assert out.status == "waiting"
    assert node.approve(out.call_id, "lead-proof").status == "waiting" and bank.books() == []
    down[0] = False
    assert node.approve(out.call_id, "lead-proof").status == "done"


def test_declined_is_final(tmp_path):
    node = shop(tmp_path, facts=lambda a, c: {})
    out = refund(node, "A1", 80)
    node.decline(out.call_id, "lead-proof")
    with pytest.raises(ValueError):
        node.approve(out.call_id, "lead-proof")


def test_the_caller_must_be_known(tmp_path):
    with pytest.raises(ValueError):
        refund(shop(tmp_path), "A1", 1, {})


def test_no_personal_details_in_the_permanent_record(tmp_path):
    node = shop(tmp_path)
    refund(node, "A1", 77)
    refund(node, "B1", 77)
    text = (tmp_path / "state" / "evidence.jsonl").read_text()
    assert '"ana"' not in text and "77" not in [w.strip('",:{} ') for w in text.split()] and "A1" not in text


def test_only_the_agent_that_placed_a_hold_can_have_it_released(tmp_path):
    from shop import rules
    one = shop(tmp_path)
    two = shop(tmp_path, name="two", book=rules(people={"approve": ["Someone else"], "release": ["Someone else"]}))
    for _ in range(3):
        refund(one, "B1", 5)
    key = one.holds()[0]["key"]
    with pytest.raises(PermissionError, match="agent placed this hold"):
        two.release(key, "other-proof", why="x")
    one.release(key, "lead-proof", why="ok")
