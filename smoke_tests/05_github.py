"""Bonus smoke test: GitHub token can reach the repo."""
import os, sys
from dotenv import load_dotenv
from github import Github

load_dotenv()
try:
    repo = Github(os.environ["GITHUB_TOKEN"]).get_repo(os.environ["GITHUB_REPO"])
    print("[PASS] repo:", repo.full_name, "| private:", repo.private)
except Exception as e:
    print("[FAIL]", e); sys.exit(1)
