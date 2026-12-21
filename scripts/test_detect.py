"""Phase 5 checks.
Run from the repo root:  python -m scripts.test_detect             (offline rules + live month-by-month dry run)
                         python -m scripts.test_detect --offline   (rules only, no warehouse)
                         python -m scripts.test_detect --llm       (also writes the real briefing for the latest month; no Slack)"""
import copy
import sys
from datetime import date

from agent.modules import detect

passed = failed = 0


def check(name, cond):
    global passed, failed
    ok = bool(cond)
    passed += ok
    failed += not ok
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")


AIRLINES = ["AeroNova", "SkyBridge", "PacificWings", "GulfStream", "DesertJet", "NordAir", "AlpineAir", "SavannaAir"]


def clean() -> dict:
    def kpi(cur, prev, base, mom, basep):
        return {"current": cur, "previous": prev, "baseline": base, "mom_pct": mom, "baseline_pct": basep}

    return {
        "month": date(2026, 11, 1),
        "prev_month": date(2026, 10, 1),
        "completeness": {"days_in_month": 30, "airlines": AIRLINES, "gaps": []},
        "duplicates": [],
        "quality": {"total_rows": 1800, "rows_with_issues": 0, **{k: 0 for k in detect.QUALITY_COLUMNS}},
        "kpis": {"base_months": 5, "has_prev": True, "kpis": {
            "views": kpi(258474, 285044, 344826, -9.3, -25.0),
            "unique_viewers": kpi(190000, 210000, 255000, -9.5, -25.5),
            "impressions": kpi(520000, 570000, 690000, -8.8, -24.6),
        }},
        "imputed": {"overall_share": 0.031, "airlines": [
            {"airline": a, "sessions": 200, "imputed_sessions": 6, "share": 0.03} for a in AIRLINES]},
        "airline_changes": {"total_pct": -9.3, "airlines": [
            {"airline": a, "current": 30000, "previous": 33000, "delta": -3000, "pct": -9.1, "divergence": 0.2}
            for a in AIRLINES]},
    }


def verdict(c) -> str:
    return detect.verdict_of(detect.build_findings(c))


def texts(c) -> str:
    return " ".join(f["text"] for f in detect.build_findings(c))


def part_a():
    print("--- Part A: rules (offline) ---")
    c = clean()
    check("clean month is safe", verdict(c) == "safe")

    c = clean()
    c["completeness"]["gaps"] = [{"airline": "DesertJet", "dates": [date(2026, 11, 12), date(2026, 11, 13)],
                                  "estimated_missing_views": 1712.4}]
    check("missing days -> not_safe", verdict(c) == "not_safe")
    check("missing days named with dates and an estimate",
          all(s in texts(c) for s in ("DesertJet", "Nov 12", "Nov 13", "2 days", "1,712")))

    c = clean()
    c["duplicates"] = [{"airline": "SkyBridge", "session_ids": 31, "extra_rows": 31}]
    check("duplicate sessions -> not_safe", verdict(c) == "not_safe")

    c = clean()
    c["quality"].update(rows_with_issues=5, null_views=5)
    check("a few invalid rows -> review", verdict(c) == "review")
    c["quality"].update(rows_with_issues=36, null_views=36)
    check("more than 1% invalid rows -> not_safe", verdict(c) == "not_safe")

    c = clean()
    c["kpis"]["kpis"]["views"]["mom_pct"] = -50.0
    check("big drop vs prior month -> review", verdict(c) == "review" and "Views are down 50.0%" in texts(c))
    c = clean()
    c["kpis"]["kpis"]["impressions"]["baseline_pct"] = 60.0
    check("big jump vs the earlier average -> review", verdict(c) == "review")

    c = clean()
    c["imputed"]["overall_share"] = 0.08
    check("high imputed share -> review", verdict(c) == "review")
    c = clean()
    c["imputed"]["airlines"][2]["share"] = 0.14
    check("one airline with high imputed share -> review", verdict(c) == "review" and "PacificWings" in texts(c))

    c = clean()
    c["airline_changes"]["airlines"][5].update(pct=-48.0, divergence=38.7)
    check("airline diverging from the trend -> review", verdict(c) == "review" and "NordAir" in texts(c))

    c = clean()
    c["kpis"]["has_prev"] = False
    c["kpis"]["base_months"] = 0
    for v in c["kpis"]["kpis"].values():
        v.update(previous=None, baseline=None, mom_pct=None, baseline_pct=None)
    c["airline_changes"] = {"total_pct": None, "airlines": []}
    check("first month (nothing to compare) is safe", verdict(c) == "safe")
    check("first month facts and table build", detect.build_facts(c, detect.build_findings(c), "safe")["totals"]
          and "n/a" in detect.totals_table(c))

    c = clean()
    c["completeness"]["gaps"] = [{"airline": "DesertJet", "dates": [date(2026, 11, 12)], "estimated_missing_views": None}]
    c["kpis"]["kpis"]["views"]["mom_pct"] = -50.0
    check("not_safe wins over review", verdict(c) == "not_safe")
    check("airline missing the whole month is described", "no data at all" in texts(c))

    print("\n--- number guard ---")
    facts_text = "Views: 258,474 (down 9.3% vs October 2026). DesertJet has no data for 2 days (Nov 12, Nov 13)."
    good = {"headline": "Not safe to use: November 2026.", "summary": "Views are 258,474, down 9.3%.",
            "key_points": ["DesertJet is missing 2 days: November 12 and 13."], "recommended_action": "Hold reporting."}
    check("numbers copied from the facts pass", detect.unsupported_numbers(good, facts_text) == [])
    bad = dict(good, summary="Views are 258,474, down 9.4%.")
    check("a changed number is caught", detect.unsupported_numbers(bad, facts_text) == [9.4])
    bad2 = dict(good, key_points=["About 3 thousand views are missing."])
    check("an invented number is caught", detect.unsupported_numbers(bad2, facts_text) == [3.0])
    named = dict(good, summary="Sport24 views are 258,474.")
    check("digits inside a name are ignored", detect.unsupported_numbers(named, facts_text) == [])

    print("\n--- helpers ---")
    check("month helpers wrap the year", detect._next_month(date(2026, 12, 1)) == date(2027, 1, 1)
          and detect._prev_month(date(2026, 1, 1)) == date(2025, 12, 1)
          and detect._prev_month(date(2026, 3, 1)) == date(2026, 2, 1))
    check("pct_change", detect.pct_change(90, 100) == -10.0 and detect.pct_change(5, 0) is None
          and detect.pct_change(None, 3) is None)
    for v in ("safe", "review", "not_safe"):
        c = clean()
        if v == "review":
            c["kpis"]["kpis"]["views"]["mom_pct"] = -50.0
        if v == "not_safe":
            c["duplicates"] = [{"airline": "SkyBridge", "session_ids": 3, "extra_rows": 3}]
        f = detect.build_findings(c)
        facts = detect.build_facts(c, f, detect.verdict_of(f))
        tb = detect.template_brief(facts)
        check(f"template briefing is complete and numeric-safe ({v})",
              set(tb) == {"headline", "summary", "key_points", "recommended_action"}
              and detect.unsupported_numbers(tb, __import__("json").dumps(facts)) == [])


def part_b(with_llm: bool):
    from agent.core import warehouse
    print("\n--- Part B: live dry run, every month (no Slack, no AI) ---")
    months = [r["month_start"] for r in warehouse.query("select distinct month_start from fct_monthly_kpis order by 1")]
    latest = None
    for m in months:
        c = detect.run_checks(m)
        f = detect.build_findings(c)
        v = detect.verdict_of(f)
        views = c["kpis"]["kpis"]["views"]
        print(f"{m:%b %Y}: {v:8} | views {views['current']:>9,} | vs prior {views['mom_pct']} | vs avg {views['baseline_pct']}")
        for x in f:
            if x["status"] != "ok":
                print(f"    {x['status']}: {x['text']}")
        latest = (c, f, v)
    if with_llm and latest:
        c, f, v = latest
        facts = detect.build_facts(c, f, v)
        brief, source = detect.narrate(facts)
        print(f"\n--- AI briefing for {detect.month_label(c['month'])} (source: {source}) ---")
        print(detect.main_text(c, f, v, brief, source))


if __name__ == "__main__":
    part_a()
    if "--offline" not in sys.argv:
        part_b("--llm" in sys.argv)
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)