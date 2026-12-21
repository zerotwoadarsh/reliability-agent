"""Local git for reading history and validating in worktrees; PyGithub for opening PRs."""
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from github import Github, GithubException

from agent.core.config import ROOT, env


def _git(*args: str, timeout: int = 60) -> str:
    try:
        r = subprocess.run(
            ["git", "-C", str(ROOT), *args],
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},      # never hang on a credentials prompt
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"git {args[0]} timed out") from e
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout


def _git(*args: str) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout


def recent_commits(n: int = 5, path: str | None = None) -> list[dict]:
    args = ["log", f"-n{n}", "--date=iso", "--pretty=format:%h|%an|%ad|%s"]
    if path:
        args += ["--", path]
    out = _git(*args)
    commits = []
    for line in out.splitlines():
        sha, author, date, subject = line.split("|", 3)
        commits.append({"sha": sha, "author": author, "date": date, "subject": subject})
    return commits


def commit_diff(sha: str, path: str | None = None, max_chars: int = 3000) -> str:
    args = ["show", sha, "--unified=2", "--no-color"]
    if path:
        args += ["--", path]
    return _git(*args)[:max_chars]


def open_pr(branch: str, title: str, body: str, files: dict[str, str], base: str | None = None) -> str:
    """Create `branch`, commit `files` ({repo_path: content}) to it, open a PR, return its URL.
    Never merges. Fully exercised in Phase 4."""
    repo = Github(env("GITHUB_TOKEN", required=True)).get_repo(env("GITHUB_REPO", required=True))
    base = base or repo.default_branch
    repo.create_git_ref(f"refs/heads/{branch}", repo.get_branch(base).commit.sha)

    for path, content in files.items():
        try:
            existing = repo.get_contents(path, ref=branch)
            repo.update_file(path, f"{title}", content, existing.sha, branch=branch)
        except GithubException as e:
            if e.status != 404:
                raise
            repo.create_file(path, f"{title}", content, branch=branch)

    return repo.create_pull(title=title, body=body, head=branch, base=base).html_url

PIPELINE_PATHS = ("dbt_project", "airflow/dags")
_EXCLUDES = (":(exclude)*.csv", ":(exclude)dbt_project/seeds")   # seed data diffs are huge and useless


def _pathspec(paths) -> tuple:
    return ("--", *paths, *_EXCLUDES)


def recent_changes(n: int = 4, paths=PIPELINE_PATHS, diff_chars: int = 1500) -> list[dict]:
    """Recent commits touching pipeline code (newest first), each with files and a trimmed diff.
    Uncommitted working-tree changes come first, with sha 'uncommitted'."""
    changes = []

    dirty = _git("diff", "--unified=2", "--no-color", "HEAD", *_pathspec(paths))
    if dirty.strip():
        files = _git("diff", "--name-only", "HEAD", *_pathspec(paths)).splitlines()
        changes.append({
            "sha": "uncommitted", "author": "working tree", "date": "now",
            "subject": "Uncommitted changes in the working tree",
            "files": files, "diff": dirty[:diff_chars],
        })

    out = _git("log", f"-n{n}", "--date=iso", "--pretty=format:%h|%an|%ad|%s", *_pathspec(paths))
    for line in out.splitlines():
        sha, author, date, subject = line.split("|", 3)
        files = [f for f in _git("show", "--name-only", "--pretty=format:", sha, *_pathspec(paths)).splitlines() if f.strip()]
        diff = _git("show", sha, "--unified=2", "--no-color", "--pretty=format:", *_pathspec(paths))[:diff_chars]
        changes.append({"sha": sha, "author": author, "date": date, "subject": subject, "files": files, "diff": diff})
    return changes

def default_branch() -> str:
    repo = Github(env("GITHUB_TOKEN", required=True)).get_repo(env("GITHUB_REPO", required=True))
    return repo.default_branch


def base_ref(base: str) -> tuple[str, str | None]:
    """The ref a PR would be based on, plus an optional warning.
    We validate against origin/<base> because that is exactly what the PR is built on."""
    warning = None
    try:
        _git("fetch", "origin", base)
    except RuntimeError as e:
        warning = f"could not fetch origin ({e}); using the last known origin/{base}"

    ref = f"origin/{base}"
    try:
        _git("rev-parse", "--verify", ref)
    except RuntimeError:
        return "HEAD", f"origin/{base} not found locally; validated against local HEAD instead"

    try:
        ahead = int(_git("rev-list", "--count", f"{ref}..HEAD").strip())
        if ahead:
            note = f"{ahead} local commit(s) are not pushed; the PR is based on origin/{base}"
            warning = f"{warning}; {note}" if warning else note
    except RuntimeError:
        pass
    return ref, warning


@contextmanager
def worktree(ref: str):
    """Check `ref` out into a temporary directory. Your working tree is never touched."""
    path = Path(tempfile.mkdtemp(prefix="agent-wt-"))
    _git("worktree", "add", "--detach", str(path), ref)
    try:
        yield path
    finally:
        try:
            _git("worktree", "remove", "--force", str(path))
        except RuntimeError:
            shutil.rmtree(path, ignore_errors=True)
            try:
                _git("worktree", "prune")
            except RuntimeError:
                pass