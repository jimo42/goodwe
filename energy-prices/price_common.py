#!/usr/bin/env python3
"""Shared helpers for the OTE / ENTSO-E day-ahead price downloaders.

VERSION = "1.0"

Changelog:
- v1.0 (2026-12-13): Local-day window and slot labels are derived from the real
  Europe/Prague calendar day, so the spring (23 h, 92 slots) and autumn
  (25 h, 100 slots) DST changes are handled. Adds token redaction and an
  atomic CSV writer.

CSV contract (unchanged): one line "HH:MM;price" per 15-minute slot, price in
EUR/MWh with a decimal comma, rows in chronological order. On the 25-hour day
the repeated hour produces duplicate HH:MM labels (in chronological order).
"""
from __future__ import annotations

import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "1.0"
TZ = ZoneInfo("Europe/Prague")
UTC = ZoneInfo("UTC")
SLOT_MINUTES = 15


def day_window(day: date) -> tuple[datetime, datetime]:
    """Return (start, end) of the local calendar day as aware UTC datetimes."""
    start = datetime.combine(day, time(0, 0), tzinfo=TZ)
    end = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=TZ)
    return start.astimezone(UTC), end.astimezone(UTC)


def expected_slots(day: date) -> int:
    """Number of 15-minute slots in the local day: 92, 96 or 100."""
    start, end = day_window(day)
    return int((end - start).total_seconds() // (SLOT_MINUTES * 60))


def slot_labels(day: date) -> list[str]:
    """Local wall-clock HH:MM label of every slot of the day, chronologically."""
    start, _ = day_window(day)
    return [
        (start + timedelta(minutes=SLOT_MINUTES * i)).astimezone(TZ).strftime("%H:%M")
        for i in range(expected_slots(day))
    ]


def format_price(value) -> str:
    """Format a price as EUR/MWh with two decimals and a decimal comma."""
    return f"{float(str(value).replace(',', '.')):.2f}".replace(".", ",")


def render_csv(day: date, prices: dict[int, str]) -> list[str]:
    """Render CSV lines; `prices` maps 1-based slot position to a formatted price."""
    labels = slot_labels(day)
    missing = [pos for pos in range(1, len(labels) + 1) if pos not in prices]
    if missing:
        raise ValueError(f"price data incomplete for {day}, missing positions: {missing[:10]}")
    extra = sorted(pos for pos in prices if pos < 1 or pos > len(labels))
    if extra:
        raise ValueError(f"unexpected positions for {day} ({len(labels)} slots): {extra[:10]}")
    return [f"{label};{prices[pos]}\n" for pos, label in enumerate(labels, start=1)]


def write_csv_atomic(path: Path, lines: list[str]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)


def redact(text: str, secret: str = "") -> str:
    """Remove an API token (and any securityToken= query value) from a message."""
    if secret:
        text = text.replace(secret, "***")
    return re.sub(r"(securityToken=)[^&\s'\"]+", r"\1***", text)


def main(argv: list[str]) -> int:
    """CLI used by download-prices.sh: `price_common.py slots YYYY-MM-DD`."""
    if len(argv) == 3 and argv[1] == "slots":
        try:
            print(expected_slots(datetime.strptime(argv[2], "%Y-%m-%d").date()))
        except ValueError:
            return 1
        return 0
    print("Usage: price_common.py slots YYYY-MM-DD", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
