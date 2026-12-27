"""Fetch 5+ years of TradingView economic calendar events (2021-01 -> 2026-12) and pack into data_cache/calendar.parquet."""
from __future__ import annotations

import datetime as dt
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.data.calendar import _fetch_month, _month_iter


def main() -> None:
    packed = ROOT / "data_cache" / "calendar.parquet"
    existing = pd.read_parquet(packed) if packed.exists() else pd.DataFrame()
    print(f"Existing calendar.parquet: {len(existing)} rows ({existing['t'].min() if len(existing) else 'none'} -> {existing['t'].max() if len(existing) else 'none'})", flush=True)

    # Fetch 2021-01 through 2024-11 (plus 2026-12 refresh if needed; 2024-12..2026-12 already packed)
    months = list(_month_iter(dt.date(2021, 1, 1), dt.date(2024, 11, 30)))
    print(f"Fetching {len(months)} months (2021-01 -> 2024-11) from TradingView economic calendar...", flush=True)

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_fetch_month, y, m): (y, m) for y, m in months}
        done = 0
        for fut in as_completed(futs):
            y, m = futs[fut]
            evs = fut.result()
            rows.extend(evs)
            done += 1
            if done % 12 == 0 or done == len(months):
                print(f"  {done}/{len(months)} months fetched (total new rows: {len(rows)})", flush=True)

    new_df = pd.DataFrame(rows, columns=["id", "date", "country", "currency", "importance", "title", "category"])
    new_df["t"] = pd.to_datetime(new_df["date"], utc=True)
    new_df["importance"] = new_df["importance"].fillna(-1).astype("int64")

    combined = pd.concat([new_df, existing], ignore_index=True) if len(existing) else new_df
    combined = combined.drop_duplicates("id").sort_values("t").reset_index(drop=True)
    combined["importance"] = combined["importance"].astype("int64")

    tmp = packed.with_suffix(".parquet.tmp")
    combined.to_parquet(tmp, index=False, compression="zstd")
    tmp.replace(packed)

    print(f"\nSaved {packed} ({packed.stat().st_size:,} bytes): {len(combined):,} rows ({combined['t'].min()} -> {combined['t'].max()})")
    print("Rows per year:")
    for yr, cnt in combined["t"].dt.year.value_counts().sort_index().items():
        print(f"  {yr}: {cnt:,} events")


if __name__ == "__main__":
    main()
