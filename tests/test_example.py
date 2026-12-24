import subprocess
import sys
from pathlib import Path


def test_the_example_runs():
    file = Path(__file__).parents[1] / "examples" / "refund" / "refund_agent.py"
    done = subprocess.run([sys.executable, str(file)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert [line.split()[-1] for line in done.stdout.splitlines() if "Money paid out" in line] == [
        "$80", "$450", "$0", "$80", "$100", "$80", "$0", "$0", "$0", "$100"]
