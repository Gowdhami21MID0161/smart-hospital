"""Run the agent evaluation datasets as part of pytest (rules mode must be 100%)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_agent_evaluation_passes_all_suites():
    r = subprocess.run([sys.executable, str(ROOT / "agents" / "evaluation" / "run_eval.py"), "--min-pass-rate", "1.0"],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
