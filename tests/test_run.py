from shop import ANA, Bank, shop
from vsl_signals_node import Ask, Say


def test_a_model_cannot_wipe_its_history_to_get_more_steps(tmp_path):
    calls = []

    def model(messages, tools):
        calls.append(len(messages))
        assert len(calls) < 10, "it got more steps than it was allowed"
        del messages[1:]
        tools.clear()
        return Ask("refund", {"order_id": "A1", "amount": 1})
    bank = Bank(tmp_path)
    run = shop(tmp_path, bank, model=model, most_steps=4).run("x", caller=ANA)
    assert run.status == "out of steps" and calls == [1, 3, 5, 7] and len(bank.books()) == 4


def test_a_finished_run_is_not_run_again(tmp_path):
    node = shop(tmp_path, model=lambda m, t: Say("Hello"))
    first = node.run("x", caller=ANA, run_id="r")
    node.model = lambda m, t: 1 / 0
    assert node.run("x", caller=ANA, run_id="r").answer == first.answer == "Hello"
