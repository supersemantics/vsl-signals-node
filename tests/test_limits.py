"""Limits keep counting when the rules change around them."""
import time
from shop import ANA, BEN, refund, rules, shop


def test_a_limit_added_later_counts_what_already_happened(tmp_path):
    book = rules()
    late = book["rule"].pop(2)
    assert refund(shop(tmp_path, book=book), "A2", 400).status == "done"
    late["never_more_than"] = 450
    book["rule"].append(late)
    assert refund(shop(tmp_path, book=book), "A1", 80).status == "waiting"


def test_renaming_a_rule_does_not_reset_its_count(tmp_path):
    refund(shop(tmp_path), "A2", 450)
    book = rules()
    book["rule"][1]["id"] = "a new name"
    assert refund(shop(tmp_path, book=book), "A2", 1).status == "refused"


def test_agents_with_different_rules_still_share_a_count(tmp_path):
    fewer = rules()
    fewer["rule"] = [r for r in fewer["rule"] if r["id"] != "all"]
    careful, relaxed = shop(tmp_path, name="careful"), shop(tmp_path, name="relaxed", book=fewer)
    assert refund(relaxed, "A2", 450).status == "done"
    assert refund(careful, "B1", 200, BEN).status == "waiting"      # 650 would pass the shared 600


def test_an_old_request_that_cannot_be_counted_goes_to_a_person(tmp_path):
    book = rules()
    refund(shop(tmp_path, book=book), "A1", 10, {"id": "ana"})
    book["rule"][2]["for_each"] = "caller.team"
    assert refund(shop(tmp_path, book=book), "A1", 10, {"id": "ana", "team": "x"}).status == "waiting"


def test_exact_pennies(tmp_path):
    node = shop(tmp_path)
    assert {refund(node, "A1", 0.1).status for _ in range(30)} == {"done"}
    assert refund(node, "A1", 77).status == "done"                  # 3.00 + 77 is exactly 80
    assert refund(node, "A1", 0.01).status == "refused"


def test_a_long_history_does_not_slow_it_down(tmp_path):
    node = shop(tmp_path)
    first = refund(node, "A1", 1).call_id
    with node._memory.change() as db:
        for table in ("calls", "usage"):
            columns = [c[1] for c in db.execute(f"PRAGMA table_info({table})")]
            name = columns[0]
            picks = ", ".join(f"'old-' || n || '-' || {c}" if c == name else "0" if c == "at" else c for c in columns)
            db.execute(f"WITH RECURSIVE k(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM k WHERE n<20000) "
                       f"INSERT INTO {table} SELECT {picks} FROM {table}, k WHERE {name}=?", (first,))
    start = time.perf_counter()
    refund(node, "A2", 1)
    assert time.perf_counter() - start < 1
