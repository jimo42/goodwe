"""Shared user-facing estimate of the grid cost of a planned EV charging window.

VERSION = "1.0"

Changelog:
- v1.0 (2026-12-07): Extracted from whatsapp_request_worker.py so the planner
  can add the estimated price to "EV schedule changed" notifications using
  exactly the same calculation as the initial request confirmation.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.astimezone()
    return dt


def slot_ev_grid_kwh(slot: dict[str, Any]) -> float:
    """Estimate how much planned EV energy is imported from grid in one slot.

    Planned forecast stores aggregate slot flows, not an explicit `grid_to_ev`
    variable.  For the user-facing estimate we treat PV as free and allocate it
    to non-EV load first; the remaining EV energy is priced at the slot import
    tariff.  This keeps the value close to the actual bill while avoiding
    charging for PV self-consumption.
    """

    ev_kwh = max(0.0, _float_or_none(slot.get("ev_load_kwh")) or 0.0)
    if ev_kwh <= 0.0:
        return 0.0
    grid_import = max(0.0, _float_or_none(slot.get("grid_import_kwh")) or 0.0)
    pv = max(0.0, _float_or_none(slot.get("pv_estimate_kwh")) or 0.0)
    non_ev_load = max(
        0.0,
        (_float_or_none(slot.get("fixed_load_kwh")) or 0.0)
        + (_float_or_none(slot.get("pool_load_kwh")) or 0.0)
        + (_float_or_none(slot.get("additional_load_kwh")) or 0.0)
        + (_float_or_none(slot.get("boiler_hard_kwh")) or 0.0)
        + (_float_or_none(slot.get("boiler_opportunistic_kwh")) or 0.0),
    )
    pv_available_for_ev = max(0.0, pv - non_ev_load)
    estimated_grid_ev = max(0.0, ev_kwh - pv_available_for_ev)
    return min(ev_kwh, grid_import, estimated_grid_ev)


def estimate_ev_planned_cost_czk(forecast: Any, start: Any, end: Any) -> int | None:
    """Return the rounded estimated grid cost in CZK, or None if it cannot be priced."""

    if not isinstance(forecast, dict) or not start or not end:
        return None
    start_dt = _parse_dt(start)
    end_dt = _parse_dt(end)
    if start_dt is None or end_dt is None:
        return None
    total = 0.0
    priced = False
    for slot in forecast.get("slots", []):
        if not isinstance(slot, dict):
            continue
        slot_start = _parse_dt(slot.get("slot_start"))
        if slot_start is None or not (start_dt <= slot_start < end_dt):
            continue
        price = _float_or_none(slot.get("import_price_czk_kwh"))
        if price is None:
            continue
        ev_grid_kwh = slot_ev_grid_kwh(slot)
        if ev_grid_kwh <= 0.0:
            continue
        total += ev_grid_kwh * price
        priced = True
    return int(round(total)) if priced else None
