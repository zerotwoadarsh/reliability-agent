"""
Synthetic Sport24-style inflight viewership generator.

Usage (from repo root):
    python data/generate.py                        # clean data
    python data/generate.py --scenario duplicates  # Scenario 2
    python data/generate.py --scenario missing_days  # Scenario 3
    python data/generate.py --scenario both
"""
import argparse
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

START = date(2026, 6, 1)
END = date(2026, 11, 30)          # 6 months; latest month = Nov 2026

# code: (airline name, size factor)
AIRLINES = {
    "AER": ("AeroNova", 1.5),
    "SKY": ("SkyBridge", 1.3),
    "PCF": ("PacificWings", 1.2),
    "GLF": ("GulfStream", 1.1),
    "DST": ("DesertJet", 1.0),
    "NRD": ("NordAir", 0.9),
    "ALP": ("AlpineAir", 0.7),
    "SVN": ("SavannaAir", 0.6),
}

# Seasonality: summer peak, autumn dip; weekends/Fridays busier
MONTH_MULT = {6: 1.10, 7: 1.25, 8: 1.30, 9: 1.00, 10: 0.90, 11: 0.85}
DOW_MULT = {0: 0.95, 1: 0.90, 2: 0.90, 3: 1.00, 4: 1.15, 5: 1.10, 6: 1.15}

BASE_SESSIONS = 7        # avg sessions per airline-day at size 1.0
BASE_VIEWS = 150         # avg views per session at scale 1.0
IMPUTED_RATE = 0.03
CONTENT_IDS = [f"C{i:03d}" for i in range(1, 41)]

# Planted failure parameters
DUP_AIRLINE, DUP_DATE = "SkyBridge", date(2026, 11, 15)
MISSING_AIRLINE = "DesertJet"
MISSING_DATES = [date(2026, 11, 12), date(2026, 11, 13)]

OUT_PATH = Path(__file__).resolve().parents[1] / "dbt_project" / "seeds" / "raw_sessions.csv"


def generate(seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    d = START
    while d <= END:
        month_mult = MONTH_MULT[d.month]
        dow_mult = DOW_MULT[d.weekday()]
        midnight = datetime.combine(d, time.min)
        for code, (name, size) in AIRLINES.items():
            scale = size * month_mult * dow_mult
            n_sessions = max(1, int(rng.poisson(BASE_SESSIONS * scale)))
            for i in range(1, n_sessions + 1):
                start = midnight + timedelta(minutes=int(rng.integers(0, 1440)))
                end = start + timedelta(minutes=int(rng.integers(15, 181)))  # some cross midnight
                views = max(1, int(rng.poisson(BASE_VIEWS * scale)))
                unique = max(1, int(views * rng.uniform(0.6, 0.9)))
                impressions = max(views, int(views * rng.uniform(1.5, 3.0)))
                rows.append({
                    "session_id": f"{code}-{d:%Y%m%d}-{i:04d}",
                    "airline": name,
                    "flight_date": d,
                    "content_id": CONTENT_IDS[int(rng.integers(0, len(CONTENT_IDS)))],
                    "session_start": start,
                    "session_end": end,
                    "views": views,
                    "unique_viewers": unique,
                    "impressions": impressions,
                    "is_imputed": bool(rng.random() < IMPUTED_RATE),
                })
        d += timedelta(days=1)
    return pd.DataFrame(rows)


def apply_scenario(df: pd.DataFrame, scenario: str) -> pd.DataFrame:
    if scenario in ("missing_days", "both"):
        mask = (df["airline"] == MISSING_AIRLINE) & df["flight_date"].isin(MISSING_DATES)
        print(f"[scenario] dropping {int(mask.sum())} rows: {MISSING_AIRLINE} on {MISSING_DATES}")
        df = df[~mask]
    if scenario in ("duplicates", "both"):
        mask = (df["airline"] == DUP_AIRLINE) & (df["flight_date"] == DUP_DATE)
        print(f"[scenario] duplicating {int(mask.sum())} rows: {DUP_AIRLINE} on {DUP_DATE}")
        df = pd.concat([df, df[mask]], ignore_index=True)
    return df


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", choices=["none", "duplicates", "missing_days", "both"], default="none")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", type=Path, default=OUT_PATH)
    args = p.parse_args()

    df = generate(args.seed)
    crossing = int((df["session_end"].dt.date != df["session_start"].dt.date).sum())
    df = apply_scenario(df, args.scenario)
    df = df.sort_values(["flight_date", "airline", "session_start"]).reset_index(drop=True)

    out = df.copy()
    out["session_start"] = out["session_start"].dt.strftime("%Y-%m-%d %H:%M:%S")
    out["session_end"] = out["session_end"].dt.strftime("%Y-%m-%d %H:%M:%S")
    out["is_imputed"] = out["is_imputed"].map({True: "true", False: "false"})

    args.out.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(args.out, index=False)

    print(f"[ok] wrote {len(out):,} rows -> {args.out}")
    print(f"[ok] scenario={args.scenario} | sessions crossing midnight (before scenario): {crossing}")
    print(df.groupby(df["flight_date"].map(lambda x: x.strftime("%Y-%m")))["views"].sum().to_string())


if __name__ == "__main__":
    main()