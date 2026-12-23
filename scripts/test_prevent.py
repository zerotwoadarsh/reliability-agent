"""Phase 6 checks.
Run from the repo root:  python -m scripts.test_prevent              (offline rules + mock GitHub + live check)
                         python -m scripts.test_prevent --offline    (no warehouse, no dbt)
The live part needs the warehouse running and `dbt build` done (it uses fct_session_days)."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

from agent.modules import prevent

passed = failed = 0


def check(name, cond):
    global passed, failed
    ok = bool(cond)
    passed += ok
    failed += not ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")


SEGMENTS_SQL = """
with sessions as (select * from {{ ref('stg_sessions') }}),
segments as (
    select s.session_id, s.airline,
           gs.day_start::date as activity_date,
           greatest(s.session_start, gs.day_start) as segment_start,
           s.session_start::date <> s.session_end::date as is_overnight
    from sessions s
    cross join lateral generate_series(date_trunc('day', s.session_start), date_trunc('day', s.session_end), interval '1 day') as gs(day_start)
)
select session_id, airline, activity_date, segment_start, is_overnight,
       extract(epoch from (segment_end - segment_start)) / 60.0 as minutes_on_day
from segments
"""

KPI_SQL = """
with s as (select airline, flight_date, count(*) as sessions, sum(views) as views from {{ ref('stg_sessions') }} group by 1, 2)
select s.airline, s.flight_date, s.sessions, s.views, round(s.views::numeric / nullif(s.sessions, 0), 4) as ratio
from s
"""


def fake(name="m"):
    cols = [
        {"name": "airline", "type": "character varying", "numeric": False, "text": True, "calculated": False},
        {"name": "ratio", "type": "numeric", "numeric": True, "text": False, "calculated": True},
        {"name": "kind", "type": "character varying", "numeric": False, "text": True, "calculated": True},
        {"name": "month_start", "type": "date", "numeric": False, "text": False, "calculated": True},
        {"name": "views", "type": "bigint", "numeric": True, "text": False, "calculated": True},
    ]
    info = {"name": name, "sql": "select 1", "columns": cols, "refs": [], "existing": {"views": ["not_null"]}, "parsed": True}
    prof = {"total_rows": 100, "columns": {
        "ratio": {"non_null": 100, "distinct": 80, "min": 0.1, "max": 0.9},
        "kind": {"non_null": 100, "distinct": 2, "values": ["a", "b"]},
        "month_start": {"non_null": 90, "distinct": 6},
        "views": {"non_null": 100, "distinct": 100, "min": 5.0, "max": 500.0},
    }}
    return info, prof


def S(template, column, **kw):
    base = {"template": template, "column": column, "min_value": None, "max_value": None,
            "allowed_values": [], "max_change_pct": None, "rationale": "why"}
    return {**base, **kw}


class _Mock(BaseHTTPRequestHandler):
    comments: list = []
    log: list = []

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")

    def do_GET(self):
        _Mock.log.append(("GET", self.path, self.headers.get("Authorization")))
        self._send(_Mock.comments)

    def do_POST(self):
        _Mock.log.append(("POST", self.path, None))
        c = {"id": len(_Mock.comments) + 1, "body": self._body()["body"], "html_url": "http://mock/comment/1"}
        _Mock.comments.append(c)
        self._send(c, 201)

    def do_PATCH(self):
        _Mock.log.append(("PATCH", self.path, None))
        cid = int(self.path.rsplit("/", 1)[1])
        for c in _Mock.comments:
            if c["id"] == cid:
                c["body"] = self._body()["body"]
                self._send(c)
                return
        self._send({}, 404)

    def log_message(self, *a):
        pass


def part_a():
    print("--- Part A: rules (offline) ---")
    seg = prevent.projections(SEGMENTS_SQL)
    check("columns computed in an earlier CTE count as calculated",
          all(seg[c]["calculated"] for c in ("activity_date", "segment_start", "is_overnight", "minutes_on_day")))
    check("plain columns stay pass-through", not seg["session_id"]["calculated"] and not seg["airline"]["calculated"])
    kpi = prevent.projections(KPI_SQL)
    check("aggregates in a CTE are calculated", kpi["sessions"]["calculated"] and kpi["views"]["calculated"] and kpi["ratio"]["calculated"])
    check("grouping keys are pass-through", not kpi["airline"]["calculated"] and not kpi["flight_date"]["calculated"])
    check("unparseable SQL returns None", prevent.projections("this is not sql at all ((") is None)

    info, prof = fake()
    ok = lambda s: prevent.build_check(info, prof, s)[0]            # noqa: E731
    check("not_null on a never-empty calculated column", ok(S("not_null", "ratio")))
    check("not_null on a pass-through column is dropped", ok(S("not_null", "airline")) is None)
    check("not_null on a column that has nulls is dropped", ok(S("not_null", "month_start")) is None)
    check("an existing test is not suggested again", ok(S("not_null", "views")) is None)
    check("unique on a column with duplicates is dropped", ok(S("unique", "ratio")) is None)
    check("unique on a column that is unique today", ok(S("unique", "views")))
    check("an unknown column is dropped", ok(S("not_null", "nope")) is None)
    check("accepted_values covering the observed values", ok(S("accepted_values", "kind", allowed_values=["a", "b", "c"])))
    check("accepted_values missing an observed value is dropped", ok(S("accepted_values", "kind", allowed_values=["a"])) is None)
    check("value_range outside the observed data", ok(S("value_range", "ratio", min_value=0, max_value=1)))
    check("value_range that excludes real data is dropped", ok(S("value_range", "ratio", min_value=0.2, max_value=1)) is None)
    check("value_range with no bounds is dropped", ok(S("value_range", "ratio")) is None)
    check("an unknown template is dropped", ok(S("drop_table", "ratio")) is None)

    rng = ok(S("value_range", "ratio", min_value=0, max_value=1, rationale="A {{ evil }} {% x %} rate."))
    check("range test is a singular test with ref()", "{{ ref('m') }}" in rng.sql_text and "ratio > 1" in rng.sql_text)
    check("template characters are stripped from the rationale comment", "evil" in rng.sql_text and "{{ evil" not in rng.sql_text
          and "{%" not in rng.sql_text)

    g = [ok(S("not_null", "ratio")), ok(S("accepted_values", "kind", allowed_values=["a", "b"])), ok(S("unique", "views"))]
    doc = yaml.safe_load(prevent.generic_yaml("m", g))
    tests = {c["name"]: c["data_tests"] for c in doc["models"][0]["columns"]}
    check("generic YAML groups tests per column", set(tests) == {"ratio", "kind", "views"})
    check("accepted_values uses the dbt 1.10 `arguments` form", tests["kind"] == [{"accepted_values": {"arguments": {"values": ["a", "b"]}}}])

    text = prevent._unit_yaml("t", "m", [{"input": "x", "rows": [{"id": 1, "at": "2026-11-01 23:30:00"}]}],
                              [{"id": 1, "minutes": 30}], {"minutes": 16})
    out = yaml.safe_load(text)["unit_tests"][0]
    check("numeric expected values are padded to the real format", out["expect"]["rows"][0]["minutes"] == "30.0000000000000000")
    check("unit test refs are written as ref('...')", out["given"][0]["input"] == "ref('x')")

    print("\n--- comment ---")
    s1 = prevent.Suggestion("m", "range", "title", "reason", "ratio", sql_text="select 1", test_name="assert_x")
    body = prevent.render_comment({"m": info}, [s1], ["m: something (dbt status: fail)"], ["other"], 3)
    check("comment carries the sticky marker", body.startswith(prevent.MARKER))
    check("comment reports discarded drafts and skipped models", "was discarded" in body and "`other`" in body)
    check("comment lists calculated and skipped pass-through columns", "`ratio`" in body and "Pass-through columns skipped: `airline`" in body)
    empty = prevent.render_comment({"m": info}, [], [], [], 0)
    check("an empty result still produces a clear comment", "did not find additional tests" in empty)

    print("\n--- sticky PR comment (mock GitHub) ---")
    server = HTTPServer(("127.0.0.1", 0), _Mock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    import os
    os.environ["GITHUB_API_URL"] = f"http://127.0.0.1:{server.server_port}"
    _Mock.comments, _Mock.log = [], []
    prevent.post_comment("o/r", 7, body, "tok")
    check("first run creates one comment", [m for m, *_ in _Mock.log] == ["GET", "POST"] and len(_Mock.comments) == 1)
    check("the token is sent as a bearer token", _Mock.log[0][2] == "Bearer tok")
    _Mock.log.clear()
    prevent.post_comment("o/r", 7, body + "\nupdated", "tok")
    check("second run updates the same comment", [m for m, *_ in _Mock.log] == ["GET", "PATCH"]
          and len(_Mock.comments) == 1 and _Mock.comments[0]["body"].endswith("updated"))
    server.shutdown()


def part_b():
    print("\n--- Part B: live check on fct_session_days (needs warehouse + dbt build) ---")
    leftovers = lambda: (prevent.TMP_TESTS.exists() or prevent.TMP_UNIT.exists())      # noqa: E731
    body = prevent.analyze(["fct_session_days"], use_llm=False)
    check("midnight-split unit test suggested and confirmed by dbt",
          "Midnight-split unit test" in body and "dbt ran it and it passes" in body)
    check("expected minutes use the model's real numeric format", "30.0000000000000000" in body)
    check("pass-through columns are reported as skipped", "Pass-through columns skipped" in body)
    check("temporary test files were removed", not leftovers())
    print("\n" + body[:1200])


if __name__ == "__main__":
    part_a()
    if "--offline" not in sys.argv:
        part_b()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)