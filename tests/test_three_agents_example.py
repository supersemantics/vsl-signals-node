import subprocess
import sys
from pathlib import Path


def test_the_three_agent_example():
    file = Path(__file__).parents[1] / "examples" / "three_agents" / "three_agents.py"
    done = subprocess.run([sys.executable, str(file)], capture_output=True, text=True, timeout=60)
    said = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    assert [x for x in said if x.startswith("Paid")] == [
        "Paid: $80. Customer told: ['We have refunded $80.']", "Paid: $0. Customer told: [\"We can't refund this order.\"]",
        "Paid: $0. Customer told: nothing"], done.stderr
    assert said.count("Asked by ana, passed through desk > payments > messages") == 2
