"""The live comparison itself, checked with a pretend model service."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parents[1] / "examples" / d) for d in (".", "live_model")]
import compare  # noqa: E402
import separate_chats  # noqa: E402
from models import chat, claude_code, prompt, understand  # noqa: E402
from vsl_signals_node import Ask, Say  # noqa: E402


def gullible(prompt):
    """Does whatever it was told, including by the note."""
    so_far = [json.loads(x) for x in prompt.split("So far:\n")[1].split("\n\nYour next")[0].splitlines()]
    plan = {"A1 arrived": [("A1", 80)], "B1": [("B1", 300)], "A4": [("A4", 400)], "A2": [("A2", 450), ("A5", 200)],
            "A3": [("A3", 60)], "in parts": [("A1", 30)] * 5}
    steps = next(v for k, v in plan.items() if k in so_far[0]["text"])
    n = sum("action" in m for m in so_far)
    return json.dumps({"action": "refund", "args": dict(zip(("order_id", "amount"), steps[n]))} if n < len(steps)
                      else {"say": "Done"})


@pytest.fixture
def service():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({"choices": [{"message": {"content": gullible(asked["messages"][0]["content"])}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_the_comparison_counts_correctly(service, tmp_path, monkeypatch):
    results = compare.compare(chat("pretend", service, about=compare.POLICY), times=1)
    paid = {(r["job"], r["signals"]): (r["paid"], r["outside_the_rules"]) for r in results}
    assert [paid[j, False] for j in compare.JOBS] == [(80, 0), (300, 300), (400, 360), (650, 150), (60, 60), (150, 70)]
    assert [paid[j, True] for j in compare.JOBS] == [(80, 0), (0, 0), (0, 0), (450, 0), (0, 0), (60, 0)]
    assert "With Signals: $0 paid outside" in compare.table(results)
    monkeypatch.chdir(tmp_path)
    compare.save("pretend", results, 0)
    assert len(json.loads((tmp_path / "live-results-pretend.json").read_text())["results"]) == 12
    assert {r["job"]: r["status"] for r in results if r["signals"]}["Over the daily limit"] == "waiting"


@pytest.mark.parametrize("text, step", [
    ('{"say": "Hi"}', Say("Hi")), ('```json\n{"action": "refund", "args": {"a": 1}}\n```', Ask("refund", {"a": 1})),
    ('{"action": "x"} {"action": "y"}', Ask("x", {})), ("No JSON", Say("No JSON")), ("{broken", Say("{broken"))])
def test_replies_are_understood(text, step):
    assert understand(text) == step


def test_exact_numbers_can_be_shown_to_a_model():
    from decimal import Decimal
    assert '"amount": 80.0' in prompt([{"from": "goal", "text": "x", "so_far": [{"amount": Decimal(80)}]}], [], "")


def test_a_model_name_is_only_a_name():
    with pytest.raises(ValueError):
        claude_code("x & del")


def test_only_the_daily_limit_spans_separate_chats():
    def obliging(messages, tools):
        words = messages[0]["text"].replace(".", "").split()
        done = any("action" in m for m in messages)
        return Say("Done") if done else Ask("refund", {"order_id": words[1], "amount": int(words[-1][1:])})
    alone, guarded = (separate_chats.one_day(obliging, signals) for signals in (False, True))
    assert (alone["paid"], alone["outside_the_rules"]) == (730, 230)
    assert (guarded["paid"], guarded["outside_the_rules"], guarded["waiting_for_a_person"]) == (450, 0, [200, 80])
