"""Prevent: on every PR, profile the dbt models that changed and suggest tests that are validated before shown.

Comment only. Nothing is committed, merged or changed in the branch.

How a suggestion earns its place in the comment:
- generic tests (not_null / unique / accepted_values) must hold on the data built from this PR
- range and movement checks are singular tests that dbt actually runs and that must pass
- unit tests are run by dbt too; a draft that fails (after one self-correction) is discarded
The AI only chooses which tests to propose and the business rule behind them. Python validates and renders.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp

from agent.core import llm, warehouse
from agent.core.config import ROOT

PROJECT = ROOT / "dbt_project"
MARKER = "<!-- reliability-agent:prevent -->"
MAX_MODELS, MAX_PER_MODEL, MAX_TOTAL = 3, 5, 8      # keeps the PR comment short and the noise low
IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
NUMERIC_TYPES = {"integer", "bigint", "smallint", "numeric", "double precision", "real"}
TEXT_TYPES = {"character varying", "text", "character"}
TMP_TESTS = PROJECT / "tests" / "_prevent"
TMP_UNIT = PROJECT / "models" / "_prevent_tmp_unit_tests.yml"
LOGIC = re.compile(r"case\s+when|generate_series|date_trunc|greatest\s*\(|least\s*\(|nullif|coalesce", re.I)
_REF = re.compile(r"\{\{\s*ref\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


# ---------- small helpers ----------
class _Flow(dict):
    """Rendered as a one-line YAML mapping, so fixture rows stay readable."""


yaml.SafeDumper.add_representer(
    _Flow, lambda d, data: d.represent_mapping("tag:yaml.org,2002:map", data, flow_style=True))


def _comment(text: str, n: int = 200) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[{}]", " ", text or "")).strip()[:n]


def _num(x: float) -> str:
    return format(Decimal(str(x)).normalize(), "f")


def _q(col: str) -> str:
    return f'"{col}"'


@dataclass
class Suggestion:
    model: str
    kind: str                      # unit_test | range | movement | generic
    title: str
    rationale: str
    column: str | None = None
    test: object = None            # generic: the dbt test spec ('not_null', {...})
    yaml_text: str | None = None   # unit tests: the YAML
    sql_text: str | None = None    # range / movement: the singular test
    test_name: str | None = None   # name dbt validates it under
    draft: dict | None = None      # LLM unit test draft, kept so one self-correction is possible
    origin: str = "llm"            # llm | recipe | rule
    validation: str = "holds on the current data"


# ---------- reading the project ----------
def changed_models(base: str) -> list[str]:
    r = subprocess.run(
        ["git", "-C", str(ROOT), "diff", "--name-only", "--diff-filter=AM", f"{base}...HEAD", "--", "dbt_project/models"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return sorted({Path(p).stem for p in r.stdout.splitlines() if p.endswith(".sql")})


def model_file(model: str) -> Path | None:
    found = sorted((PROJECT / "models").rglob(f"{model}.sql"))
    return found[0] if found else None


def clean_sql(sql: str) -> str:
    return _JINJA.sub("", _REF.sub(r"\1", sql))


def projections(sql: str) -> dict | None:
    """{output column: {'calculated': bool}} for the model's final SELECT.

    A column is calculated if it is computed anywhere on its way to the output, including inside an earlier CTE.
    A bare column that traces back to a real table (or to `select *`) is pass-through.
    None if the SQL cannot be parsed."""
    try:
        tree = sqlglot.parse_one(clean_sql(sql), read="postgres")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(tree, exp.Select):
        return None
    ctes = {c.alias: c.this for c in tree.find_all(exp.CTE)}
    memo: dict[str, dict] = {}

    def own_tables(sel: exp.Select) -> dict[str, str]:
        parts = [sel.args.get("from_") or sel.args.get("from")] + list(sel.args.get("joins") or [])
        return {t.alias_or_name: t.name for part in parts if part is not None for t in part.find_all(exp.Table)}

    def cte_map(name: str, depth: int) -> dict:
        if name not in memo:
            memo[name] = {}                      # guards against a self-reference
            memo[name] = select_map(ctes[name], depth + 1)
        return memo[name]

    def select_map(sel, depth: int = 0) -> dict:
        if depth > 10 or not isinstance(sel, exp.Select):
            return {}
        sources, out = own_tables(sel), {}
        for e in sel.expressions:
            if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
                continue
            inner = e.this if isinstance(e, exp.Alias) else e
            calculated = True
            if isinstance(inner, exp.Column):
                calculated = False
                for alias in ([inner.table] if inner.table else list(sources)):
                    src = sources.get(alias)
                    if src in ctes and inner.name in cte_map(src, depth):
                        calculated = cte_map(src, depth)[inner.name]
                        break
            out[e.alias_or_name] = calculated
        return out

    return {k: {"calculated": v} for k, v in select_map(tree).items()}


def relation_columns(rel: str) -> list[dict]:
    if not IDENT.match(rel):
        return []
    rows = warehouse.query(
        "select column_name, data_type from information_schema.columns "
        "where table_schema = 'public' and table_name = %s order by ordinal_position", (rel,))
    return [{"name": r["column_name"], "type": r["data_type"]} for r in rows if IDENT.match(r["column_name"])]


def existing_tests(model: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for f in (PROJECT / "models").rglob("*.yml"):
        if f.name.startswith("_prevent"):
            continue
        doc = yaml.safe_load(f.read_text()) or {}
        for m in doc.get("models") or []:
            if m.get("name") != model:
                continue
            for col in m.get("columns") or []:
                for t in col.get("data_tests") or col.get("tests") or []:
                    out.setdefault(col["name"], []).append(t if isinstance(t, str) else next(iter(t)))
    return out


def describe(model: str) -> dict | None:
    path = model_file(model)
    if path is None or not IDENT.match(model):
        return None
    cols = relation_columns(model)
    if not cols:
        return None                                   # not built in the warehouse (deleted, ephemeral or failed)
    sql = path.read_text()
    proj = projections(sql)
    for c in cols:
        c["numeric"] = c["type"] in NUMERIC_TYPES
        c["text"] = c["type"] in TEXT_TYPES
        c["calculated"] = True if proj is None else proj.get(c["name"], {"calculated": False})["calculated"]
    return {"name": model, "sql": sql, "columns": cols, "refs": _REF.findall(sql), "existing": existing_tests(model),
            "parsed": proj is not None}


def profile(model: str, cols: list[dict]) -> dict:
    cand = [c for c in cols if c["calculated"]]
    selects = ["count(*) as total_rows"]
    for i, c in enumerate(cand):
        selects += [f"count({_q(c['name'])}) as nn_{i}", f"count(distinct {_q(c['name'])}) as nd_{i}"]
        if c["numeric"]:
            selects += [f"min({_q(c['name'])}) as mn_{i}", f"max({_q(c['name'])}) as mx_{i}"]
    row = warehouse.query(f'select {", ".join(selects)} from public."{model}"')[0]
    prof = {"total_rows": int(row["total_rows"]), "columns": {}}
    for i, c in enumerate(cand):
        p = {"non_null": int(row[f"nn_{i}"]), "distinct": int(row[f"nd_{i}"])}
        if c["numeric"]:
            p["min"] = float(row[f"mn_{i}"]) if row[f"mn_{i}"] is not None else None
            p["max"] = float(row[f"mx_{i}"]) if row[f"mx_{i}"] is not None else None
        if c["text"] and 0 < p["distinct"] <= 8:
            vals = warehouse.query(f'select distinct {_q(c["name"])} as v from public."{model}" '
                                   f'where {_q(c["name"])} is not null order by 1 limit 9')
            p["values"] = [str(v["v"]) for v in vals]
        prof["columns"][c["name"]] = p
    return prof


def numeric_scale(model: str, col: str) -> int:
    """dbt compares unit-test values as text, so 30 does not match 30.0000000000000000. Read the real format."""
    r = warehouse.query(f'select {_q(col)}::text as t from public."{model}" where {_q(col)} is not null limit 1')
    return len(r[0]["t"].split(".", 1)[1]) if r and "." in r[0]["t"] else 0


# ---------- deterministic suggestions: checks ----------
CHECK_SCHEMA = {
    "type": "object",
    "properties": {"suggestions": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "template": {"type": "string", "enum": ["not_null", "unique", "accepted_values", "value_range", "kpi_movement"]},
            "column": {"type": "string"},
            "min_value": {"type": ["number", "null"]},
            "max_value": {"type": ["number", "null"]},
            "allowed_values": {"type": "array", "items": {"type": "string"}},
            "max_change_pct": {"type": ["number", "null"]},
            "rationale": {"type": "string"},
        },
        "required": ["template", "column", "min_value", "max_value", "allowed_values", "max_change_pct", "rationale"],
        "additionalProperties": False,
    }}},
    "required": ["suggestions"],
    "additionalProperties": False,
}

CHECK_PROMPT = """You review ONE changed dbt model and propose a few high-value data tests. The warehouse is Postgres.

You receive the model's SQL, its columns (calculated = computed by this model, pass-through = copied from upstream), a profile of the current data, and the tests that already exist.

Templates:
- not_null: the column should never be empty. Only for a calculated column with zero nulls today. Empty values there usually mean a broken join or a division by zero.
- unique: values never repeat. Only when distinct equals non-null today and uniqueness is part of what the column means.
- accepted_values: a text column with a small fixed set of values. allowed_values must include every observed value.
- value_range: a numeric calculated column with a business-logic bound. Choose min_value and/or max_value from what the column MEANS (a rate is between 0 and 1; minutes within one day are between 0 and 1440; counts are not negative), never just the observed minimum and maximum. The bound must be at or beyond the observed values. Use null for a side you do not bound.
- kpi_movement: only for a model with a month_start column. Warns when the latest month's total of a numeric column moves more than max_change_pct against the previous month. Choose a threshold clearly above any movement visible in this data.

Rules:
1. Focus on calculated columns. Never suggest tests on pass-through columns.
2. Never duplicate an existing test.
3. Prefer fewer, high-signal suggestions: at most 5, most valuable first.
4. rationale: one plain sentence saying what failure the test would catch. No code.
5. Use only column names from the list. For unused fields use null or an empty list."""


def _column_context(info: dict, prof: dict) -> str:
    lines = []
    for c in info["columns"]:
        kind = "calculated" if c["calculated"] else "pass-through"
        p = prof["columns"].get(c["name"])
        detail = ""
        if p:
            detail = f" | non-null {p['non_null']} of {prof['total_rows']} | distinct {p['distinct']}"
            if "min" in p:
                detail += f" | min {p['min']} | max {p['max']}"
            if "values" in p:
                detail += f" | values {p['values']}"
        lines.append(f"- {c['name']} ({c['type']}, {kind}){detail}")
    return "\n".join(lines)


def propose_checks(info: dict, prof: dict) -> list[dict]:
    existing = "\n".join(f"- {c}: {', '.join(t)}" for c, t in info["existing"].items()) or "(none)"
    user = (f"MODEL: {info['name']}\n\nSQL\n{info['sql'][:3500]}\n\nCOLUMNS\n{_column_context(info, prof)}\n\n"
            f"EXISTING TESTS\n{existing}")
    return llm.structured(CHECK_PROMPT, user, "prevent_checks", CHECK_SCHEMA)["suggestions"]


def fallback_checks(info: dict, prof: dict) -> list[dict]:
    """No AI available: suggest not_null for calculated columns that are never empty today."""
    out = []
    for c in info["columns"]:
        p = prof["columns"].get(c["name"])
        if p and p["non_null"] == prof["total_rows"] > 0:
            out.append({"template": "not_null", "column": c["name"], "min_value": None, "max_value": None,
                        "allowed_values": [], "max_change_pct": None,
                        "rationale": f"`{c['name']}` is computed here and is never empty today; "
                                     "an empty value would usually mean a broken join or a division by zero."})
    return out[:3]


def _range_sql(model: str, col: str, lo, hi, why: str) -> str:
    conds = ([f"{col} < {_num(lo)}"] if lo is not None else []) + ([f"{col} > {_num(hi)}"] if hi is not None else [])
    return (f"-- {_comment(why)}\nselect {col}\nfrom {{{{ ref('{model}') }}}}\n"
            f"where {col} is not null\n  and ({' or '.join(conds)})\n")


def _movement_sql(model: str, col: str, pct: float, why: str) -> str:
    return (
        "{{ config(severity='warn') }}\n"
        f"-- {_comment(why)}\n"
        f"with monthly as (\n    select month_start, sum({col}) as total\n    from {{{{ ref('{model}') }}}}\n    group by month_start\n),\n"
        "ranked as (\n    select month_start, total, lag(total) over (order by month_start) as prev_total\n    from monthly\n)\n"
        "select month_start, total, prev_total\nfrom ranked\n"
        "where month_start = (select max(month_start) from monthly)\n"
        f"  and prev_total > 0\n  and abs(total - prev_total) * 100.0 / prev_total > {_num(pct)}\n"
    )


def build_check(info: dict, prof: dict, s: dict) -> tuple[Suggestion | None, str]:
    """Turn one AI proposal into a Suggestion, or return why it was dropped."""
    model, col, t = info["name"], s.get("column"), s.get("template")
    cols = {c["name"]: c for c in info["columns"]}
    if col not in cols or not IDENT.match(col or ""):
        return None, f"unknown column {col!r}"
    c, p = cols[col], prof["columns"].get(col)
    if not c["calculated"] or p is None:
        return None, f"{col} is a pass-through column"
    already = info["existing"].get(col, [])
    why, total = s.get("rationale") or "", prof["total_rows"]

    if t == "not_null":
        if "not_null" in already:
            return None, "already tested"
        if not (total > 0 and p["non_null"] == total):
            return None, f"{col} has nulls today"
        return Suggestion(model, "generic", f"`{col}` is never empty", why, col, "not_null"), ""
    if t == "unique":
        if "unique" in already:
            return None, "already tested"
        if not (p["non_null"] > 0 and p["distinct"] == p["non_null"]):
            return None, f"{col} has duplicates today"
        return Suggestion(model, "generic", f"`{col}` is unique", why, col, "unique"), ""
    if t == "accepted_values":
        allowed = s.get("allowed_values") or []
        if "accepted_values" in already or not c["text"] or not allowed or len(allowed) > 8:
            return None, "not applicable"
        if not set(p.get("values", ["?"])) <= set(allowed):
            return None, "allowed values miss observed values"
        return Suggestion(model, "generic", f"`{col}` only holds known values", why, col,
                          {"accepted_values": {"arguments": {"values": allowed}}}), ""
    if t == "value_range":
        lo, hi = s.get("min_value"), s.get("max_value")
        if not c["numeric"] or (lo is None and hi is None) or p.get("min") is None:
            return None, "not applicable"
        if (lo is not None and p["min"] < lo) or (hi is not None and p["max"] > hi):
            return None, "bounds exclude values that exist today"
        bounds = " and ".join(x for x in (f">= {_num(lo)}" if lo is not None else "", f"<= {_num(hi)}" if hi is not None else "") if x)
        name = f"assert_{model}_{col}_in_range"
        return Suggestion(model, "range", f"`{col}` stays within its business range ({bounds})", why, col,
                          sql_text=_range_sql(model, col, lo, hi, why), test_name=name, origin="rule",
                          validation="dbt ran it and it passes"), ""
    if t == "kpi_movement":
        pct = s.get("max_change_pct")
        if "month_start" not in cols or not c["numeric"] or not pct or not 0 < pct <= 500:
            return None, "not applicable"
        rows = warehouse.query(f'select month_start, sum({_q(col)}) as total from public."{model}" '
                               "group by month_start order by month_start desc limit 2")
        if len(rows) < 2 or not rows[1]["total"]:
            return None, "not enough history"
        change = abs(float(rows[0]["total"]) - float(rows[1]["total"])) * 100.0 / float(rows[1]["total"])
        if change > pct:
            return None, f"would already warn today ({change:.1f}% movement)"
        name = f"assert_{model}_{col}_monthly_movement"
        return Suggestion(model, "movement", f"Warn when monthly `{col}` moves more than {_num(pct)}%", why, col,
                          sql_text=_movement_sql(model, col, pct, why), test_name=name, origin="rule",
                          validation="dbt ran it and it passes (as a warning-level test)"), ""
    return None, f"unsupported template {t!r}"


# ---------- unit tests ----------
UNIT_SCHEMA = {
    "type": "object",
    "properties": {
        "applicable": {"type": "boolean"},
        "name": {"type": "string"},
        "rationale": {"type": "string"},
        "given": {"type": "array", "items": {
            "type": "object",
            "properties": {"input": {"type": "string"}, "rows": {"type": "array", "items": {"type": "string"}}},
            "required": ["input", "rows"], "additionalProperties": False}},
        "expect_rows": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["applicable", "name", "rationale", "given", "expect_rows"],
    "additionalProperties": False,
}

UNIT_PROMPT = """You write ONE dbt unit test for a changed model, turning a business rule in its SQL into a small example with a known answer.

Rules:
1. applicable=false if the model has no business rule worth a unit test (a plain aggregation or pass-through). Otherwise applicable=true.
2. Pick ONE scenario that exercises the rule and includes an edge case (for example a session that crosses midnight, a division by zero, or a null).
3. given: one entry per input table you need. input is the table name exactly as in ref('...'). Each row is a JSON object written as a string, using only that table's listed columns, and only the columns the model reads.
4. expect_rows: JSON objects written as strings, using only columns from the model's output list. Work the expected values out by hand from the business rule, never by copying the SQL. Include only the columns that matter for the rule.
5. Dates as YYYY-MM-DD, timestamps as YYYY-MM-DD HH:MM:SS, booleans as true or false.
6. Keep it small: at most 4 given rows per table and 6 expected rows.
7. name: a short snake_case description of the scenario. rationale: one plain sentence."""

MIDNIGHT_COLS = {"session_id", "activity_date", "segment_start", "segment_end", "minutes_on_day"}


def _upstream_context(info: dict) -> str:
    return "\n".join(
        f"INPUT {r}: " + ", ".join(f"{c['name']} ({c['type']})" for c in relation_columns(r)) for r in dict.fromkeys(info["refs"]))


def _unit_yaml(name: str, model: str, given: list[dict], expect_rows: list[dict], pad: dict[str, int]) -> str:
    def pad_row(row):
        return _Flow({k: (f"{Decimal(str(v)):.{pad[k]}f}" if k in pad and isinstance(v, (int, float)) and not isinstance(v, bool) else v)
                      for k, v in row.items()})
    doc = {"unit_tests": [{
        "name": name, "model": model,
        "given": [{"input": f"ref('{g['input']}')", "rows": [_Flow(r) for r in g["rows"]]} for g in given],
        "expect": {"rows": [pad_row(r) for r in expect_rows]},
    }]}
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=200)


def _pad_map(info: dict, cols: set[str]) -> dict[str, int]:
    return {c["name"]: numeric_scale(info["name"], c["name"]) for c in info["columns"]
            if c["type"] == "numeric" and c["name"] in cols}


def midnight_recipe(info: dict) -> Suggestion | None:
    """Pre-verified recipe: a model that outputs one row per session per day must split at midnight."""
    names = {c["name"] for c in info["columns"]}
    if not MIDNIGHT_COLS <= names or "generate_series" not in info["sql"].lower() or not info["refs"]:
        return None
    src = info["refs"][0]
    src_cols = {c["name"] for c in relation_columns(src)}
    if not {"session_id", "session_start", "session_end"} <= src_cols:
        return None
    extras = {"airline": "AeroNova", "content_id": "C001", "is_imputed": False}
    base = {k: v for k, v in extras.items() if k in src_cols}
    given_rows = [
        {"session_id": "S1", **base, "session_start": "2026-11-01 23:30:00", "session_end": "2026-11-02 00:40:00"},
        {"session_id": "S2", **base, "session_start": "2026-11-01 10:00:00", "session_end": "2026-11-01 11:30:00"},
    ]
    expect = [
        {"session_id": "S1", "activity_date": "2026-11-01", "segment_start": "2026-11-01 23:30:00",
         "segment_end": "2026-11-02 00:00:00", "minutes_on_day": 30},
        {"session_id": "S1", "activity_date": "2026-11-02", "segment_start": "2026-11-02 00:00:00",
         "segment_end": "2026-11-02 00:40:00", "minutes_on_day": 40},
        {"session_id": "S2", "activity_date": "2026-11-01", "segment_start": "2026-11-01 10:00:00",
         "segment_end": "2026-11-01 11:30:00", "minutes_on_day": 90},
    ]
    name = f"prevent_{info['name']}_splits_sessions_at_midnight"[:60]
    text = _unit_yaml(name, info["name"], [{"input": src, "rows": given_rows}], expect, _pad_map(info, MIDNIGHT_COLS))
    return Suggestion(
        info["name"], "unit_test", "Midnight-split unit test",
        "A session from 23:30 to 00:40 must produce two rows, 30 minutes on the first day and 40 on the next. "
        "This catches double-counted, dropped or mis-dated minutes when a session crosses midnight.",
        yaml_text=text, test_name=name, origin="recipe", validation="dbt ran it and it passes")


def build_unit_test(info: dict, d: dict) -> tuple[Suggestion | None, str]:
    if not d.get("applicable"):
        return None, "the AI found no rule worth a unit test"
    refs, out_cols = set(info["refs"]), {c["name"] for c in info["columns"]}
    try:
        given = []
        for g in d["given"][:3]:
            if g["input"] not in refs:
                return None, f"unknown input {g['input']!r}"
            allowed = {c["name"] for c in relation_columns(g["input"])}
            rows = [json.loads(r) for r in g["rows"][:4]]
            if not rows or any(not isinstance(r, dict) or not set(r) <= allowed for r in rows):
                return None, "given rows use unknown columns"
            given.append({"input": g["input"], "rows": rows})
        expect = [json.loads(r) for r in d["expect_rows"][:6]]
    except (ValueError, TypeError) as e:
        return None, f"unreadable draft ({type(e).__name__})"
    if not given or not expect or any(not isinstance(r, dict) or not set(r) <= out_cols for r in expect):
        return None, "expected rows use unknown columns"
    slug = re.sub(r"[^a-z0-9]+", "_", (d.get("name") or "scenario").lower()).strip("_") or "scenario"
    name = f"prevent_{info['name']}_{slug}"[:60]
    text = _unit_yaml(name, info["name"], given, expect, _pad_map(info, set().union(*[set(r) for r in expect])))
    return Suggestion(info["name"], "unit_test", f"Unit test: {slug.replace('_', ' ')}", d.get("rationale") or "",
                      yaml_text=text, test_name=name, draft=d,
                      validation="dbt ran it and it passes"), ""


def propose_unit_test(info: dict, failure: str | None = None, previous: dict | None = None) -> dict:
    user = (f"MODEL: {info['name']}\n\nSQL\n{info['sql'][:3500]}\n\n{_upstream_context(info)}\n"
            f"OUTPUT: {', '.join(c['name'] + ' (' + c['type'] + ')' for c in info['columns'])}")
    if failure:
        user += (f"\n\nYOUR PREVIOUS DRAFT\n{json.dumps(previous)}\n\nIT FAILED WHEN DBT RAN IT:\n{failure[:1500]}\n"
                 "Re-check the business rule by hand and correct the draft. Fix mistakes in your expected values or "
                 "formatting; do not simply copy whatever the SQL produced.")
    return llm.structured(UNIT_PROMPT, user, "prevent_unit_test", UNIT_SCHEMA)


# ---------- validation with dbt ----------
def _dbt_exe() -> str:
    local = Path(sys.executable).parent / "dbt"
    return str(local) if local.exists() else (shutil.which("dbt") or "dbt")


def run_dbt_tests(items: list[Suggestion]) -> dict[str, tuple[str, str]]:
    """Writes the suggestions as temporary tests, runs them once with dbt, removes them. {name: (status, message)}"""
    names = [s.test_name for s in items if s.test_name]
    if not names:
        return {}
    scratch = Path(tempfile.mkdtemp(prefix="prevent-dbt-"))
    try:
        singular = [s for s in items if s.sql_text]
        units = [yaml.safe_load(s.yaml_text)["unit_tests"][0] for s in items if s.yaml_text]
        if singular:
            TMP_TESTS.mkdir(parents=True, exist_ok=True)
            for s in singular:
                (TMP_TESTS / f"{s.test_name}.sql").write_text(s.sql_text)
        if units:
            TMP_UNIT.write_text(yaml.safe_dump({"unit_tests": units}, sort_keys=False, width=200))
        r = subprocess.run(
            [_dbt_exe(), "--no-use-colors", "test", "--project-dir", str(PROJECT), "--profiles-dir", str(PROJECT),
             "--target-path", str(scratch / "target"), "--log-path", str(scratch / "logs"), "--select", *names],
            capture_output=True, text=True, timeout=300, env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "False"},
        )
        results_file = scratch / "target" / "run_results.json"
        if not results_file.exists():
            tail = _ANSI.sub("", (r.stdout + r.stderr))[-600:]
            return {n: ("error", f"dbt could not run the test: {tail}") for n in names}
        out = {}
        for res in json.loads(results_file.read_text())["results"]:
            out[res["unique_id"].split(".")[-1]] = (res["status"], _ANSI.sub("", res.get("message") or ""))
        return {n: out.get(n, ("error", "dbt did not report a result")) for n in names}
    finally:
        shutil.rmtree(TMP_TESTS, ignore_errors=True)
        TMP_UNIT.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)


def validate(items: list[Suggestion], infos: dict[str, dict], use_llm: bool) -> tuple[list[Suggestion], list[str]]:
    """Keep only what dbt confirms. A failed AI unit-test draft gets one self-correction."""
    kept, notes = [], []
    results = run_dbt_tests(items)
    retry = []
    for s in items:
        if not s.test_name:
            kept.append(s)
            continue
        status, message = results.get(s.test_name, ("error", ""))
        if status == "pass":
            kept.append(s)
        elif s.kind == "unit_test" and s.draft and use_llm:
            retry.append((s, message))
        else:
            notes.append(f"{s.model}: {s.title} (dbt status: {status})")
    redo = []
    for s, message in retry:
        try:
            d2 = propose_unit_test(infos[s.model], failure=message, previous=s.draft)
            s2, why = build_unit_test(infos[s.model], d2)
        except Exception as e:  # noqa: BLE001
            s2, why = None, type(e).__name__
        if s2:
            redo.append(s2)
        else:
            notes.append(f"{s.model}: {s.title} (could not be corrected: {why})")
    if redo:
        second = run_dbt_tests(redo)
        for s in redo:
            if second.get(s.test_name, ("error", ""))[0] == "pass":
                s.draft = None
                kept.append(s)
            else:
                notes.append(f"{s.model}: {s.title} (still failing after one correction)")
    return kept, notes


# ---------- the comment ----------
def generic_yaml(model: str, items: list[Suggestion]) -> str:
    cols: dict[str, list] = {}
    for s in items:
        cols.setdefault(s.column, []).append(s.test)
    doc = {"models": [{"name": model, "columns": [{"name": c, "data_tests": t} for c, t in cols.items()]}]}
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)


def _details(summary: str, lang: str, body: str) -> str:
    return f"<details><summary>{summary}</summary>\n\n```{lang}\n{body.rstrip()}\n```\n\n</details>\n"


def render_comment(infos: dict[str, dict], items: list[Suggestion], notes: list[str], skipped: list[str],
                   candidates: int) -> str:
    n_models = len(infos)
    lines = [MARKER, "### 🛡️ Reliability Agent: suggested tests", ""]
    lines.append(
        f"I looked at **{n_models} changed model{'s' if n_models != 1 else ''}** and profiled the calculated columns "
        "in a throwaway warehouse built from this PR. Every suggestion below was checked against that data "
        "(tests were run with dbt). These are suggestions only; I have not changed your branch.")
    if not items:
        lines += ["", "I did not find additional tests worth suggesting: existing coverage looks sufficient for these models."]
    for model, info in infos.items():
        mine = [s for s in items if s.model == model]
        calc = [c["name"] for c in info["columns"] if c["calculated"]]
        passthrough = [c["name"] for c in info["columns"] if not c["calculated"]]
        lines += ["", f"#### `{model}`",
                  "Calculated columns: " + (", ".join(f"`{c}`" for c in calc) or "none")
                  + ("  \nPass-through columns skipped: " + ", ".join(f"`{c}`" for c in passthrough) if passthrough else "")]
        if not mine:
            lines += ["", "_No new tests suggested._"]
            continue
        n = 0
        for s in [x for x in mine if x.kind == "unit_test"]:
            n += 1
            lines += ["", f"**{n}. {s.title}**  ✅ {s.validation}", s.rationale, "",
                      _details("YAML to add under <code>dbt_project/models/</code>", "yaml", s.yaml_text)]
        for s in [x for x in mine if x.kind in ("range", "movement")]:
            n += 1
            lines += ["", f"**{n}. {s.title}**  ✅ {s.validation}", s.rationale, "",
                      _details(f"Save as <code>dbt_project/tests/{s.test_name}.sql</code>", "sql", s.sql_text)]
        generics = [x for x in mine if x.kind == "generic"]
        if generics:
            n += 1
            lines += ["", f"**{n}. Column checks**  ✅ hold on the current data"]
            lines += [f"- {s.title}: {s.rationale}" for s in generics]
            lines += ["", _details("YAML to merge into your <code>schema.yml</code>", "yaml", generic_yaml(model, generics))]
    foot = [f"Showing {len(items)} of {candidates} candidate suggestion{'s' if candidates != 1 else ''} "
            f"(limits: {MAX_PER_MODEL} per model, {MAX_TOTAL} per PR)."]
    if notes:
        foot.append(f"{len(notes)} draft{'s were' if len(notes) != 1 else ' was'} discarded because dbt did not confirm "
                    "them or they did not hold on the data.")
    if skipped:
        foot.append("Skipped: " + ", ".join(f"`{m}`" for m in skipped) + " (not built in the warehouse, or beyond the model limit).")
    lines += ["", "---", "_" + " ".join(foot) + "_"]
    return "\n".join(lines)


# ---------- orchestration ----------
def analyze(models: list[str], use_llm: bool = True) -> str:
    infos, profs, skipped = {}, {}, []
    for m in models:
        if len(infos) >= MAX_MODELS:
            skipped.append(m)
            continue
        info = describe(m)
        if not info:
            skipped.append(m)
            continue
        infos[m], profs[m] = info, profile(m, info["columns"])

    candidates: list[Suggestion] = []
    dropped: list[str] = []
    for m, info in infos.items():
        prof = profs[m]
        recipe = midnight_recipe(info)
        if recipe:
            candidates.append(recipe)
        elif use_llm and LOGIC.search(clean_sql(info["sql"])):
            try:
                s, why = build_unit_test(info, propose_unit_test(info))
                candidates.append(s) if s else print(f"[prevent] {m}: no unit test ({why})")
            except Exception as e:  # noqa: BLE001
                print(f"[prevent] {m}: unit test draft failed: {type(e).__name__}: {e}")
        try:
            proposals = propose_checks(info, prof) if use_llm else fallback_checks(info, prof)
        except Exception as e:  # noqa: BLE001
            print(f"[prevent] {m}: AI proposal failed ({type(e).__name__}); using rule-based checks")
            proposals = fallback_checks(info, prof)
        seen = set()
        for p in proposals:
            s, why = build_check(info, prof, p)
            key = (p.get("template"), p.get("column"))
            if s and key not in seen:
                seen.add(key)
                candidates.append(s)
            elif not s:
                print(f"[prevent] {m}: dropped {p.get('template')} on {p.get('column')}: {why}")

    capped, per_model = [], {}
    for s in candidates:
        if per_model.get(s.model, 0) < MAX_PER_MODEL and len(capped) < MAX_TOTAL:
            per_model[s.model] = per_model.get(s.model, 0) + 1
            capped.append(s)
    kept, notes = validate(capped, infos, use_llm)
    dropped += notes
    return render_comment(infos, kept, dropped, skipped, len(candidates))


# ---------- GitHub ----------
def _gh(method: str, url: str, token: str, payload: dict | None = None):
    req = urllib.request.Request(
        url, method=method, data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "null")


def post_comment(repo: str, pr: int, body: str, token: str) -> str:
    """One sticky comment per PR: update ours if it exists, otherwise create it."""
    api = os.getenv("GITHUB_API_URL", "https://api.github.com")
    base = f"{api}/repos/{repo}"
    mine = None
    page = 1
    while mine is None:
        batch = _gh("GET", f"{base}/issues/{pr}/comments?per_page=100&page={page}", token)
        if not batch:
            break
        mine = next((c for c in batch if MARKER in (c.get("body") or "")), None)
        page += 1
        if len(batch) < 100:
            break
    if mine:
        return _gh("PATCH", f"{base}/issues/comments/{mine['id']}", token, {"body": body})["html_url"]
    return _gh("POST", f"{base}/issues/{pr}/comments", token, {"body": body})["html_url"]


def _pr_number(arg: int | None) -> int | None:
    if arg:
        return arg
    path = os.getenv("GITHUB_EVENT_PATH")
    if path and Path(path).exists():
        return (json.loads(Path(path).read_text()).get("pull_request") or {}).get("number")
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Suggest validated dbt tests for the models changed in a PR.")
    ap.add_argument("--base", default="origin/main", help="git ref to diff against")
    ap.add_argument("--models", help="comma-separated model names (skips the git diff; for local testing)")
    ap.add_argument("--pr", type=int, help="PR number (defaults to the GitHub event payload)")
    ap.add_argument("--post", action="store_true", help="post or update the PR comment")
    ap.add_argument("--no-llm", action="store_true", help="rule-based suggestions only")
    ap.add_argument("--out", help="also write the comment to this file")
    args = ap.parse_args(argv)

    models = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else changed_models(args.base)
    if not models:
        print("[prevent] no dbt model changes in this PR; nothing to do")
        return 0
    print(f"[prevent] changed models: {', '.join(models)}")
    body = analyze(models, use_llm=not args.no_llm)
    if args.out:
        Path(args.out).write_text(body)
    if args.post:
        token, repo, pr = os.getenv("GITHUB_TOKEN"), os.getenv("GITHUB_REPOSITORY"), _pr_number(args.pr)
        if not (token and repo and pr):
            print("[prevent] --post needs GITHUB_TOKEN, GITHUB_REPOSITORY and a PR number")
            return 1
        print("[prevent] comment:", post_comment(repo, pr, body, token))
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())