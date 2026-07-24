"""swaig-test harness for Pathfinder.

Pre-stores the pharmacy fixture goal under job TEST-JOB-001 so swaig-test can
exercise the full per-call path offline:

    swaig-test tests/swaig_agent.py --dump-swml --raw \
        --query-params '{"job_id":"TEST-JOB-001"}'

Run ./test_flow.sh for the assertion suite.
"""

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from agent import PathfinderAgent  # noqa: E402

_GOAL = json.loads(
    (Path(__file__).parent / "fixtures" / "goal_pharmacy.json").read_text()
)

agent = PathfinderAgent()
agent.store_goal("TEST-JOB-001", _GOAL)

if __name__ == "__main__":
    agent.serve()
