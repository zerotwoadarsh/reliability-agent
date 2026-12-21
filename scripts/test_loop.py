"""Phase 4 checks. Part A is offline. Part B is a live dry run (no PR is opened).
Run from the repo root:  python -m scripts.test_loop            (A + B)
                         python -m scripts.test_loop --offline  (A only)"""
import sys
import tempfile
from pathlib import Path

from agent.modules import loop

passed = failed = 0


def check(name, cond):
    global passed, failed
    ok = bool(cond)
    passed += ok
    failed += not ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")


def part_a():
    print("--- Part A: offline ---")
    cat = {"stg_sessions": ["session_id", "unique_viewers", "views"], "fct_daily_kpis": ["airline", "views"]}

    spec = {"template": "column_exists", "model": "stg_sessions", "columns": ["unique_viewers"],
            "max_null_share": None, "rationale": "Guards the {{ rename }} of a column.", "pr_title": "x"}
    check("valid spec accepted", loop.check_spec(spec, cat) is None)
    sql = loop.render(spec, 7)
    check("column_exists renders information_schema check", "information_schema.columns" in sql and "'unique_viewers'" in sql)
    check("jinja chars stripped from the rationale comment", "{{ rename }}" not in sql)
    check("file name is deterministic", loop.file_name(spec) == "assert_stg_sessions_has_unique_viewers.sql")

    check("SQL injection rejected", loop.check_spec({**spec, "columns": ["views; drop table x"]}, cat) is not None)
    check("unknown column rejected", loop.check_spec({**spec, "columns": ["nope"]}, cat) is not None)
    check("unknown model rejected", loop.check_spec({**spec, "model": "nope"}, cat) is not None)
    check("bad null share rejected", loop.check_spec(
        {**spec, "template": "null_share_below", "columns": ["views"], "max_null_share": 1.5}, cat) is not None)

    dup = {**spec, "template": "no_duplicate_rows", "columns": ["session_id"]}
    check("no_duplicate_rows renders group by / having", "group by session_id" in loop.render(dup, 1))
    nul = {**spec, "template": "null_share_below", "columns": ["views"], "max_null_share": None}
    loop.check_spec(nul, cat)
    check("null share defaults to 0.01", nul["max_null_share"] == 0.01 and "> 0.01" in loop.render(nul, 1))

    rename_diag = {"category": "code_change", "evidence": 'column "unique_viewers" does not exist', "root_cause": "x"}
    fb = loop.fallback_spec(rename_diag, cat)
    check("fallback picks the staging model", fb and fb["model"] == "stg_sessions" and fb["columns"] == ["unique_viewers"])
    check("no fallback for timing incidents", loop.fallback_spec({"category": "upstream_timing"}, cat) is None)

    with tempfile.TemporaryDirectory() as d:
        project = Path(d)
        (project / "models").mkdir()
        (project / "tests").mkdir()
        (project / "models" / "schema.yml").write_text(
            "version: 2\nmodels:\n  - name: stg_sessions\n    columns:\n"
            "      - name: session_id\n        data_tests: [unique, not_null]\n")
        existing = loop.existing_tests(project)
        check("schema.yml tests parsed", existing == {("stg_sessions", "session_id"): ["unique", "not_null"]})
        check("duplicates already covered by unique test", loop.covered_by(dup, existing, project, "f.sql"))
        check("column without tests is not covered", loop.covered_by(spec, existing, project, "f.sql") is None)
        (project / "tests" / "regression").mkdir()
        (project / "tests" / "regression" / "f.sql").write_text("select 1")
        check("existing regression file counts as covered", loop.covered_by(spec, existing, project, "f.sql"))


DIAGS = [
    ("column rename -> PR-ready column test",
     {"category": "code_change", "root_cause": "The staging model renamed unique_viewers, which downstream models still use.",
      "evidence": 'column "unique_viewers" does not exist', "fix_steps": ["Restore the column name in stg_sessions"],
      "suspect_commit": "a1b2c3d"}, ("ready",)),
    ("duplicate rows -> already covered",
     {"category": "data_quality", "root_cause": "Duplicate session_id values arrived from the source.",
      "evidence": "Got 9 results, configured to fail if != 0", "fix_steps": ["Remove duplicated raw rows"]},
     ("covered", "skipped")),
    ("upstream delay -> no test",
     {"category": "upstream_timing", "root_cause": "The monthly source file had not arrived yet.",
      "evidence": "ERROR: expected source file not found", "fix_steps": ["Wait for the file and re-run"]}, ("skipped",)),
]


def part_b():
    print("\n--- Part B: live dry run (no PR is opened) ---")
    for name, diag, expected in DIAGS:
        res = loop.run(0, diag, open_pr=False)
        print(f"\n{name}\n  status={res.status} | file={res.filename} | detail={res.detail[:160]}")
        if res.warning:
            print(f"  warning: {res.warning}")
        if res.sql:
            print("  ----- generated test -----\n" + "\n".join("  " + ln for ln in res.sql.splitlines()))
        check(f"{name}: status in {expected}", res.status in expected)


if __name__ == "__main__":
    part_a()
    if "--offline" not in sys.argv:
        part_b()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)