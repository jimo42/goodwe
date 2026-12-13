#!/usr/bin/env python3
"""Download ENTSO-E day-ahead 15-minute prices (CZ bidding zone) for one local day.

VERSION = "2.0"

Changelog:
- v2.0 (2026-12-13): Fix one-day shift and DST handling.
  * The request window is the real Europe/Prague calendar day converted to UTC
    (was: local midnight minus a fixed 2 hours, which is only correct in summer;
    in winter it returned the previous day, so every *_check.csv since the
    clock change on 2026-10-25 held the previous day's prices).
  * Only the day-ahead series is used (contract_MarketAgreement.Type=A01);
    without it ENTSO-E also returns intraday A07 series that overwrote the
    day-ahead prices.
  * Positions omitted by ENTSO-E are carried forward from the previous
    position (ENTSO-E curve type A03 omits a point when the price is unchanged);
    verified against OTE on normal and DST days.
  * The expected slot count and labels follow the real day (92 / 96 / 100).
  * The security token is never printed.
  Optional second argument selects the output directory.
- v1.0: first version.

Usage: getPricesFromENTSOE.py YYYY-MM-DD [OUTDIR]   (writes YYYY-MM-DD_check.csv)
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

import price_common

VERSION = "2.0"
TOKEN_FILE = "/home/automatization/goodwe/conf/entsoe-token"
EIC_CZ = "10YCZ-CEPS-----N"
DAY_AHEAD = "A01"


def _text(element: Optional[ET.Element]) -> str:
    return "" if element is None or element.text is None else element.text.strip()


def parse_prices(xml_bytes: bytes, expected: int) -> dict[int, str]:
    """Return {position: formatted price} for the day-ahead PT15M series."""
    root = ET.fromstring(xml_bytes)
    root_name = root.tag.split("}", 1)[-1]
    if root_name == "Acknowledgement_MarketDocument":
        reasons = []
        for reason in root.findall(".//{*}Reason"):
            code = _text(reason.find("{*}code"))
            text = _text(reason.find("{*}text"))
            reasons.append(f"{code} {text}".strip())
        reason_msg = "; ".join(reasons) if reasons else "without reason text"
        raise ValueError(f"ENTSO-E returned acknowledgement instead of prices: {reason_msg}")

    best: dict[int, str] = {}
    for series in root.findall(".//{*}TimeSeries"):
        agreement = _text(series.find("{*}contract_MarketAgreement.type"))
        if agreement and agreement != DAY_AHEAD:
            continue
        for period in series.findall("{*}Period"):
            if _text(period.find("{*}resolution")) != "PT15M":
                continue
            prices: dict[int, str] = {}
            for point in period.findall("{*}Point"):
                position_text = _text(point.find("{*}position"))
                price_text = _text(point.find("{*}price.amount"))
                if position_text and price_text:
                    prices[int(position_text)] = price_common.format_price(price_text)
            if len(prices) > len(best):
                best = prices

    if not best:
        raise ValueError("ENTSO-E response contains no day-ahead PT15M price points")

    # Curve type A03: a position is omitted when its price equals the previous one.
    filled: dict[int, str] = {}
    last: Optional[str] = None
    for position in range(1, expected + 1):
        if position in best:
            last = best[position]
        if last is None:
            raise ValueError("ENTSO-E series does not start at position 1")
        filled[position] = last
    return filled


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print("Usage: getPricesFromENTSOE.py YYYY-MM-DD [OUTDIR]", file=sys.stderr)
        return 1

    try:
        token = Path(TOKEN_FILE).read_text(encoding="utf-8").strip()
    except Exception as exc:
        print(f"Error while reading the ENTSO-E token file: {type(exc).__name__}", file=sys.stderr)
        return 1

    try:
        day = datetime.strptime(argv[1], "%Y-%m-%d").date()
    except ValueError:
        print("Wrong date, use format YYYY-MM-DD", file=sys.stderr)
        return 1

    start_utc, end_utc = price_common.day_window(day)
    params = {
        "securityToken": token,
        "documentType": "A44",
        "in_Domain": EIC_CZ,
        "out_Domain": EIC_CZ,
        "periodStart": start_utc.strftime("%Y%m%d%H%M"),
        "periodEnd": end_utc.strftime("%Y%m%d%H%M"),
        "contract_MarketAgreement.Type": DAY_AHEAD,
    }

    try:
        response = requests.get("https://web-api.tp.entsoe.eu/api", params=params, timeout=30)
        response.raise_for_status()
        expected = price_common.expected_slots(day)
        prices = parse_prices(response.content, expected)
        lines = price_common.render_csv(day, prices)
    except Exception as exc:
        message = price_common.redact(f"{type(exc).__name__}: {exc}", token)
        print(f"Error while fetching ENTSO-E prices for {argv[1]}: {message}", file=sys.stderr)
        return 2

    out_path = Path(argv[2] if len(argv) == 3 else ".") / f"{day}_check.csv"
    price_common.write_csv_atomic(out_path, lines)
    print(f"Done: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
