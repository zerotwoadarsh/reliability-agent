"""Runs the real Loop end to end (validate in a worktree, then open a REAL PR). No Slack needed.
Run from the repo root:  python -m scripts.test_loop_pr
Afterwards, close the PR and delete its branch on GitHub."""
import sys

from agent.modules import loop

DIAG = {
    "category": "code_change",
    "root_cause": "The staging model renamed unique_viewers, which downstream models still use.",
    "evidence": 'column "unique_viewers" does not exist',
    "fix_steps": ["Restore the column name in stg_sessions"],
    "suspect_commit": "a1b2c3d",
}

res = loop.run(999, DIAG, open_pr=True)
print(f"status:     {res.status}")
print(f"detail:     {res.detail[:300]}")
print(f"file:       {res.filename}")
print(f"validation: {res.validation}")
print(f"warning:    {res.warning}")
print(f"PR:         {res.pr_url}")
sys.exit(0 if res.status == "pr" else 1)