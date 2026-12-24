"""Real crashes: a separate process is killed in the middle of paying."""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from shop import Bank, refund, shop
from vsl_signals_node import CannotStart, DidNotHappen

HERE = Path(__file__).parent


def child(folder, code):
    return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[2])\n"
                           "from shop import *\nfolder = sys.argv[1]\n" + code, str(folder), str(HERE)],
                          capture_output=True, text=True, timeout=100)


@pytest.mark.parametrize("when, already_paid", [("before", 0), ("after", 1)])
def test_killed_while_paying_then_restarted(tmp_path, when, already_paid):
    done = child(tmp_path, f"refund(shop(folder, Bank(folder, crash={when!r})), 'A1', 80)")
    assert done.returncode == 9, done.stderr
    bank = Bank(tmp_path)
    assert len(bank.books()) == already_paid
    node = shop(tmp_path, bank)
    assert refund(node, "A1", 80).status == "refused"       # the money is still set aside
    assert [o.status for o in node.resume()] == ["done"]
    assert len(bank.books()) == 1                           # paid once, never twice
    assert node.resume() == [] and len(bank.books()) == 1


def test_a_bank_that_might_pay_twice_is_never_retried(tmp_path):
    assert child(tmp_path, "refund(shop(folder, Bank(folder, once=False, crash='after'), safe=False), 'A1', 80)").returncode == 9
    bank = Bank(tmp_path, once=False)
    node = shop(tmp_path, bank, safe=False)
    assert [o.status for o in node.resume()] == ["unsure"]
    assert len(bank.books()) == 1
    call = node.waiting()[0]["call_id"]
    with pytest.raises(PermissionError):
        node.settle(call, "other-proof", happened=False)
    node.settle(call, "lead-proof", happened=True)
    assert refund(node, "A1", 1).status == "refused"


def test_no_answer_keeps_the_money_set_aside(tmp_path):
    node = shop(tmp_path, Bank(tmp_path, crash="error"))
    assert refund(node, "A1", 80).status == "unsure"
    assert refund(node, "A1", 1).status == "refused"


def test_certain_failure_gives_the_limit_back(tmp_path):
    bank = Bank(tmp_path)
    real, bank.pay = bank.pay, lambda call: (_ for _ in ()).throw(DidNotHappen("card closed"))
    assert refund(shop(tmp_path, bank), "A1", 80).status == "failed"
    bank.pay = real
    assert refund(shop(tmp_path, bank), "A1", 80).status == "done"


def test_a_run_carries_on_where_it_stopped(tmp_path):
    model = ("lambda messages, tools: Ask('refund', {'order_id': 'A1', 'amount': 50}) "
             "if len(messages) == 1 else Say('Refunded')")
    code = f"from vsl_signals_node import Ask, Say\nmodel = {model}\n"
    done = child(tmp_path, code + "shop(folder, Bank(folder, crash='after'), model=model).run('x', caller=ANA, run_id='r1')")
    assert done.returncode == 9, done.stderr
    scope = {}
    exec(code, scope)
    bank = Bank(tmp_path)
    node = shop(tmp_path, bank, model=scope["model"])
    node.resume()
    run = node.run("x", caller={"id": "ana"}, run_id="r1")
    assert (run.status, run.answer, len(bank.books())) == ("finished", "Refunded", 1)


def test_many_agents_racing_never_pass_the_shared_limit(tmp_path):
    shop(tmp_path)
    code = ("import sys\nn = shop(folder, name='agent-' + sys.argv[0] + str(__import__('os').getpid()))\n"
            "for i in range(15):\n    refund(n, 'A2', 20)\n    refund(n, 'B1', 20, BEN)\n")
    with ThreadPoolExecutor(6) as pool:
        for done in pool.map(lambda _: child(tmp_path, code), range(6)):
            assert done.returncode == 0, done.stderr
    assert sum(b[2] for b in Bank(tmp_path).books()) == 600     # used in full, never passed
    assert shop(tmp_path).ledger.verify_integrity()


def test_asking_twice_with_one_id_pays_once(tmp_path):
    bank = Bank(tmp_path, once=False)
    node = shop(tmp_path, bank)
    with ThreadPoolExecutor(8) as pool:
        got = {o.status for o in pool.map(lambda _: refund(node, "A1", 10, call_id="same"), range(8))}
    assert len(bank.books()) == 1 and got <= {"done", "started"}
    with pytest.raises(ValueError):
        refund(node, "A1", 11, call_id="same")


@pytest.mark.parametrize("damage", ["memory gone", "evidence gone", "evidence edited"])
def test_it_will_not_start_with_a_damaged_past(tmp_path, damage):
    refund(shop(tmp_path), "A1", 80)
    memory, evidence = tmp_path / "state" / "memory.db", tmp_path / "state" / "evidence.jsonl"
    if damage == "memory gone":
        memory.unlink()
    elif damage == "evidence gone":
        evidence.unlink()
    else:
        before = evidence.read_text()
        evidence.write_text(before.replace('"ran"', '"nope"'))
        assert evidence.read_text() != before
    with pytest.raises(CannotStart):
        shop(tmp_path)
