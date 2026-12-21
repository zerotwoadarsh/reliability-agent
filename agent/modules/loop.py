"""The Loop: a confirmed fix becomes a validated regression-test PR.

LLM picks a template and its parameters -> Python validates and renders the SQL ->
dbt parse + dbt test run in a throwaway worktree of origin/<base> -> only then is a PR opened.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from agent.core import git_tools, llm, memory, slack_tools, warehouse

IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
TEMPLATES = ("column_exists", "no_duplicate_rows", "null_share_below", "no_test_needed")
REGRESSION_SUBDIR = "tests/regression"          # inside dbt_project/
DBT_TIMEOUT = 180

SPEC_SCHEMA = {
    "type": "object",
    "properties": {
        "template": {"type": "string", "enum": list(TEMPLATES)},
        "model": {"type": ["string", "null"]},
        "columns": {"type": "array", "items": {"type": "string"}},
        "max_null_share": {"type": ["number", "null"]},
        "rationale": {"type": "string"},
        "pr_title": {"type": "string"},
    },
    "required": ["template", "model", "columns", "max_null_share", "rationale", "pr_title"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You design ONE regression test for a dbt project after a pipeline incident was fixed. The test must catch this kind of failure earlier or at its source next time. You choose from fixed templates; you never write SQL.

Templates:
- column_exists: fails if a column is missing from a model. Use it when a column was renamed or removed. columns must contain exactly the one column.
- no_duplicate_rows: fails if the given key columns are not unique in a model. Use it for duplicate-row incidents (1 to 4 key columns).
- null_share_below: fails if more than max_null_share of a column's rows are NULL (0.0 to 1.0). Use it for unexpected NULLs. columns must contain exactly one column.
- no_test_needed: use it when a code test cannot prevent the incident (upstream timing, credentials, infrastructure), or when an existing test already covers it.

Rules:
1. Use only models and columns from the MODEL CATALOG. Never invent names.
2. For a renamed or removed column, put the test on the model that DEFINES the column (the earliest staging model), not on a downstream model that merely uses it.
3. Check EXISTING TESTS. If one already covers the failure, choose no_test_needed and say which test.
4. rationale: one or two plain sentences on what this test guards against. No code.
5. pr_title: at most 70 characters, imperative mood, no incident numbers.
6. If you do not need model, columns or max_null_share, use null, an empty list, or null."""


@dataclass
class Result:
    status: str                      # pr | ready | covered | skipped | failed
    detail: str
    spec: dict | None = None
    filename: str | None = None
    sql: str | None = None
    pr_url: str | None = None
    validation: str | None = None
    warning: str | None = None
    title: str | None = None


# ---------- project introspection ----------
def model_names(project: Path) -> list[str]:
    return sorted(p.stem for p in (project / "models").rglob("*.sql"))


def catalog(models: list[str]) -> dict[str, list[str]]:
    """{model: [columns]} from the live warehouse (read-only role)."""
    if not models:
        return {}
    marks = ",".join(["%s"] * len(models))
    rows = warehouse.query(
        "select table_name, column_name from information_schema.columns "
        f"where table_schema = 'public' and table_name in ({marks}) "
        "order by table_name, ordinal_position",
        tuple(models),
    )
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["table_name"], []).append(r["column_name"])
    return out


def existing_tests(project: Path) -> dict[tuple[str, str], list[str]]:
    """{(model, column): [generic test names]} read from the schema.yml files."""
    found: dict[tuple[str, str], list[str]] = {}
    for f in (project / "models").rglob("*.yml"):
        doc = yaml.safe_load(f.read_text()) or {}
        for m in doc.get("models") or []:
            for col in m.get("columns") or []:
                for t in col.get("data_tests") or col.get("tests") or []:
                    name = t if isinstance(t, str) else next(iter(t))
                    found.setdefault((m["name"], col["name"]), []).append(name)
    return found


def singular_tests(project: Path) -> list[str]:
    return sorted(p.stem for p in (project / "tests").rglob("*.sql"))


# ---------- proposal ----------
def propose(diag: dict, cat: dict, existing: dict, singular: list[str]) -> dict:
    catalog_txt = "\n".join(f"- {m}: {', '.join(cols)}" for m, cols in cat.items())
    existing_txt = "\n".join(f"- {m}.{c}: {', '.join(t)}" for (m, c), t in sorted(existing.items())) or "(none)"
    user = (
        f"INCIDENT\nCategory: {diag.get('category')}\nRoot cause: {diag.get('root_cause')}\n"
        f"Evidence: {diag.get('evidence')}\nFix steps: {'; '.join(diag.get('fix_steps') or [])}\n\n"
        f"MODEL CATALOG\n{catalog_txt}\n\n"
        f"EXISTING TESTS (model.column: tests)\n{existing_txt}\n"
        f"Other singular tests: {', '.join(singular) or '(none)'}"
    )
    spec = llm.structured(SYSTEM_PROMPT, user, "regression_spec", SPEC_SCHEMA)
    spec["model"] = (spec["model"] or "").strip().lower() or None
    spec["columns"] = [c.strip().lower() for c in spec["columns"]]
    return spec


_MISSING_COL = re.compile(r'column "?([a-z_][a-z0-9_]*)"? does not exist', re.I)

def defining_model(col: str, project: Path) -> str | None:
    """The staging model whose SQL defines/selects the column. Read from source, so it is stable
    even while the warehouse still holds a half-broken build."""
    pat = re.compile(rf"\b{re.escape(col)}\b")
    for f in sorted((project / "models" / "staging").rglob("*.sql")):
        if pat.search(f.read_text()):
            return f.stem
    return None


def _owner(col: str, cat: dict, project: Path | None) -> str | None:
    owner = defining_model(col, project) if project else None
    if owner:
        return owner
    owners = sorted((n for n, cols in cat.items() if col in cols), key=lambda n: (not n.startswith("stg_"), n))
    return owners[0] if owners else None

def fallback_spec(diag: dict, cat: dict, project: Path | None = None) -> dict | None:
    """Deterministic, pre-verified test for the renamed/missing-column scenario."""
    if diag.get("category") != "code_change":
        return None
    m = _MISSING_COL.search(diag.get("evidence") or "") or _MISSING_COL.search(diag.get("root_cause") or "")
    if not m:
        return None
    col = m.group(1).lower()
    owner = _owner(col, cat, project)
    if not owner:
        return None
    return {
        "template": "column_exists", "model": owner, "columns": [col], "max_null_share": None,
        "rationale": f"A rename or removal of `{col}` in `{owner}` broke downstream models. "
                     "This test fails at the source next time.",
        "pr_title": f"Add column contract test for {owner}.{col}",
    }


def retarget(spec: dict, cat: dict, project: Path | None = None) -> dict:
    """A column test belongs on the model that DEFINES the column, not on a downstream mart."""
    if spec.get("template") != "column_exists" or not spec.get("columns"):
        return spec
    col = spec["columns"][0]
    owner = _owner(col, cat, project)
    if owner and owner != spec.get("model"):
        return {
            **spec, "model": owner,
            "rationale": f"A rename or removal of `{col}` in `{owner}` broke downstream models. "
                         "This test fails at the source next time.",
            "pr_title": f"Add column contract test for {owner}.{col}",
        }
    return spec

# ---------- validation of the proposal ----------
def check_spec(spec: dict, cat: dict) -> str | None:
    """Returns an error message, or None if the spec is safe to render. Normalises max_null_share."""
    t, m, cols = spec.get("template"), spec.get("model"), spec.get("columns") or []
    if t not in TEMPLATES or t == "no_test_needed":
        return f"unsupported template {t!r}"
    if not m or not IDENT.match(m) or m not in cat:
        return f"unknown model {m!r}"
    if not cols or any(not IDENT.match(c) or c not in cat[m] for c in cols):
        return f"unknown column(s) {cols} for model {m}"
    if t == "column_exists" and len(cols) != 1:
        return "column_exists needs exactly one column"
    if t == "no_duplicate_rows" and not 1 <= len(cols) <= 4:
        return "no_duplicate_rows needs 1 to 4 key columns"
    if t == "null_share_below":
        if len(cols) != 1:
            return "null_share_below needs exactly one column"
        share = spec.get("max_null_share")
        share = 0.01 if share is None else share
        if not 0 <= share <= 1:
            return f"max_null_share {share} is outside 0..1"
        spec["max_null_share"] = float(share)
    return None


def file_name(spec: dict) -> str:
    t, m, cols = spec["template"], spec["model"], spec["columns"]
    if t == "column_exists":
        return f"assert_{m}_has_{cols[0]}.sql"
    if t == "no_duplicate_rows":
        return f"assert_{m}_unique_on_{'_'.join(cols)}.sql"
    return f"assert_{m}_{cols[0]}_null_share_below_{round(spec['max_null_share'] * 100)}pct.sql"


def covered_by(spec: dict, existing: dict, project: Path, filename: str) -> str | None:
    m, cols, t = spec["model"], spec["columns"], spec["template"]
    if (project / REGRESSION_SUBDIR / filename).exists():
        return f"the regression test `{filename}` already exists"
    have = lambda c: existing.get((m, c), [])      # noqa: E731
    if t == "column_exists" and m.startswith("stg_") and have(cols[0]):
        names = ", ".join(f"{x}_{m}_{cols[0]}" for x in have(cols[0]))
        return f"`{m}.{cols[0]}` is already tested (`{names}`), and that test fails if the column goes missing"
    if t == "no_duplicate_rows" and len(cols) == 1 and "unique" in have(cols[0]):
        return f"`unique_{m}_{cols[0]}` already guards this"
    if t == "null_share_below" and "not_null" in have(cols[0]):
        return f"`not_null_{m}_{cols[0]}` already guards this"
    return None


# ---------- rendering (the only place SQL is produced) ----------
def _comment(text: str, n: int = 200) -> str:
    t = re.sub(r"[{}%]", " ", text or "")           # nothing Jinja can interpret
    return re.sub(r"\s+", " ", t).strip()[:n]


def render(spec: dict, incident_id: int) -> str:
    t, m, cols = spec["template"], spec["model"], spec["columns"]
    ref = "{{ ref('" + m + "') }}"
    head = (f"-- Regression test generated by the Reliability Agent after incident #{incident_id}.\n"
            f"-- {_comment(spec['rationale'])}\n")

    if t == "column_exists":
        c = cols[0]
        set_rel = "{% set rel = ref('" + m + "') %}"
        return head + (
            f"{set_rel}\n"
            f"select '{c}' as missing_column\n"
            "where not exists (\n"
            "    select 1\n"
            "    from information_schema.columns\n"
            "    where table_schema = '{{ rel.schema }}'\n"
            "      and table_name = '{{ rel.identifier }}'\n"
            f"      and column_name = '{c}'\n"
            ")\n"
        )
    if t == "no_duplicate_rows":
        keys = ", ".join(cols)
        return head + f"select {keys}, count(*) as n\nfrom {ref}\ngroup by {keys}\nhaving count(*) > 1\n"

    c, share = cols[0], spec["max_null_share"]
    return head + (
        "select\n"
        "    count(*) as total_rows,\n"
        f"    sum(case when {c} is null then 1 else 0 end) as null_rows\n"
        f"from {ref}\n"
        "having count(*) > 0\n"
        f"   and sum(case when {c} is null then 1 else 0 end) * 1.0 / count(*) > {share}\n"
    )


# ---------- dbt validation ----------
def _dbt(args: list[str], project: Path, scratch: Path) -> tuple[int, str]:
    exe = Path(sys.executable).parent / "dbt"
    exe = str(exe) if exe.exists() else (shutil.which("dbt") or "dbt")
    cmd = [exe, "--no-use-colors", *args,
           "--project-dir", str(project), "--profiles-dir", str(project),
           "--target-path", str(scratch / "target"), "--log-path", str(scratch / "logs")]
    r = subprocess.run(
        cmd, capture_output=True, text=True, timeout=DBT_TIMEOUT,
        env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "False"},
    )
    return r.returncode, (r.stdout + r.stderr)


def _tail(text: str, n: int = 12) -> str:
    return "\n".join([ln for ln in text.splitlines() if ln.strip()][-n:])


def validate(project: Path, scratch: Path, test_name: str) -> tuple[bool, str]:
    rc, out = _dbt(["parse"], project, scratch)
    if rc != 0:
        return False, f"`dbt parse` failed:\n{_tail(out)}"
    rc, out = _dbt(["test", "--select", test_name], project, scratch)
    if rc != 0 or "PASS=1" not in out:        # PASS=1 also catches a silent "selected nothing"
        return False, f"`dbt test` did not pass:\n{_tail(out)}"
    return True, "`dbt parse` ✅ · `dbt test` ✅ (1 passed against the current warehouse data)"


def attempt(spec: dict, incident_id: int, project: Path, cat: dict, existing: dict, scratch: Path) -> Result:
    if spec.get("template") == "no_test_needed":
        return Result("skipped", spec.get("rationale", "No code test would have prevented this."), spec=spec)
    err = check_spec(spec, cat)
    m, cols = spec.get("model"), spec.get("columns") or []
    if spec.get("template") == "column_exists" and m in cat and cols and cols[0] not in cat[m] and m.startswith("stg_"):
        return Result(
            "failed",
            f"`{m}` in the warehouse does not currently have `{cols[0]}`, so the test cannot be validated yet. "
            "Merge the fix, re-run the pipeline until it is green, then click Fix worked again.",
            spec=spec,
        )
    if err:
        return Result("failed", f"Invalid test proposal: {err}", spec=spec)

    filename = file_name(spec)
    reason = covered_by(spec, existing, project, filename)
    if reason:
        return Result("covered", reason, spec=spec)

    sql = render(spec, incident_id)
    path = project / REGRESSION_SUBDIR / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sql)
    ok, detail = validate(project, scratch, path.stem)
    if not ok:
        path.unlink(missing_ok=True)
        return Result("failed", detail, spec=spec, filename=filename, sql=sql)
    return Result("ready", spec["rationale"], spec=spec, filename=filename, sql=sql,
                  validation=detail, title=spec["pr_title"])


# ---------- the loop ----------
def _pr_body(incident_id: int, diag: dict, res: Result) -> str:
    return (
        f"## Regression test for incident #{incident_id}\n\n"
        f"**What failed:** {diag.get('root_cause', 'n/a')}\n\n"
        f"**Evidence:** `{(diag.get('evidence') or 'n/a')[:200]}`\n\n"
        f"**What this test guards against:** {res.detail}\n\n"
        f"**Test added:** `dbt_project/{REGRESSION_SUBDIR}/{res.filename}`\n\n"
        f"**Validated before opening this PR:** {res.validation}\n\n"
        "---\n"
        "_Opened automatically by the Reliability Agent after an engineer confirmed the fix in Slack. "
        "Please review before merging. The agent never merges or deploys._"
    )


def run(incident_id: int, diag: dict, open_pr: bool = True) -> Result:
    base = git_tools.default_branch()
    ref, warning = git_tools.base_ref(base)

    with git_tools.worktree(ref) as wt, tempfile.TemporaryDirectory() as scratch_dir:
        project, scratch = wt / "dbt_project", Path(scratch_dir)
        models = model_names(project)
        if not models:
            return Result("failed", f"No dbt models found at `{ref}`. Push your project to GitHub first.", warning=warning)

        cat = catalog(models)
        existing = existing_tests(project)
        specs = []
        try:
            specs.append(retarget(propose(diag, cat, existing, singular_tests(project)), cat, project))   # changed
        except Exception as e:  # noqa: BLE001
            print(f"[loop] LLM proposal failed: {type(e).__name__}: {e}")
        fb = fallback_spec(diag, cat, project)                                                              # changed
        if fb:
            specs.append(fb)
        if not specs:
            return Result("failed", "Could not propose a test (LLM unavailable and no deterministic fallback).", warning=warning)

        results = []
        for spec in specs:
            res = attempt(spec, incident_id, project, cat, existing, scratch)
            results.append(res)
            if res.status in ("ready", "covered"):
                break
        res = results[-1]
        res.warning = warning

    if res.status == "ready" and open_pr:
        title = re.sub(r"\s+", " ", f"{res.title} (incident #{incident_id})").strip()[:100]
        branch = f"agent/regression-inc{incident_id}-{datetime.now():%Y%m%d%H%M%S}"
        res.pr_url = git_tools.open_pr(
            branch=branch, title=title, body=_pr_body(incident_id, diag, res),
            files={f"dbt_project/{REGRESSION_SUBDIR}/{res.filename}": res.sql}, base=base,
        )
        res.title, res.status = title, "pr"
    return res


# ---------- Slack ----------
def result_text(res: Result) -> str:
    warn = f"\n⚠️ _{res.warning}_" if res.warning else ""
    if res.status == "pr":
        title = re.sub(r"[<>|]", "", res.title or "Regression test")
        return (f"✅ Feedback recorded. 🧪 *Regression test PR opened:* <{res.pr_url}|{title}>\n"
                f"• *Test:* `{res.filename}`\n• *Guards against:* {res.detail}\n• *Validated:* {res.validation}\n"
                "_Review and merge it yourself. The agent never merges._" + warn)
    if res.status == "covered":
        return f"✅ Feedback recorded. No new test needed: {res.detail}." + warn
    if res.status == "skipped":
        return f"✅ Feedback recorded. No regression test added: {res.detail}" + warn
    return (f"✅ Feedback recorded. ⚠️ I could not produce a validated regression test, so no PR was opened.\n"
            f"```{res.detail[:1200]}```\n_Click *Fix worked* again to retry._" + warn)


def handle_fix_worked(incident_id: int, channel: str, thread_ts: str) -> None:
    """Runs in a background thread (see app.py)."""
    if not memory.claim_loop(incident_id):
        inc = memory.get_incident(incident_id) or {}
        link = f" {inc['pr_url']}" if inc.get("pr_url") else ""
        slack_tools.post(
            channel,
            f"Incident #{incident_id}: regression test is already `{inc.get('loop_status') or 'in progress'}`.{link}",
            thread_ts=thread_ts,
        )
        return

    msg = slack_tools.post(channel, "✅ Feedback recorded. 🛠️ Drafting and validating a regression test…", thread_ts=thread_ts)
    try:
        inc = memory.get_incident(incident_id) or {}
        diag = json.loads(inc["diagnosis"]) if inc.get("diagnosis") else None
        res = run(incident_id, diag) if diag else Result("skipped", "this incident has no stored diagnosis.")
    except Exception as e:  # noqa: BLE001
        print(f"[loop] failed for incident #{incident_id}: {type(e).__name__}: {e}")
        res = Result("failed", f"{type(e).__name__}: {e}")

    memory.update_incident(incident_id, loop_status=res.status, pr_url=res.pr_url)
    slack_tools.update(msg["channel"], msg["ts"], result_text(res))