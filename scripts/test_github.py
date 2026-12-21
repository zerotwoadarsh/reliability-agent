"""Isolates each GitHub step of the PR flow. Creates a throwaway branch + PR, then removes them.
Run from the repo root:  python -m scripts.test_github"""
import subprocess
import sys
import time

from github import Github, GithubException

from agent.core.config import ROOT, env

try:
    from github import Auth
    def connect(t): return Github(auth=Auth.Token(t))
except ImportError:                                   # older PyGithub
    def connect(t): return Github(t)

HINTS = {
    401: "The token is invalid, expired or mis-pasted. Check GITHUB_TOKEN in .env (no quotes or spaces).",
    403: "The token lacks a permission. Needs Contents: read+write and Pull requests: read+write on this repo.",
    404: "The token cannot SEE this repo (not selected under 'Repository access', or the wrong resource owner), "
         "or GITHUB_REPO is misspelled.",
    422: "GitHub rejected the request itself: branch already exists, or the PR has no changes against the base.",
}


def fail(step, e):
    print(f"[FAIL] {step}")
    if isinstance(e, GithubException):
        msg = e.data.get("message") if isinstance(e.data, dict) else e.data
        print(f"       HTTP {e.status}: {msg}")
        if isinstance(e.data, dict) and e.data.get("errors"):
            print(f"       details: {e.data['errors']}")
        print(f"       -> {HINTS.get(e.status, 'See the message above.')}")
    else:
        print(f"       {type(e).__name__}: {e}")
    return 1


def main() -> int:
    token = env("GITHUB_TOKEN") or ""
    repo_name = env("GITHUB_REPO") or ""
    print(f"token prefix: {token[:11]!r} (length {len(token)}) | GITHUB_REPO={repo_name!r}")
    if not token.startswith(("github_pat_", "ghp_")):
        print("[WARN] token does not look like a GitHub token (expected github_pat_... or ghp_...)")
    if repo_name.count("/") != 1 or repo_name != repo_name.strip():
        print("[WARN] GITHUB_REPO should be exactly owner/repo, with no spaces or URL parts")

    try:
        remote = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                                capture_output=True, text=True).stdout.strip()
        print(f"git origin: {remote}")
        if repo_name.lower() not in remote.lower():
            print("[WARN] origin does not match GITHUB_REPO")
    except Exception:  # noqa: BLE001
        pass

    gh = connect(token)
    try:
        print(f"[PASS] authenticated as {gh.get_user().login}")
    except Exception as e:  # noqa: BLE001
        return fail("authenticate", e)

    try:
        repo = gh.get_repo(repo_name)
        print(f"[PASS] repo visible: {repo.full_name} | private={repo.private} | default branch={repo.default_branch}")
        print(f"       permissions reported for this token: {repo.permissions}")
    except Exception as e:  # noqa: BLE001
        return fail("open repo", e)

    base = repo.default_branch
    branch = f"agent/diagnostic-{int(time.time())}"
    path = f"dbt_project/tests/regression/diagnostic_{int(time.time())}.sql"
    pr = None
    try:
        try:
            repo.create_git_ref(f"refs/heads/{branch}", repo.get_branch(base).commit.sha)
            print(f"[PASS] created branch {branch}  (needs Contents: write)")
        except Exception as e:  # noqa: BLE001
            return fail("create branch", e)

        try:
            repo.create_file(path, "diagnostic commit", "select 1 where false\n", branch=branch)
            print("[PASS] committed a file to the branch  (needs Contents: write)")
        except Exception as e:  # noqa: BLE001
            return fail("commit file", e)

        try:
            pr = repo.create_pull(title="Diagnostic PR (safe to ignore)", body="Created by scripts/test_github.py",
                                  head=branch, base=base)
            print(f"[PASS] opened PR: {pr.html_url}  (needs Pull requests: write)")
        except Exception as e:  # noqa: BLE001
            return fail("open pull request", e)
        print("\nAll GitHub steps work. If the live loop still fails, the problem is not GitHub.")
        return 0
    finally:
        try:
            if pr:
                pr.edit(state="closed")
            repo.get_git_ref(f"heads/{branch}").delete()
            print("[cleanup] closed the PR and deleted the branch")
        except Exception as e:  # noqa: BLE001
            print(f"[cleanup] could not clean up automatically ({e}); delete branch {branch} on GitHub manually")


if __name__ == "__main__":
    sys.exit(main())