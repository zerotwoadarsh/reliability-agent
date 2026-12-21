"""Detect: deterministic checks on a monthly load -> verdict from fixed rules -> AI narrates the numbers.

SQL computes every number. Fixed rules decide the verdict. The LLM only writes prose, and a guard
rejects any draft that contains a number that was not in the facts it was given.
"""
import json
import re
from datetime import date, datetime

from agent.core import llm, memory, slack_tools, warehouse

# ---------- verdict rules (tune here; scripts/test_detect.py shows the effect on every month) ----------
THRESHOLDS = {
    "mom_review_pct": 35.0,               # total views / unique viewers / impressions vs the prior month
    "baseline_review_pct": 45.0,          # ... vs the average of up to 6 prior months
    "airline_divergence_pp": 30.0,        # an airline's change vs the overall change, in percentage points
    "imputed_review_share": 0.05,         # estimated (imputed) data, overall
    "imputed_airline_review_share": 0.10, # estimated (imputed) data, any single airline
    "invalid_not_safe_share": 0.01,       # share of sessions with empty or invalid key values
}

VERDICT_LABELS = {
    "safe": ("🟢", "Safe to use"),
    "review": ("🟡", "Review before use"),
    "not_safe": ("🔴", "Not safe to use"),
}
STATUS_EMOJI = {"ok": "✅", "review": "⚠️", "not_safe": "🔴"}
SEVERITY = {"ok": 0, "review": 1, "not_safe": 2}
KPIS = ("views", "unique_viewers", "impressions")
KPI_LABELS = {"views": "Views", "unique_viewers": "Unique viewers", "impressions": "Impressions"}
QUALITY_COLUMNS = {
    "null_views": "empty view counts",
    "null_unique_viewers": "empty unique-viewer counts",
    "null_impressions": "empty impression counts",
    "null_content_id": "missing content IDs",
    "negative_values": "negative counts",
    "unique_above_views": "unique viewers above total views",
    "views_above_impressions": "views above impressions",
    "inverted_sessions": "sessions that end before they start",
}


# ---------- small helpers ----------
def _next_month(d: date) -> date:
    return date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def _prev_month(d: date) -> date:
    return date(d.year - (d.month == 1), (d.month - 2) % 12 + 1, 1)


def month_label(d: date) -> str:
    return f"{d:%B %Y}"


def day_label(d: date) -> str:
    return f"{d:%b} {d.day}"


def fmt(x) -> str:
    return f"{int(round(float(x))):,}"


def pct_change(cur, ref):
    if cur is None or ref is None or float(ref) == 0:
        return None
    return round(100.0 * (float(cur) - float(ref)) / float(ref), 1)


def move(p: float) -> str:
    return f"{'up' if p >= 0 else 'down'} {abs(p):.1f}%"


def plural(k: int, word: str) -> str:
    return f"{k} {word}" + ("" if k == 1 else "s")


def parse_month(value: str | None) -> date:
    """'2026-11' -> date(2026, 11, 1). No value -> the latest month in the marts."""
    if not value:
        rows = warehouse.query("select max(month_start) as m from fct_monthly_kpis")
        if not rows or rows[0]["m"] is None:
            raise RuntimeError("fct_monthly_kpis is empty. Run the dbt build first.")
        return rows[0]["m"]
    return datetime.strptime(value, "%Y-%m").date()


# ---------- the SQL checks (every number comes from here) ----------
def check_completeness(m: date, nxt: date) -> dict:
    airlines = [r["airline"] for r in warehouse.query("select distinct airline from fct_monthly_kpis order by 1")]
    missing = warehouse.query(
        """
        select a.airline, d::date as missing_date
        from (select distinct airline from fct_monthly_kpis) a
        cross join generate_series(%s::timestamp, %s::timestamp - interval '1 day', interval '1 day') d
        left join fct_daily_kpis k on k.airline = a.airline and k.flight_date = d::date
        where k.flight_date is null
        order by a.airline, d
        """,
        (m, nxt),
    )
    avg_views = {
        r["airline"]: float(r["avg_views"])
        for r in warehouse.query(
            "select airline, avg(views) as avg_views from fct_daily_kpis "
            "where flight_date >= %s and flight_date < %s group by airline",
            (m, nxt),
        )
    }
    gaps: dict[str, list[date]] = {}
    for r in missing:
        gaps.setdefault(r["airline"], []).append(r["missing_date"])
    return {
        "days_in_month": (nxt - m).days,
        "airlines": airlines,
        "gaps": [
            {
                "airline": a,
                "dates": ds,
                "estimated_missing_views": avg_views[a] * len(ds) if a in avg_views else None,
            }
            for a, ds in gaps.items()
        ],
    }


def check_duplicates(m: date, nxt: date) -> list[dict]:
    rows = warehouse.query(
        """
        select airline, count(*) as session_ids, sum(copies - 1) as extra_rows
        from (
            select airline, session_id, count(*) as copies
            from stg_sessions
            where flight_date >= %s and flight_date < %s
            group by airline, session_id
            having count(*) > 1
        ) dup
        group by airline
        order by extra_rows desc, airline
        """,
        (m, nxt),
    )
    return [
        {"airline": r["airline"], "session_ids": int(r["session_ids"]), "extra_rows": int(r["extra_rows"])}
        for r in rows
    ]


def check_quality(m: date, nxt: date) -> dict:
    r = warehouse.query(
        """
        select
            count(*) as total_rows,
            sum(case when views is null then 1 else 0 end) as null_views,
            sum(case when unique_viewers is null then 1 else 0 end) as null_unique_viewers,
            sum(case when impressions is null then 1 else 0 end) as null_impressions,
            sum(case when content_id is null then 1 else 0 end) as null_content_id,
            sum(case when views < 0 or unique_viewers < 0 or impressions < 0 then 1 else 0 end) as negative_values,
            sum(case when unique_viewers > views then 1 else 0 end) as unique_above_views,
            sum(case when views > impressions then 1 else 0 end) as views_above_impressions,
            sum(case when session_end <= session_start then 1 else 0 end) as inverted_sessions,
            sum(case when views is null or unique_viewers is null or impressions is null or content_id is null
                       or views < 0 or unique_viewers < 0 or impressions < 0
                       or unique_viewers > views or views > impressions
                       or session_end <= session_start then 1 else 0 end) as rows_with_issues
        from stg_sessions
        where flight_date >= %s and flight_date < %s
        """,
        (m, nxt),
    )[0]
    return {k: int(v or 0) for k, v in r.items()}


_KPI_SQL = """
with monthly as (
    select month_start,
           sum(views) as views, sum(unique_viewers) as unique_viewers, sum(impressions) as impressions
    from fct_monthly_kpis
    group by month_start
),
w as (
    select month_start, views, unique_viewers, impressions,
           lag(month_start) over o as prev_month,
           lag(views) over o as prev_views,
           lag(unique_viewers) over o as prev_unique_viewers,
           lag(impressions) over o as prev_impressions,
           avg(views) over b as base_views,
           avg(unique_viewers) over b as base_unique_viewers,
           avg(impressions) over b as base_impressions,
           count(*) over b as base_months
    from monthly
    window o as (order by month_start),
           b as (order by month_start rows between 6 preceding and 1 preceding)
)
select * from w where month_start = %s
"""


def check_kpis(m: date) -> dict:
    row = warehouse.query(_KPI_SQL, (m,))[0]
    out = {"base_months": int(row["base_months"] or 0), "has_prev": row["prev_views"] is not None, "kpis": {}}
    for k in KPIS:
        cur, prev, base = row[k], row[f"prev_{k}"], row[f"base_{k}"]
        out["kpis"][k] = {
            "current": int(cur),
            "previous": int(prev) if prev is not None else None,
            "baseline": int(round(float(base))) if base is not None else None,
            "mom_pct": pct_change(cur, prev),
            "baseline_pct": pct_change(cur, base),
        }
    return out


def check_imputed(m: date, nxt: date) -> dict:
    rows = warehouse.query(
        """
        select airline, count(*) as sessions,
               sum(case when is_imputed then 1 else 0 end) as imputed_sessions
        from stg_sessions
        where flight_date >= %s and flight_date < %s
        group by airline
        order by airline
        """,
        (m, nxt),
    )
    airlines = [
        {
            "airline": r["airline"],
            "sessions": int(r["sessions"]),
            "imputed_sessions": int(r["imputed_sessions"]),
            "share": int(r["imputed_sessions"]) / int(r["sessions"]),
        }
        for r in rows
    ]
    total = sum(a["sessions"] for a in airlines)
    imputed = sum(a["imputed_sessions"] for a in airlines)
    return {"overall_share": imputed / total if total else 0.0, "airlines": airlines}


def check_airline_changes(m: date, prev: date) -> dict:
    rows = warehouse.query(
        """
        select airline,
               sum(case when month_start = %s then views else 0 end) as cur_views,
               sum(case when month_start = %s then views else 0 end) as prev_views
        from fct_monthly_kpis
        where month_start in (%s, %s)
        group by airline
        order by airline
        """,
        (m, prev, m, prev),
    )
    pairs = [(r["airline"], int(r["cur_views"]), int(r["prev_views"])) for r in rows]
    pairs = [p for p in pairs if p[2] > 0]
    if not pairs:
        return {"total_pct": None, "airlines": []}
    total_pct = pct_change(sum(p[1] for p in pairs), sum(p[2] for p in pairs))
    airlines = []
    for name, cur, prv in pairs:
        p = pct_change(cur, prv)
        airlines.append({
            "airline": name, "current": cur, "previous": prv, "delta": cur - prv, "pct": p,
            "divergence": round(abs(p - total_pct), 1),
        })
    return {"total_pct": total_pct, "airlines": airlines}


def run_checks(m: date) -> dict:
    nxt, prev = _next_month(m), _prev_month(m)
    exists = warehouse.query("select count(*) as n from fct_monthly_kpis where month_start = %s", (m,))
    if not exists or int(exists[0]["n"]) == 0:
        raise ValueError(f"No data for {month_label(m)} in fct_monthly_kpis")
    return {
        "month": m,
        "prev_month": prev,
        "completeness": check_completeness(m, nxt),
        "duplicates": check_duplicates(m, nxt),
        "quality": check_quality(m, nxt),
        "kpis": check_kpis(m),
        "imputed": check_imputed(m, nxt),
        "airline_changes": check_airline_changes(m, prev),
    }


# ---------- the verdict: fixed rules, no model involved ----------
def build_findings(c: dict) -> list[dict]:
    T = THRESHOLDS
    prev = c["prev_month"]
    findings: list[dict] = []

    def add(check: str, status: str, text: str) -> None:
        findings.append({"check": check, "status": status, "text": text})

    # 1. completeness
    comp = c["completeness"]
    if comp["gaps"]:
        for g in comp["gaps"]:
            k = len(g["dates"])
            shown = ", ".join(day_label(d) for d in g["dates"][:8]) + (f" and {k - 8} more" if k > 8 else "")
            if g["estimated_missing_views"] is not None:
                est = (f" Estimated views missing: about {fmt(g['estimated_missing_views'])} "
                       "(average daily views multiplied by the missing days).")
            else:
                est = " There is no data at all for this airline in the month."
            add("Completeness", "not_safe", f"{g['airline']} has no data for {plural(k, 'day')} ({shown}).{est}")
    else:
        add("Completeness", "ok",
            f"All {len(comp['airlines'])} airlines have data for every one of the {comp['days_in_month']} days.")

    # 2. duplicates
    dup = c["duplicates"]
    if dup:
        ids = sum(d["session_ids"] for d in dup)
        extra = sum(d["extra_rows"] for d in dup)
        who = ", ".join(f"{d['airline']} ({fmt(d['extra_rows'])} extra rows)" for d in dup)
        add("Duplicates", "not_safe", f"{fmt(ids)} sessions appear more than once ({fmt(extra)} extra rows): {who}.")
    else:
        add("Duplicates", "ok", "No duplicate sessions.")

    # 3. empty or invalid values
    q = c["quality"]
    if q["rows_with_issues"] > 0:
        share = q["rows_with_issues"] / q["total_rows"]
        parts = ", ".join(f"{fmt(q[k])} {label}" for k, label in QUALITY_COLUMNS.items() if q[k])
        status = "not_safe" if share > T["invalid_not_safe_share"] else "review"
        add("Data quality", status,
            f"{fmt(q['rows_with_issues'])} of {fmt(q['total_rows'])} sessions ({share * 100:.2f}%) "
            f"have empty or invalid values: {parts}.")
    else:
        add("Data quality", "ok", f"No empty or invalid values in key columns across {fmt(q['total_rows'])} sessions.")

    # 4. totals vs history
    k = c["kpis"]
    if not k["has_prev"]:
        add("Totals vs history", "ok", "No earlier month is available for comparison.")
    else:
        flagged = []
        for key, v in k["kpis"].items():
            reasons = []
            if v["mom_pct"] is not None and abs(v["mom_pct"]) > T["mom_review_pct"]:
                reasons.append(f"{move(v['mom_pct'])} vs {month_label(prev)}")
            if v["baseline_pct"] is not None and abs(v["baseline_pct"]) > T["baseline_review_pct"]:
                reasons.append(f"{move(v['baseline_pct'])} vs the average of the {k['base_months']} prior months")
            if reasons:
                flagged.append(f"{KPI_LABELS[key]} are " + " and ".join(reasons))
        if flagged:
            add("Totals vs history", "review", "; ".join(flagged) + ".")
        else:
            add("Totals vs history", "ok",
                "Views, unique viewers and impressions are within the expected range of the prior month "
                "and of the earlier average.")

    # 5. estimated (imputed) data
    im = c["imputed"]
    over = [a for a in im["airlines"] if a["share"] > T["imputed_airline_review_share"]]
    if im["overall_share"] > T["imputed_review_share"] or over:
        text = f"Estimated (imputed) data is {im['overall_share'] * 100:.1f}% of sessions overall"
        if over:
            text += "; high for " + ", ".join(f"{a['airline']} ({a['share'] * 100:.1f}%)" for a in over)
        add("Estimated data", "review", text + ".")
    else:
        top = max(im["airlines"], key=lambda a: a["share"]) if im["airlines"] else None
        text = f"Estimated (imputed) data is {im['overall_share'] * 100:.1f}% of sessions overall"
        if top:
            text += f"; the highest is {top['airline']} at {top['share'] * 100:.1f}%"
        add("Estimated data", "ok", text + ".")

    # 6. airline-level changes (relative to the overall movement, so seasonality does not trigger it)
    ch = c["airline_changes"]
    big = [a for a in ch["airlines"] if a["divergence"] > T["airline_divergence_pp"]]
    if big:
        add("Airline-level changes", "review",
            "; ".join(
                f"{a['airline']} views are {move(a['pct'])} vs {month_label(prev)}, "
                f"while all airlines together are {move(ch['total_pct'])}"
                for a in big
            ) + ".")
    elif ch["airlines"]:
        add("Airline-level changes", "ok", "No airline moved unusually compared with the overall trend.")
    else:
        add("Airline-level changes", "ok", "No earlier month is available for comparison.")
    return findings


def verdict_of(findings: list[dict]) -> str:
    worst = max((SEVERITY[f["status"]] for f in findings), default=0)
    return {2: "not_safe", 1: "review", 0: "safe"}[worst]


def build_facts(c: dict, findings: list[dict], verdict: str) -> dict:
    prev, k = c["prev_month"], c["kpis"]
    totals = []
    for key, v in k["kpis"].items():
        line = f"{KPI_LABELS[key]}: {fmt(v['current'])}"
        parts = []
        if k["has_prev"] and v["mom_pct"] is not None:
            parts.append(f"{move(v['mom_pct'])} vs {month_label(prev)} ({fmt(v['previous'])})")
        if k["has_prev"] and v["baseline_pct"] is not None:
            parts.append(f"{move(v['baseline_pct'])} vs the average of the {k['base_months']} prior months "
                         f"({fmt(v['baseline'])})")
        totals.append(line + (" (" + ", ".join(parts) + ")" if parts else ""))

    gap_airlines = {g["airline"] for g in c["completeness"]["gaps"]}
    movers = []
    for a in sorted(c["airline_changes"]["airlines"], key=lambda a: -abs(a["delta"]))[:3]:
        movers.append(
            f"{a['airline']}: views {fmt(a['current'])} vs {fmt(a['previous'])} in {month_label(prev)} "
            f"({move(a['pct'])})" + (", and this airline has missing days" if a["airline"] in gap_airlines else "")
        )
    return {
        "month": month_label(c["month"]),
        "verdict": verdict,
        "verdict_label": VERDICT_LABELS[verdict][1],
        "airlines_in_dataset": len(c["completeness"]["airlines"]),
        "findings": findings,
        "totals": totals,
        "biggest_airline_movers": movers,
    }


# ---------- the AI narrative, with a number guard ----------
BRIEFING_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "recommended_action": {"type": "string"},
    },
    "required": ["headline", "summary", "key_points", "recommended_action"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You write the monthly data-load briefing for an inflight video viewership dataset (views, unique viewers and impressions, by airline). Readers are business and analytics colleagues. Write plain English.

You are given FACTS, computed by SQL checks and fixed rules. Follow these rules strictly:

1. Use ONLY numbers that appear in FACTS, copied exactly as written (same digits, same commas, same decimals). Never round, convert, add, subtract, average or compare numbers yourself. If you want a number that is not in FACTS, describe it in words instead. Do not number your points.
2. The verdict is already decided by fixed rules. Never contradict or soften it. not_safe means the month must not be used for reporting yet. review means it can be used only after someone checks the flagged items. safe means it can be used.
3. Mention every finding whose status is not_safe or review, naming the airlines and dates exactly as given. Say what the data shows. Never invent a cause.
4. If the verdict is safe, keep it short and say that no action is needed.
5. headline: one sentence, at most 140 characters, that starts with the verdict in words. summary: two to four sentences. key_points: two to five short strings, each one plain sentence with no bullet characters. recommended_action: one sentence on what to do next. For not_safe, say to hold reporting for this month until the data is complete and the load has been re-run.
6. No technical jargon: no SQL, no table, column or tool names."""

_NUM = re.compile(r"(?<![A-Za-z0-9])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)")


def numbers_in(text: str) -> set[float]:
    return {float(x.replace(",", "")) for x in _NUM.findall(text)}


def unsupported_numbers(brief: dict, facts_text: str) -> list[float]:
    """Numbers the model used that are not in the facts it was given."""
    used = " ".join([brief["headline"], brief["summary"], brief["recommended_action"], *brief["key_points"]])
    return sorted(numbers_in(used) - numbers_in(facts_text))


def template_brief(facts: dict) -> dict:
    """Plain, deterministic fallback when the model is unavailable or keeps breaking the number rule."""
    flagged = [f for f in facts["findings"] if f["status"] != "ok"]
    action = {
        "not_safe": "Hold reporting for this month until the issues above are fixed and the load has been re-run.",
        "review": "Have the data team review the flagged items before this month is used in reporting.",
        "safe": "No action needed.",
    }[facts["verdict"]]
    return {
        "headline": f"{facts['verdict_label']}: the {facts['month']} load.",
        "summary": " ".join(f["text"] for f in flagged[:3]) or f"All checks passed for the {facts['month']} load.",
        "key_points": [f["text"] for f in (flagged or facts["findings"])[:5]],
        "recommended_action": action,
    }


def narrate(facts: dict) -> tuple[dict, str]:
    """Returns (briefing, source) where source is 'llm' (verified) or 'template'."""
    facts_text = json.dumps(facts, ensure_ascii=False, indent=2)
    user = f"FACTS\n{facts_text}"
    for _ in range(2):
        try:
            brief = llm.structured(SYSTEM_PROMPT, user, "briefing", BRIEFING_SCHEMA)
        except Exception as e:  # noqa: BLE001
            print(f"[detect] LLM call failed: {type(e).__name__}: {e}")
            break
        bad = unsupported_numbers(brief, facts_text)
        if not bad:
            return brief, "llm"
        print(f"[detect] draft rejected, numbers not in the facts: {bad}")
        user = (f"FACTS\n{facts_text}\n\nYour previous draft used numbers that are not in FACTS: "
                f"{', '.join(str(b) for b in bad)}. Rewrite it using only numbers copied exactly from FACTS, "
                "or describe them in words.")
    return template_brief(facts), "template"


# ---------- Slack ----------
def totals_table(c: dict) -> str:
    k, prev = c["kpis"], c["prev_month"]
    head = ["", f"{c['month']:%b %Y}", f"vs {prev:%b}", f"vs avg of {k['base_months']}"]
    rows = [head]
    for key, v in k["kpis"].items():
        rows.append([
            KPI_LABELS[key],
            fmt(v["current"]),
            f"{v['mom_pct']:+.1f}%" if k["has_prev"] and v["mom_pct"] is not None else "n/a",
            f"{v['baseline_pct']:+.1f}%" if k["has_prev"] and v["baseline_pct"] is not None else "n/a",
        ])
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    return "\n".join(
        r[0].ljust(widths[0]) + "  " + "  ".join(r[i].rjust(widths[i]) for i in range(1, 4)) for r in rows
    )


def main_text(c: dict, findings: list[dict], verdict: str, brief: dict, source: str) -> str:
    emoji, label = VERDICT_LABELS[verdict]
    lines = [
        f"{emoji} *{label}: monthly data-load briefing for {month_label(c['month'])}*",
        "",
        brief["headline"],
        "",
        brief["summary"],
    ]
    if brief["key_points"]:
        lines += [""] + [f"• {p}" for p in brief["key_points"]]
    lines += [
        "",
        f"*Recommended action:* {brief['recommended_action']}",
        "",
        "```" + totals_table(c) + "```",
        " · ".join(f"{STATUS_EMOJI[f['status']]} {f['check']}" for f in findings),
        "_Every number comes from SQL checks; the AI-written text above was verified against them._"
        if source == "llm"
        else "_Every number comes from SQL checks. The AI narrative was unavailable or failed verification, "
             "so this is the standard summary._",
    ]
    return "\n".join(lines)[:3800]


def details_text(findings: list[dict]) -> str:
    T = THRESHOLDS
    lines = ["*Check details*"]
    lines += [f"{STATUS_EMOJI[f['status']]} *{f['check']}:* {f['text']}" for f in findings]
    lines += [
        "",
        f"_Verdict rules. Not safe: any missing day, any duplicate session, or more than "
        f"{T['invalid_not_safe_share'] * 100:.0f}% of sessions with invalid values. Review: any invalid value; totals "
        f"more than {T['mom_review_pct']:.0f}% from the prior month or {T['baseline_review_pct']:.0f}% from the "
        f"earlier average; estimated data above {T['imputed_review_share'] * 100:.0f}% overall or "
        f"{T['imputed_airline_review_share'] * 100:.0f}% for an airline; or an airline moving more than "
        f"{T['airline_divergence_pp']:.0f} points away from the overall trend. Otherwise safe._",
    ]
    return "\n".join(lines)[:3800]


# ---------- entry point (called by the /briefing endpoint) ----------
def handle_briefing(month: str | None = None, dag_id: str | None = None, run_id: str | None = None) -> dict | None:
    try:
        m = parse_month(month)
        c = run_checks(m)
    except Exception as e:  # noqa: BLE001
        print(f"[detect] checks failed: {type(e).__name__}: {e}")
        slack_tools.post("briefings", f"⚠️ Could not run the monthly data checks (`{type(e).__name__}`). "
                                      "Please check the warehouse.")
        return None

    findings = build_findings(c)
    verdict = verdict_of(findings)
    facts = build_facts(c, findings, verdict)
    brief, source = narrate(facts)

    main = slack_tools.post("briefings", main_text(c, findings, verdict, brief, source))
    slack_tools.post(main["channel"], details_text(findings), thread_ts=main["ts"])

    month_key = f"{m:%Y-%m}"
    incident_id = None
    if verdict != "safe":
        incident_id = memory.create_incident(
            "detect", dag_id=dag_id, run_id=run_id, task_id="post_load_briefing", category="data_quality",
            summary=brief["headline"][:300], slack_channel=main["channel"], slack_ts=main["ts"],
            diagnosis={
                "month": month_key, "verdict": verdict, "headline": brief["headline"],
                "findings": [f for f in findings if f["status"] != "ok"],
            },
        )
    else:
        for inc in memory.open_detect_incidents(month_key):
            memory.mark_resolved(inc["id"])
            if inc.get("slack_channel") and inc.get("slack_ts"):
                slack_tools.post(
                    inc["slack_channel"],
                    f"✅ *Incident #{inc['id']} resolved.* The re-run of the {month_label(m)} load passed every check.",
                    thread_ts=inc["slack_ts"], broadcast=True,
                )
    return {"month": month_key, "verdict": verdict, "source": source, "incident_id": incident_id}