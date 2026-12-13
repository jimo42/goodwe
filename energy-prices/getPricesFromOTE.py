#!/usr/bin/env python3
"""Download OTE day-ahead 15-minute prices for one local day.

VERSION = "2.0"

Changelog:
- v2.0 (2026-12-13): DST-safe. The expected number of slots and the HH:MM label
  of every position come from the real Europe/Prague day (92 / 96 / 100 slots);
  before, exactly 96 positions were required, so the 23-hour day was rejected
  and the 25-hour day was cut to 96 rows with wrong labels after 03:00.
  Optional second argument selects the output directory.
- v1.0: first version.

Usage: getPricesFromOTE.py YYYY-MM-DD [OUTDIR]   (writes YYYY-MM-DD.csv)
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

import price_common

VERSION = "2.0"
OTE_URL = "https://www.ote-cr.cz/pw-data/chart-data/01"


def _select_price_line(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data_lines = payload.get("data", {}).get("dataLine", [])
    if not isinstance(data_lines, list):
        raise ValueError("OTE JSON does not contain data.dataLine list")

    candidates = []
    for line in data_lines:
        if not isinstance(line, dict):
            continue
        title = str(line.get("title") or "")
        tooltip = str(line.get("tooltip") or "")
        use_y2 = bool(line.get("useY2"))
        points = line.get("point")
        if not isinstance(points, list):
            continue
        label = f"{title} {tooltip}".lower()
        if "15min" in label and "cena" in label and not use_y2:
            candidates.append(points)

    if not candidates:
        raise ValueError("OTE JSON does not contain a 15min price line")
    # Keep deterministic behaviour; all current OTE payloads contain exactly one.
    return candidates[0]


def fetch_ote_prices(day_text: str) -> list[str]:
    day = datetime.strptime(day_text, "%Y-%m-%d").date()
    response = requests.get(
        OTE_URL,
        params={"report_date": day_text, "time_resolution": "PT15M", "language": "cs"},
        timeout=30,
        headers={"User-Agent": "goodwe-price-fetch/1.0"},
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("OTE response is not a JSON object")

    by_position: dict[int, str] = {}
    for point in _select_price_line(payload):
        if isinstance(point, dict):
            by_position[int(point["x"])] = price_common.format_price(point["y"])
    return price_common.render_csv(day, by_position)


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print("Usage: getPricesFromOTE.py YYYY-MM-DD [OUTDIR]", file=sys.stderr)
        return 1
    day = argv[1]
    try:
        lines = fetch_ote_prices(day)
    except Exception as exc:
        print(f"Error while fetching OTE prices for {day}: {exc}", file=sys.stderr)
        return 2

    out_path = Path(argv[2] if len(argv) == 3 else ".") / f"{day}.csv"
    price_common.write_csv_atomic(out_path, lines)
    print(f"Done: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
