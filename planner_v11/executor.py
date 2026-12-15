#!/usr/bin/env python3
"""
 executor.py v11 - produkční taktická 5min vrstva nad `forecast_48h.json`.

Autoritativní zdroje:
  - ARCHITECTURE_DESIGN_v10_FINAL.md sekce 2.2, 12, 13, 15.2, 19.
  - CONTROL_LOGIC_SPEC_v10.yaml sekce `executor`, `files`, `failsafe`.
  - SERVER_IMPLEMENTATION_GUIDE_v10.md sekce 8/9/15/16.

 Rozsah této verze:
   - Baterie: vlastní všechny čtyři ECO kanály jako rolling kvarteto 15min
     oken. Zápis je celoblokový, s read-backem všech čtyř bloků.
  - Bojlerový target je omezen plánem, write gate, fail-safe stavem a fázovým
    headroomem. Low-level relay write/read-back adaptér existuje v `lib.relay`
    a executor jej zavolá pouze po vypnutí DRY_RUN a zapnutí `boiler_write_enabled`.
  - Export limit se nezapisuje; dle v10 guide zůstává vlastníkem stávající
    `check-power-out.sh`, executor jej v této verzi pouze reportuje.

 Fail-safe princip: hard request je povinné minimum; opportunistic target může
     realtime ekonomika rozšířit jen při bezpečném fázovém headroomu.

Changelog:
- v3.6 (2026-12-15): A running synthetic EV session is rebound to a real request that arrives
  later (`ev_session` 1.7); if the already delivered energy covers the request, the request
  is marked completed while charging continues.
- v3.5 (2026-10-23): Store numeric EV completion price and delivered energy
  as dedicated JSONL fields for downstream processing.
- v3.4 (2026-10-23): Reconstruct closed EV session grid cost from timestamped
  wallbox/GoodWe samples and actual historical spot prices when forecast slots
  no longer cover the session.
- v3.3 (2026-10-19): Atomically create an idempotent continuation request
  when an EV session leaves a material request shortfall.
- v3.2 (2026-10-05): Report EV completion alerts as shortfall when the
  closed session still misses a significant amount, and mark requests complete
  using the same tolerated-shortfall threshold as planner.
- v3.1 (2026-09-04): Split significant SoC deviation thresholds (+20/-10),
  alert when planned EV/additional loads are not detected within 15 minutes,
  and replan on EV charge end unless a regular planner run is within ±10 min.
- v3.0 (2026-08-23): Surface fail-closed probe prerequisites explicitly and
  allow a confirmed probe to advance by one further phase in the next cycle.
- v2.9 (2026-08-15): Add persisted, read-only-gated zero-export boiler
  probe-and-observe. It adds one phase at most, then accepts or rolls it back
  only after a fresh five-minute measurement window.
- v2.8 (2026-08-07): Persist direct-wallbox EV charging sessions, bind user or
  synthetic targets, and trigger idempotent detached replans at start/closure.
- v2.7 (2026-08-06): Raise the SoC deviation alert threshold to 15 percentage
  points and report direction in a concise human-readable one-line message.
- v2.6 (2026-08-03): Pass confirmed boiler telemetry/ledger context into live
  load detectors so relay-controlled boiler phases are not misclassified as
  `unexpected_load` during active heating.
- v2.5 (2026-08-03): Map HOLD to minimum ECO charge (-1 %) with 100 % SoC
  target instead of 0 % discharge. Real inverter test showed 0 % does not
  prevent self-use discharge, while charge 1 % approximates hold with about
  tens of watts.
- v2.4 (2026-08-03): Program ECO channels as merged active segments only;
  skip load-following DISCHARGE_TO_LOAD/SELF_USE slots instead of writing
  disabled 15-minute windows, so upcoming HOLD/charge/grid-discharge windows
  are visible and active in the inverter UI.
- v2.3 (2026-08-03): Prevent GoodWe ECO schedule blocks from crossing local
  midnight; the last 15-minute slot of a day is truncated to 23:59 to avoid
  inverter `ILLEGAL DATA VALUE` on 23:45-00:00 windows.
- v2.1 (2026-08-02): Production v11: explicit user-approved real device
  writes; HOLD is an enabled ECO slot with power_pct=0 and soc_pct=0.
- v1.5 (2026-07-27): Read relay `/98` health before every boiler decision,
  including DRY_RUN/no-change cycles; block a real relay write when unavailable.
- v1.4 (2026-07-24): Send deduplicated notify_admins alerts for inverter read
  failures, invalid/stale forecasts, relay read-back failures and active
  unexpected loads.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import planner as planner_module
from lib import alerting, boiler_state, detectors, economics, ev_session, inverter_client, request_store, telemetry, wallbox_client
from lib.config import Config, ConfigError, load_config
from lib import prices as price_data


SCHEMA_VERSION = 10
VERSION = "3.6"
MODEL_VERSION = "11-executor-v1"

PLANNER_DIR = Path(__file__).resolve().parent
STATE_DIR = PLANNER_DIR / "state"
DEFAULT_CONFIG_PATH = PLANNER_DIR / "config.toml"
FORECAST_PATH = STATE_DIR / "forecast_48h.json"
RUNTIME_STATE_PATH = STATE_DIR / "runtime_state.json"
STATE_HISTORY_PATH = STATE_DIR / "state_history.jsonl"
EV_CHARGING_COMPLETION_LOG_PATH = STATE_DIR / "ev_charging_completion_log.jsonl"
DETECTED_LOADS_PATH = STATE_DIR / "detected_loads.json"
ALERT_STATE_PATH = STATE_DIR / "alert_state.json"
ECO_PLAN_STATE_PATH = STATE_DIR / "eco_plan_state.json"
DEVICE_FAILURE_STATE_PATH = STATE_DIR / "device_failure_state.json"
BOILER_CONTROL_STATE_PATH = STATE_DIR / "boiler_control_state.json"
EV_SESSION_STATE_PATH = STATE_DIR / "ev_session_state.json"
REQUESTS_PATH = STATE_DIR / "requests.json"
PLANNER_REPLAN_LOG_PATH = PLANNER_DIR.parent / "logs" / "planner_v11.log"

PHASE_ORDER = ("L1", "L2", "L3")
SOC_DEVIATION_ABOVE_THRESHOLD_PCT_POINTS = 20.0
SOC_DEVIATION_BELOW_THRESHOLD_PCT_POINTS = 10.0
PLANNED_LOAD_MISSING_GRACE_MINUTES = 15.0
EV_CLOSE_REPLAN_REGULAR_CRON_INTERVAL_MINUTES = 60.0
EV_CLOSE_REPLAN_REGULAR_CRON_ANCHOR_MINUTE = 7.0
EV_CLOSE_REPLAN_REGULAR_CRON_TOLERANCE_MINUTES = 10.0
PHASE_CURRENT_KEYS = {
    "L1": ("igrid1", "meter_active_power1"),
    "L2": ("igrid2", "meter_active_power2"),
    "L3": ("igrid3", "meter_active_power3"),
}
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def log(message: str, *, verbose: bool = True) -> None:
    if verbose:
        print(f"[{datetime.now().isoformat(timespec='seconds')}] {message}")


def atomic_write_json(path: Path, payload: dict) -> None:
    planner_module.atomic_write_json(path, payload)


def read_json(path: Path, default: Any) -> Any:
    return planner_module.read_json(path, default)


def parse_iso_datetime(value: str, tz: ZoneInfo) -> datetime:
    return planner_module.parse_iso_datetime(value, tz)


def append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, sort_keys=True)
        f.write("\n")


def read_recent_history(path: Path, max_records: int = 12) -> list[dict]:
    """Read the last runtime history records without requiring external tools."""
    if max_records <= 0:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-max_records:]
    except OSError:
        return []
    out: list[dict] = []
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def _float_or_none(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _slot_ev_grid_kwh(slot: dict) -> float:
    """Estimate grid-supplied EV kWh in one forecast slot.

    The optimizer output contains aggregate import/export and planned EV load,
    but not an explicit `grid_to_ev` flow.  For cost reporting we count PV as
    free and allocate it to non-EV loads first; any EV remainder is priced using
    the slot import tariff.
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


def _historical_ev_session_cost_czk(
    session_state: dict, cfg: Config, history_path: Path = STATE_HISTORY_PATH,
    prices_dir: str = price_data.paths.PRICES_DIR,
) -> Optional[int]:
    """Reconstruct EV grid cost from persisted wallbox, GoodWe and actual-price samples."""
    session_id = session_state.get("session_id")
    delivered = _float_or_none(session_state.get("delivered_kwh"))
    tz = ZoneInfo(cfg.system.timezone)
    start = _parse_optional_datetime(session_state.get("started_at"), tz)
    end = _parse_optional_datetime(
        session_state.get("closed_at") or session_state.get("last_active_at"), tz,
    )
    if not session_id or delivered is None or delivered <= 0 or start is None or end is None or end <= start:
        return None

    samples: list[tuple[datetime, float, float, float, float, float]] = []
    try:
        with open(history_path, "r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                session = record.get("ev_charging_session", {})
                if not isinstance(session, dict) or session.get("session_id") != session_id:
                    continue
                wallbox = record.get("detected_loads", {}).get("ev", {}).get("wallbox", {})
                live = record.get("live_state", {})
                try:
                    timestamp = datetime.fromisoformat(record["ts"])
                    energy = float(wallbox["charging_energy_kwh"])
                    ev_kw = float(wallbox["charging_power_w"]) / 1000.0
                    house_kw = float(live["house_consumption"]) / 1000.0
                    pv_kw = (float(live.get("ppv1", 0) or 0) + float(live.get("ppv2", 0) or 0)) / 1000.0
                    grid_kw = -float(live["meter_active_power_total"]) / 1000.0
                except (KeyError, TypeError, ValueError):
                    continue
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=tz)
                timestamp = timestamp.astimezone(tz)
                if start <= timestamp <= end and energy >= 0 and ev_kw >= 0:
                    samples.append((timestamp, energy, ev_kw, house_kw, pv_kw, grid_kw))
    except OSError:
        return None

    samples.sort(key=lambda sample: sample[0])
    if len(samples) < 2:
        return None
    energy_covered = 0.0
    cost = 0.0
    priced_energy = 0.0
    prices_by_day: dict = {}
    e = cfg.economics
    for left, right in zip(samples, samples[1:]):
        t0, energy0, ev0, house0, pv0, grid0 = left
        t1, energy1, ev1, house1, pv1, grid1 = right
        delta = energy1 - energy0
        elapsed = (t1 - t0).total_seconds()
        if delta < -0.001 or elapsed <= 0:
            continue
        if delta <= 0:
            continue
        if elapsed > 10 * 60:
            return None
        if delta > 0.5:
            return None
        if min(ev0, ev1) < 0.02:
            if delta <= 0.02:
                continue
            return None
        energy_covered += delta
        midpoint = t0 + (t1 - t0) / 2
        day_prices = prices_by_day.get(midpoint.date())
        if day_prices is None:
            day_prices = price_data.load_actual_day_prices(midpoint.date(), prices_dir)
            if day_prices is None:
                return None
            prices_by_day[midpoint.date()] = day_prices
        slot_minute = (midpoint.hour * 60 + midpoint.minute) // 15 * 15
        spot = day_prices.get(f"{slot_minute // 60:02d}:{slot_minute % 60:02d}")
        if spot is None:
            return None

        ev_kw = (ev0 + ev1) / 2
        other_load_kw = max(0.0, (house0 + house1) / 2 - ev_kw)
        pv_kw = max(0.0, (pv0 + pv1) / 2)
        net_import_kw = max(0.0, (grid0 + grid1) / 2)
        ev_grid_kw = min(ev_kw, max(0.0, net_import_kw - max(0.0, other_load_kw - pv_kw)))
        grid_kwh = delta * ev_grid_kw / ev_kw if ev_kw > 0 else 0.0
        import_price = economics.import_cost_czk_per_kwh(spot, cfg)
        cost += grid_kwh * import_price
        priced_energy += delta

    # Do not report a partial reconstruction as the price for the full session.
    tolerance = max(0.15, delivered * 0.03)
    if abs(energy_covered - delivered) > tolerance or abs(priced_energy - energy_covered) > 0.001:
        return None
    return int(round(cost * delivered / energy_covered)) if energy_covered > 0 else None


def estimate_ev_session_cost_czk(
    session_state: dict, forecast_doc: Optional[dict], cfg: Config,
    history_path: Path = STATE_HISTORY_PATH,
    prices_dir: str = price_data.paths.PRICES_DIR,
) -> Optional[int]:
    """Estimate final grid cost of a closed EV session in CZK.

    Prefer the session's accepted window against the current forecast.  If the
    forecast no longer covers the old session, fall back to the final delivered
    kWh times the average import price in the accepted window.  The fallback is
    intentionally approximate, but stable enough for monthly bookkeeping.
    """

    if not isinstance(session_state, dict):
        return None
    forecast_slots = forecast_doc.get("slots", []) if isinstance(forecast_doc, dict) else []
    tz = ZoneInfo(cfg.system.timezone)
    start = _parse_optional_datetime(session_state.get("started_at") or session_state.get("accepted_window_start"), tz)
    end = _parse_optional_datetime(session_state.get("closed_at") or session_state.get("last_active_at") or session_state.get("accepted_window_end"), tz)
    if start is None or end is None or end <= start:
        return None

    total = 0.0
    ev_kwh_in_slots = 0.0
    weighted_price = 0.0
    weighted_kwh = 0.0
    for slot in forecast_slots:
        if not isinstance(slot, dict):
            continue
        slot_start = _parse_optional_datetime(slot.get("slot_start"), tz)
        if slot_start is None or not (start <= slot_start < end):
            continue
        price = _float_or_none(slot.get("import_price_czk_kwh"))
        if price is None:
            continue
        ev_kwh = max(0.0, _float_or_none(slot.get("ev_load_kwh")) or 0.0)
        if ev_kwh <= 0.0:
            continue
        ev_grid_kwh = _slot_ev_grid_kwh(slot)
        total += ev_grid_kwh * price
        ev_kwh_in_slots += ev_kwh
        weighted_price += ev_kwh * price
        weighted_kwh += ev_kwh

    if ev_kwh_in_slots > 0.0:
        try:
            delivered = max(0.0, float(session_state.get("delivered_kwh", 0.0) or 0.0))
        except (TypeError, ValueError):
            delivered = 0.0
        if delivered > 0.0 and abs(delivered - ev_kwh_in_slots) > 0.05:
            total *= delivered / ev_kwh_in_slots
        return int(round(total))

    if weighted_kwh > 0.0:
        delivered = max(0.0, _float_or_none(session_state.get("delivered_kwh")) or 0.0)
        return int(round(delivered * weighted_price / weighted_kwh))
    return _historical_ev_session_cost_czk(session_state, cfg, history_path, prices_dir)


def append_ev_completion_log(path: Path, *, now: datetime, message: str, session_state: dict, cost_czk: Optional[int]) -> None:
    energy_kwh = _float_or_none(session_state.get("delivered_kwh"))
    payload = {
        "ts": now.isoformat(timespec="seconds"),
        "price": cost_czk,
        "energy_kWh": energy_kwh,
        "message": message,
    }
    append_jsonl(path, payload)


def load_forecast(path: Path = FORECAST_PATH) -> Optional[dict]:
    doc = read_json(path, None)
    return doc if isinstance(doc, dict) else None


def validate_forecast(doc: Optional[dict], cfg: Config, now: datetime) -> tuple[bool, list[str]]:
    """Vrátí (valid, reasons). Nevalidní plán znamená fail-safe."""
    reasons: list[str] = []
    if doc is None:
        return False, ["FORECAST_MISSING_OR_INVALID_JSON"]
    if doc.get("schema_version") != SCHEMA_VERSION:
        reasons.append("FORECAST_SCHEMA_VERSION_INVALID")
    if doc.get("config_hash") != cfg.config_hash:
        reasons.append("FORECAST_CONFIG_HASH_MISMATCH")
    if doc.get("solver", {}).get("status") != "optimal":
        reasons.append("FORECAST_SOLVER_NOT_OPTIMAL")
    if not isinstance(doc.get("slots"), list) or not doc.get("slots"):
        reasons.append("FORECAST_SLOTS_MISSING")

    tz = ZoneInfo(cfg.system.timezone)
    try:
        generated_at = parse_iso_datetime(doc.get("generated_at", ""), tz)
        valid_until = parse_iso_datetime(doc.get("valid_until", ""), tz)
    except (TypeError, ValueError):
        reasons.append("FORECAST_TIMESTAMPS_INVALID")
    else:
        if now > valid_until:
            reasons.append("FORECAST_STALE_VALID_UNTIL")
        age_minutes = (now - generated_at).total_seconds() / 60.0
        if age_minutes > cfg.system.plan_max_age_minutes:
            reasons.append("FORECAST_STALE_MAX_AGE")
        if age_minutes < -5:
            reasons.append("FORECAST_GENERATED_IN_FUTURE")

    return not reasons, reasons


def round_down_to_slot(dt: datetime, slot_minutes: int) -> datetime:
    return planner_module.round_down_to_slot(dt, slot_minutes)


def find_current_slot(slots: list[dict], now: datetime, cfg: Config) -> Optional[dict]:
    tz = ZoneInfo(cfg.system.timezone)
    rounded = round_down_to_slot(now, cfg.system.planning_step_minutes)
    for slot in slots:
        raw = slot.get("slot_start")
        if not isinstance(raw, str):
            continue
        try:
            slot_start = parse_iso_datetime(raw, tz)
        except ValueError:
            continue
        if slot_start == rounded:
            return slot
    return None


def planned_boiler_phases(slot: Optional[dict], cfg: Config) -> int:
    if not slot:
        return 0
    power_kw = float(slot.get("boiler_power_kw", 0.0) or 0.0)
    if power_kw <= 0:
        return 0
    phases = round(power_kw / cfg.boiler.phase_power_kw)
    return max(0, min(cfg.boiler.phase_count, phases))


def planned_battery_action(slot: Optional[dict]) -> dict:
    if not slot:
        return {"action": "NO_PLAN", "battery_power_kw": 0.0}
    return {
        "action": slot.get("battery_action", "UNKNOWN"),
        "battery_power_kw": float(slot.get("battery_power_kw", 0.0) or 0.0),
    }


def _slot_at(slots: list[dict], when: datetime, cfg: Config) -> Optional[dict]:
    tz = ZoneInfo(cfg.system.timezone)
    for slot in slots:
        try:
            if parse_iso_datetime(str(slot.get("slot_start", "")), tz) == when:
                return slot
        except ValueError:
            continue
    return None


def _empty_eco_schedule(channel: int) -> dict:
    return {
        "channel": channel,
        "start_h": 0, "start_m": 0, "end_h": 0, "end_m": 0,
        "day_names": list(inverter_client.ALL_DAYS),
        "power_pct": 0, "soc_pct": 0, "enabled": False,
        "action": "EMPTY",
    }


def eco_end_for_slot(when: datetime, cfg: Config) -> datetime:
    """Return a GoodWe-safe ECO end time for one planning slot.

    The inverter rejects a single ECO block that crosses local midnight, even
    when the block is disabled. Represent the final planning slot of the day as
    23:45-23:59 instead of 23:45-00:00; the next day's first block starts at
    00:00 and uses the next weekday bit.
    """
    end = when + timedelta(minutes=cfg.system.planning_step_minutes)
    if end.date() != when.date():
        return when.replace(hour=23, minute=59, second=0, microsecond=0)
    return end


def eco_schedule_for_slot(channel: int, when: datetime, slot: Optional[dict], cfg: Config) -> dict:
    """Translate one planned 15min slot into the owned full ECO schedule block."""
    if not slot:
        return _empty_eco_schedule(channel)
    action = str(slot.get("battery_action") or "SELF_USE")
    power_kw = abs(float(slot.get("battery_power_kw", 0.0) or 0.0))
    end = eco_end_for_slot(when, cfg)
    result = {
        "channel": channel,
        "start_h": when.hour, "start_m": when.minute,
        "end_h": end.hour, "end_m": end.minute,
        "day_names": [WEEKDAY_NAMES[when.weekday()]],
        "power_pct": 0, "soc_pct": 0, "enabled": False,
        "action": action,
        "slot_start": when.isoformat(),
    }
    if action == "FORCE_CHARGE":
        requested_kw = min(max(power_kw, 0.1), cfg.battery.max_charge_kw)
        result["power_pct"] = -max(1, min(100, round(requested_kw * 10)))
        # GoodWe may overshoot its integer SoC target by one point.
        planned_target = float(slot.get("soc_end_pct", cfg.battery.max_soc_grid_pct) or cfg.battery.max_soc_grid_pct)
        result["soc_pct"] = max(0, min(100, int(round(min(planned_target, cfg.battery.max_soc_grid_pct - 1)))))
        result["enabled"] = True
    elif action == "DISCHARGE_TO_GRID":
        requested_kw = min(max(power_kw, 0.1), min(cfg.battery.max_discharge_kw, 7.0))
        result["power_pct"] = max(1, min(100, round(requested_kw * 10)))
        result["enabled"] = True
    elif action == "HOLD":
        # Real inverter test (2026-08-03): 0% ECO does not block self-use
        # discharge. Minimum charge (-1%) is the closest practical hold and
        # draws only tens of watts.
        result["power_pct"] = -1
        result["soc_pct"] = 100
        result["enabled"] = True
    # SELF_USE and DISCHARGE_TO_LOAD deliberately remain disabled: positive ECO
    # would force a fixed battery output and is not a load-following mode.
    return result


def _same_eco_segment(left: dict, right: dict) -> bool:
    """Return True when two per-slot ECO schedules can be merged safely."""
    keys = ("action", "day_names", "power_pct", "soc_pct", "enabled")
    return all(left.get(key) == right.get(key) for key in keys)


def _iter_forecast_slots_from(forecast_doc: dict, start: datetime, cfg: Config):
    tz = ZoneInfo(cfg.system.timezone)
    slots = forecast_doc.get("slots", []) if isinstance(forecast_doc, dict) else []
    parsed: list[tuple[datetime, dict]] = []
    for slot in slots:
        try:
            when = parse_iso_datetime(str(slot.get("slot_start", "")), tz)
        except ValueError:
            continue
        if when >= start:
            parsed.append((when, slot))
    parsed.sort(key=lambda item: item[0])
    return parsed


def build_eco_quartet(forecast_doc: dict, now: datetime, cfg: Config) -> list[dict]:
    """Build the four GoodWe ECO channels as upcoming active segments.

    Load-following actions (`SELF_USE`, `DISCHARGE_TO_LOAD`) intentionally do
    not need active ECO timers. They are skipped, and channels are reserved for
    the nearest active ECO segments (`HOLD`, `FORCE_CHARGE`,
    `DISCHARGE_TO_GRID`). Adjacent slots with identical ECO parameters are
    merged into one timer, without crossing local midnight.
    """
    start = round_down_to_slot(now, cfg.system.planning_step_minutes)
    step = timedelta(minutes=cfg.system.planning_step_minutes)
    parsed = _iter_forecast_slots_from(forecast_doc, start, cfg)
    by_start = {when: slot for when, slot in parsed}
    channel = 1
    schedules: list[dict] = []
    idx = 0
    while idx < len(parsed) and channel <= 4:
        when, slot = parsed[idx]
        per_slot = eco_schedule_for_slot(channel, when, slot, cfg)
        if not per_slot.get("enabled"):
            idx += 1
            continue

        segment = dict(per_slot)
        next_when = when + step
        while next_when in by_start:
            candidate = eco_schedule_for_slot(channel, next_when, by_start[next_when], cfg)
            if not candidate.get("enabled") or not _same_eco_segment(segment, candidate):
                break
            segment["end_h"] = candidate["end_h"]
            segment["end_m"] = candidate["end_m"]
            next_when = next_when + step

        schedules.append(segment)
        channel += 1
        while idx < len(parsed) and parsed[idx][0] < next_when:
            idx += 1

    while channel <= 4:
        schedules.append(_empty_eco_schedule(channel))
        channel += 1
    return schedules


def _eco_plan_fingerprint(schedules: list[dict]) -> list[dict]:
    keys = ("channel", "start_h", "start_m", "end_h", "end_m", "day_names", "power_pct", "soc_pct", "enabled", "action", "slot_start")
    return [{key: item.get(key) for key in keys} for item in schedules]


def _eco_minutes(item: dict, prefix: str) -> Optional[int]:
    try:
        hour = int(item[f"{prefix}_h"])
        minute = int(item[f"{prefix}_m"])
    except (KeyError, TypeError, ValueError):
        return None
    return hour * 60 + minute


def _eco_existing_covers_wanted(existing: dict, wanted: dict) -> bool:
    """Return True when an already programmed active segment covers wanted.

    After merging adjacent active slots, an existing timer may begin earlier
    than the newly computed segment while still covering the current need. This
    avoids unnecessary rewrites every 15 minutes during a longer HOLD/charge
    window.
    """
    if not wanted.get("enabled"):
        meaningful = ("start_h", "start_m", "end_h", "end_m", "day_names", "power_pct", "soc_pct", "enabled", "action", "slot_start")
        return all(existing.get(key) == wanted.get(key) for key in meaningful)
    same_mode = all(
        existing.get(key) == wanted.get(key)
        for key in ("day_names", "power_pct", "soc_pct", "enabled", "action")
    )
    if not same_mode:
        return False
    existing_start = _eco_minutes(existing, "start")
    existing_end = _eco_minutes(existing, "end")
    wanted_start = _eco_minutes(wanted, "start")
    wanted_end = _eco_minutes(wanted, "end")
    if None in (existing_start, existing_end, wanted_start, wanted_end):
        return False
    return existing_start <= wanted_start and existing_end >= wanted_end


def eco_plan_needs_write(previous: dict, desired: list[dict], forecast_doc: dict) -> tuple[bool, str]:
    """Rewrite on a new forecast; otherwise preserve a matching rolling quartet."""
    if not isinstance(previous, dict):
        return True, "NO_PREVIOUS_ECO_PLAN"
    if previous.get("forecast_generated_at") != forecast_doc.get("generated_at"):
        return True, "FORECAST_REPLAN"
    old = previous.get("schedules")
    if not isinstance(old, list) or len(old) != 4:
        return True, "PREVIOUS_ECO_PLAN_INVALID"
    # A channel is not tied to a particular chronological position. After one
    # slot expires, e.g. former channel 2 can still be today's current window.
    # Retain the existing quartet precisely when both current and next planned
    # windows have a matching still-programmed schedule; this avoids a needless
    # rewrite at every 15-minute boundary.
    for wanted in desired[:2]:
        if not any(_eco_existing_covers_wanted(existing, wanted) for existing in old):
            return True, "CURRENT_OR_NEXT_ECO_WINDOW_CHANGED"
    return False, "CURRENT_AND_NEXT_WINDOW_MATCH"


def execute_battery_plan(schedules: list[dict], cfg: Config) -> dict:
    return asyncio.run(inverter_client.write_eco_modes(schedules, dry_run=False))


def decide_battery_execution(
    forecast_doc: Optional[dict], slot: Optional[dict], cfg: Config, forecast_valid: bool,
    now: datetime, eco_plan_state_path: Path = ECO_PLAN_STATE_PATH,
) -> dict:
    if not getattr(cfg.battery, "enabled", True):
        return {"status": "battery_disabled", "execute": False, "schedules": [], "reason": "battery.enabled=false"}
    planned = planned_battery_action(slot)
    if not forecast_valid or forecast_doc is None:
        return {**planned, "execute": False, "status": "blocked_failsafe_stale_or_invalid_plan"}
    desired = build_eco_quartet(forecast_doc, now, cfg)
    previous = read_json(eco_plan_state_path, {})
    needs_write, reason = eco_plan_needs_write(previous, desired, forecast_doc)
    decision = {**planned, "schedules": desired, "rewrite_reason": reason, "execute": False}
    if not needs_write:
        return {**decision, "status": "eco_plan_retained"}
    if cfg.system.dry_run or not cfg.system.battery_write_enabled:
        return {**decision, "status": "blocked_by_dry_run_or_write_gate"}
    try:
        adapter_result = execute_battery_plan(desired, cfg)
    except Exception as exc:  # device failures are counted/alerted separately
        return {**decision, "status": "eco_write_failed", "error": str(exc)}
    status = "eco_plan_written" if adapter_result.get("status") == "written" else "eco_write_verification_failed"
    if status == "eco_plan_written":
        atomic_write_json(eco_plan_state_path, {
            "schema_version": SCHEMA_VERSION,
            "written_at": now.isoformat(),
            "forecast_generated_at": forecast_doc.get("generated_at"),
            "schedules": _eco_plan_fingerprint(desired),
            "adapter_result": adapter_result,
        })
    return {**decision, "execute": True, "status": status, "adapter_result": adapter_result}


def update_device_failure_counter(
    device: str,
    healthy: bool,
    *,
    now: datetime,
    state_path: Path = DEVICE_FAILURE_STATE_PATH,
) -> dict:
    """Persist consecutive device failures; a success resets only its counter."""
    state = read_json(state_path, {})
    if not isinstance(state, dict):
        state = {}
    devices = state.setdefault("devices", {})
    old = devices.get(device) if isinstance(devices.get(device), dict) else {}
    count = 0 if healthy else int(old.get("consecutive_failures", 0) or 0) + 1
    entry = {
        "consecutive_failures": count,
        "healthy": healthy,
        "updated_at": now.isoformat(),
    }
    if not healthy:
        entry["first_failed_at"] = old.get("first_failed_at") or now.isoformat()
    devices[device] = entry
    state["schema_version"] = SCHEMA_VERSION
    atomic_write_json(state_path, state)
    return entry


def phase_current_from_live(live_state: dict, phase: str, cfg: Config) -> Optional[float]:
    """Vrátí odhad aktuálního proudu fáze v A, pokud dostupný.

    Preferuje `igridN` z GoodWe runtime dat. Pokud chybí, použije absolutní
    hodnotu fázového výkonu / nominální napětí. Pokud chybí obojí, vrátí None
    a executor headroom pro danou fázi fail-safe nepovolí.
    """
    current_key, power_key = PHASE_CURRENT_KEYS[phase]
    current = live_state.get(current_key)
    if current is not None:
        try:
            return abs(float(current))
        except (TypeError, ValueError):
            pass
    power_w = live_state.get(power_key)
    if power_w is not None:
        try:
            return abs(float(power_w)) / cfg.grid.phase_nominal_voltage_v
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    return None


def additional_current_for_boiler_phase(cfg: Config) -> float:
    return cfg.boiler.phase_power_kw * 1000.0 / cfg.grid.phase_nominal_voltage_v


def read_export_limit_state() -> dict:
    """Read the external export-limit owner without ever modifying it."""
    try:
        return asyncio.run(inverter_client.read_export_limit_state())
    except Exception as exc:  # Probe is fail-safe off when the setting is unreadable.
        return {"status": "read_failed", "zero_export_active": False, "error": str(exc)}


def _live_kw(live_state: dict, key: str) -> Optional[float]:
    try:
        return float(live_state[key]) / 1000.0
    except (KeyError, TypeError, ValueError):
        return None


def _probe_state(ledger: dict) -> dict:
    return boiler_state.normalize_state(ledger).get("curtailment_probe", {})


def _probe_fresh(telemetry_evidence: dict, cfg: Config) -> bool:
    try:
        return (
            telemetry_evidence.get("status") == "OK"
            and float(telemetry_evidence["latest_age_seconds"])
            <= cfg.system.execution_step_minutes * 60.0
        )
    except (KeyError, TypeError, ValueError):
        return False


def _probe_observation_window_ready(telemetry_evidence: dict, cfg: Config) -> bool:
    """Accept one executor-cycle observation even if wall-clock observe_after is missed by seconds."""
    if not _probe_fresh(telemetry_evidence, cfg):
        return False
    try:
        sample_count = int(telemetry_evidence.get("sample_count", 0) or 0)
        window_seconds = float(telemetry_evidence.get("sample_window_seconds", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    target_seconds = float(cfg.boiler.curtailment_probe_observe_minutes) * 60.0
    executor_seconds = float(cfg.system.execution_step_minutes) * 60.0
    # Minute reports are not exactly aligned with executor start/finish, so allow
    # a small grace window. This prevents a probe that has effectively covered one
    # executor period from being held for another full cycle just because this run
    # started a few seconds before observe_after.
    tolerance_seconds = min(60.0, max(15.0, executor_seconds * 0.2))
    required_seconds = max(0.0, min(target_seconds, executor_seconds) - tolerance_seconds)
    return sample_count >= 2 and window_seconds >= required_seconds


def _probe_one_additional_mask(
    *, current_mask: tuple[bool, bool, bool], live_state: dict, ledger: dict, now: datetime, cfg: Config,
) -> tuple[Optional[tuple[bool, bool, bool]], dict]:
    """Choose exactly one currently-off safe phase; never rebalance in a probe."""
    add_a = additional_current_for_boiler_phase(cfg)
    last_off = ledger.get("phase_last_off_at", [None, None, None])
    candidates = []
    for idx, phase in enumerate(PHASE_ORDER):
        if current_mask[idx] or _minutes_since(last_off[idx], now) < cfg.boiler.minimum_off_minutes:
            continue
        current_a = phase_current_from_live(live_state, phase, cfg)
        if current_a is None or current_a + add_a > cfg.grid.soft_phase_limit_a:
            continue
        candidates.append((current_a, idx))
    if not candidates:
        return None, {"reason": "NO_SAFE_ADDITIONAL_PHASE", "additional_current_a": add_a}
    current_a, idx = min(candidates)
    target = list(current_mask)
    target[idx] = True
    return tuple(target), {
        "reason": "ONE_SAFE_ADDITIONAL_PHASE", "phase": PHASE_ORDER[idx],
        "measured_current_a": round(current_a, 6), "additional_current_a": round(add_a, 6),
    }


def probe_mask_economics(
    *, target_mask: tuple[bool, bool, bool], slot: Optional[dict], forecast_doc: Optional[dict],
    now: datetime, cfg: Config, telemetry_evidence: dict, observed_grid_kw: Optional[float] = None,
    observed_import_kw: Optional[float] = None,
) -> dict:
    target_kw = sum(1 for value in target_mask if value) * cfg.boiler.phase_power_kw
    gas_value = economics.gas_heat_value_czk_per_kwh(cfg)
    price_available = slot is not None and (slot or {}).get("price_eur_mwh") is not None
    spot = float((slot or {}).get("price_eur_mwh", 0.0) or 0.0)
    import_cost = economics.import_cost_czk_per_kwh(spot, cfg)
    export_opportunity = economics.export_revenue_czk_per_kwh(spot, cfg)
    pre_surplus = max(0.0, float(telemetry_evidence.get("reconstructed_pre_boiler_surplus_kw", 0.0) or 0.0))
    if observed_import_kw is not None:
        # During an active zero-export probe, PV output can be curtailed and one
        # instantaneous grid reading can be noisy.  Use the average imported power
        # measured across the whole executor observation window; the remainder of
        # the probed boiler load is valued as released PV/export opportunity.
        import_kw = min(target_kw, max(0.0, float(observed_import_kw)))
        surplus_kw = max(0.0, target_kw - import_kw)
        basis = "observed_grid_import_avg"
    elif observed_grid_kw is None:
        surplus_kw = min(target_kw, pre_surplus)
        import_kw = max(0.0, target_kw - surplus_kw)
        basis = "reconstructed_pre_boiler_surplus"
    else:
        import_kw = min(target_kw, max(0.0, -float(observed_grid_kw)))
        surplus_kw = max(0.0, target_kw - import_kw)
        basis = "observed_grid_import"
    mixed_cost = 0.0 if target_kw == 0 else (surplus_kw * export_opportunity + import_kw * import_cost) / target_kw
    future_deferral = future_boiler_deferral_decision(
        current_mixed_cost=mixed_cost, current_import_cost=import_cost, current_import_kw=import_kw, target_kw=target_kw,
        gas_value=gas_value, forecast_doc=forecast_doc, now=now, cfg=cfg,
    )
    future_better = bool(future_deferral.get("legacy_future_solar_better_for_import"))
    should_defer = bool(future_deferral.get("should_defer"))
    return {
        "target_kw": round(target_kw, 6),
        "surplus_covered_kw": round(surplus_kw, 6),
        "import_covered_kw": round(import_kw, 6),
        "mixed_cost_czk_kwh": round(mixed_cost, 6),
        "gas_heat_value_czk_kwh": round(gas_value, 6),
        "import_cost_czk_kwh": round(import_cost, 6),
        "export_opportunity_czk_kwh": round(export_opportunity, 6),
        "best_future_solar_opportunity_today": future_deferral.get("best_future_solar_opportunity_today"),
        "future_solar_better_for_import": future_better,
        "future_deferral": future_deferral,
        "evaluation_basis": basis,
        "economic_available": price_available,
        "economic": price_available and (target_kw == 0 or (mixed_cost < gas_value and not should_defer)),
    }


def curtailment_probe_transition(
    *, current_mask: tuple[bool, bool, bool], requested_phases: int, hard_active: bool,
    live_state: dict, telemetry_evidence: dict, ledger: dict, export_limit_state: dict,
    slot: Optional[dict], forecast_doc: Optional[dict],
    now: datetime, cfg: Config,
) -> Optional[dict]:
    """Return a bounded zero-export probe action, or ``None`` for normal control.

    The setting must be read back as *enabled with a 0 W limit*. A price-based
    assumption alone is deliberately insufficient. Battery power follows the
    GoodWe sign convention: positive is discharge, negative is charge.
    """
    if not cfg.boiler.curtailment_probe_enabled or hard_active:
        return None
    state = _probe_state(ledger)
    status = state.get("status")
    probed = state.get("probed_mask")
    previous = state.get("previous_mask")
    if status == "observing":
        if not (isinstance(probed, list) and len(probed) == 3 and isinstance(previous, list) and len(previous) == 3):
            return {"kind": "cancel", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_INVALID_STATE"}
        probed_mask = tuple(bool(value) for value in probed)
        previous_mask = tuple(bool(value) for value in previous)
        if current_mask != probed_mask:
            return {"kind": "cancel", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_RELAY_MASK_CHANGED"}
        observe_after = _parse_optional_datetime(state.get("observe_after"), ZoneInfo(cfg.system.timezone))
        window_ready = _probe_observation_window_ready(telemetry_evidence, cfg)
        if (observe_after is None or now < observe_after) and not window_ready:
            return {"kind": "hold", "target_mask": probed_mask, "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_OBSERVING"}
        grid_kw = _live_kw(live_state, "meter_active_power_total")
        battery_kw = _live_kw(live_state, "pbattery1")
        baseline_pv = state.get("baseline_pv_kw")
        grid_avg_kw = telemetry_evidence.get("grid_power_avg_kw")
        import_avg_kw = telemetry_evidence.get("grid_import_avg_kw")
        pv_avg_kw = telemetry_evidence.get("pv_avg_kw")
        delivery = telemetry_evidence.get("confirmed_phase_delivery_kw")
        added = [idx for idx, (before, after) in enumerate(zip(previous_mask, probed_mask)) if after and not before]
        delivered = (
            isinstance(delivery, list) and len(added) == 1 and len(delivery) == 3
            and float(delivery[added[0]] or 0.0) >= 1.0
        )
        try:
            pv_response = None if pv_avg_kw is None or baseline_pv is None else float(pv_avg_kw) - float(baseline_pv)
        except (TypeError, ValueError):
            pv_response = None
        try:
            observed_import_avg_kw = None if import_avg_kw is None else float(import_avg_kw)
        except (TypeError, ValueError):
            observed_import_avg_kw = None
        economics_evidence = probe_mask_economics(
            target_mask=probed_mask, slot=slot, forecast_doc=forecast_doc, now=now, cfg=cfg,
            telemetry_evidence=telemetry_evidence, observed_import_kw=observed_import_avg_kw,
        )
        accepted = (
            _probe_fresh(telemetry_evidence, cfg)
            and battery_kw is not None and battery_kw <= cfg.boiler.curtailment_probe_battery_discharge_tolerance_kw
            and pv_response is not None and pv_response >= cfg.boiler.curtailment_probe_min_pv_response_kw
            and delivered
            and (
                economics_evidence["economic"]
                if economics_evidence.get("economic_available")
                else observed_import_avg_kw is not None and observed_import_avg_kw <= cfg.boiler.curtailment_probe_import_tolerance_kw
            )
        )
        evidence = {
            "grid_kw": grid_kw, "grid_avg_kw": grid_avg_kw, "grid_import_avg_kw": observed_import_avg_kw,
            "battery_kw": battery_kw, "pv_avg_kw": pv_avg_kw, "pv_response_kw": pv_response,
            "observation_window_ready": window_ready,
            "sample_window_seconds": telemetry_evidence.get("sample_window_seconds"),
            "added_phase_delivery_confirmed": delivered, "telemetry_fresh": _probe_fresh(telemetry_evidence, cfg),
            "price_economics": economics_evidence,
        }
        return {
            "kind": "accept" if accepted else "rollback",
            "target_mask": probed_mask if accepted else previous_mask,
            "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_ACCEPTED" if accepted else "BOILER_EXPORT_CURTAILMENT_PROBE_ROLLED_BACK",
            "evidence": evidence,
        }
    cooldown_until = _parse_optional_datetime(state.get("cooldown_until"), ZoneInfo(cfg.system.timezone))
    if cooldown_until is not None and now < cooldown_until:
        return {"kind": "cooldown", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_COOLDOWN"}
    if requested_phases > sum(current_mask):
        return None  # Existing economic/hard logic already has a non-probe reason to grow.
    if not export_limit_state.get("zero_export_active"):
        return None
    if not _probe_fresh(telemetry_evidence, cfg):
        return {"kind": "blocked", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_TELEMETRY_STALE"}
    grid_kw = _live_kw(live_state, "meter_active_power_total")
    battery_kw = _live_kw(live_state, "pbattery1")
    pv1_kw, pv2_kw = _live_kw(live_state, "ppv1"), _live_kw(live_state, "ppv2")
    unavailable = [
        name for name, value in (("GRID_POWER", grid_kw), ("BATTERY_POWER", battery_kw), ("PV1_POWER", pv1_kw), ("PV2_POWER", pv2_kw))
        if value is None
    ]
    if unavailable:
        return {
            "kind": "blocked", "reason": f"BOILER_EXPORT_CURTAILMENT_PROBE_{unavailable[0]}_UNAVAILABLE",
            "evidence": {"unavailable": unavailable},
        }
    trial_target, trial_phase_evidence = _probe_one_additional_mask(
        current_mask=current_mask, live_state=live_state, ledger=ledger, now=now, cfg=cfg,
    )
    if trial_target is None:
        return {"kind": "blocked", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_NO_SAFE_PHASE", "evidence": trial_phase_evidence}
    trial_economics = probe_mask_economics(
        target_mask=trial_target, slot=slot, forecast_doc=forecast_doc, now=now, cfg=cfg,
        telemetry_evidence=telemetry_evidence,
    )
    if grid_kw < -cfg.boiler.curtailment_probe_import_tolerance_kw and not trial_economics["economic"]:
        return {
            "kind": "blocked",
            "reason": (
                "BOILER_EXPORT_CURTAILMENT_PROBE_IMPORT_PRICE_TOO_HIGH"
                if trial_economics.get("economic_available")
                else "BOILER_EXPORT_CURTAILMENT_PROBE_IMPORTING"
            ),
            "evidence": {"grid_kw": grid_kw, "price_economics": trial_economics},
        }
    if battery_kw > cfg.boiler.curtailment_probe_battery_discharge_tolerance_kw:
        return {"kind": "blocked", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_BATTERY_DISCHARGING", "evidence": {"battery_kw": battery_kw}}
    if pv1_kw + pv2_kw < cfg.boiler.curtailment_probe_min_pv_response_kw:
        return {"kind": "blocked", "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_PV_TOO_LOW", "evidence": {"pv_kw": pv1_kw + pv2_kw}}
    target_mask, phase_evidence = trial_target, trial_phase_evidence
    return {
        "kind": "start", "target_mask": target_mask,
        "reason": "BOILER_EXPORT_CURTAILMENT_PROBE_STARTED",
        "evidence": {
            **phase_evidence, "baseline_grid_kw": grid_kw, "baseline_battery_kw": battery_kw,
            "baseline_pv_kw": round(pv1_kw + pv2_kw, 6), "export_limit": export_limit_state,
            "price_economics": trial_economics,
        },
    }


def finalize_curtailment_probe(
    ledger: dict, *, transition: Optional[dict], decision: dict, confirmed_mask: tuple[bool, bool, bool], now: datetime, cfg: Config,
) -> dict:
    """Persist a probe state only after relay read-back confirms its target."""
    ledger = boiler_state.normalize_state(ledger)
    if not transition:
        return ledger
    probe = ledger["curtailment_probe"]
    kind = transition.get("kind")
    target = tuple(bool(value) for value in transition.get("target_mask", confirmed_mask))
    written = decision.get("status") == "relay_written" and confirmed_mask == target
    cooldown = (now + timedelta(minutes=cfg.boiler.curtailment_probe_cooldown_minutes)).isoformat()
    if kind == "start" and written:
        evidence = transition.get("evidence", {})
        probe.update({
            "status": "observing", "started_at": now.isoformat(),
            "observe_after": (now + timedelta(minutes=cfg.boiler.curtailment_probe_observe_minutes)).isoformat(),
            "previous_mask": decision.get("current_mask"), "probed_mask": list(target),
            "baseline_grid_kw": evidence.get("baseline_grid_kw"), "baseline_battery_kw": evidence.get("baseline_battery_kw"),
            "baseline_pv_kw": evidence.get("baseline_pv_kw"), "last_result": transition.get("reason"),
        })
    elif kind == "accept" and written:
        probe.update({
            "status": "idle", "cooldown_until": None, "last_result": transition.get("reason"),
            "last_evidence": transition.get("evidence", {}),
        })
    elif kind == "rollback" and written:
        probe.update({
            "status": "idle", "cooldown_until": cooldown, "last_result": transition.get("reason"),
            "last_evidence": transition.get("evidence", {}),
        })
    elif kind == "cancel":
        probe.update({"status": "idle", "cooldown_until": cooldown, "last_result": transition.get("reason")})
    return ledger


def safe_boiler_phases_by_headroom(
    planned_phases: int, live_state: dict, cfg: Config
) -> tuple[int, list[str], dict]:
    """Omezí plánovaný počet fází podle dostupného fázového headroomu."""
    reasons: list[str] = []
    evidence: dict[str, Any] = {}
    if planned_phases <= 0:
        return 0, ["BOILER_PLAN_OFF"], evidence

    add_a = additional_current_for_boiler_phase(cfg)
    safe = 0
    for phase in PHASE_ORDER[: planned_phases]:
        current_a = phase_current_from_live(live_state, phase, cfg)
        evidence[phase] = {"measured_current_a": current_a, "additional_current_a": add_a}
        if current_a is None:
            reasons.append(f"{phase}_CURRENT_UNAVAILABLE")
            break
        if current_a + add_a <= cfg.grid.soft_phase_limit_a:
            safe += 1
            reasons.append(f"{phase}_HEADROOM_OK")
        else:
            reasons.append(f"{phase}_HEADROOM_BLOCKED")
            break
    if safe < planned_phases:
        reasons.append("BOILER_REDUCED_FOR_PHASE_HEADROOM")
    return safe, reasons, evidence


def relay_mask_from_health(relay_health: Optional[dict]) -> tuple[bool, bool, bool]:
    parsed = (relay_health or {}).get("parsed", {})
    return tuple(bool(parsed.get(f"phase{i}")) for i in (1, 2, 3))


def future_solar_opportunities_today(forecast_doc: Optional[dict], now: datetime, cfg: Config) -> list[dict]:
    opportunities: list[dict] = []
    for slot in (forecast_doc or {}).get("slots", []):
        try:
            start = parse_iso_datetime(str(slot.get("slot_start", "")), ZoneInfo(cfg.system.timezone))
            surplus_kwh = float(slot.get("pv_estimate_kwh", 0.0) or 0.0) - float(slot.get("fixed_load_kwh", 0.0) or 0.0)
            opportunity = float(slot.get("export_revenue_czk_kwh", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if start > now and start.date() == now.date() and surplus_kwh > 0.05:
            opportunities.append({
                "slot_start": start.isoformat(),
                "start": start,
                "opportunity_cost_czk_kwh": opportunity,
                "surplus_kwh": surplus_kwh,
            })
    return sorted(opportunities, key=lambda item: item["start"])


def best_future_solar_opportunity_today(forecast_doc: Optional[dict], now: datetime, cfg: Config) -> Optional[dict]:
    opportunities = future_solar_opportunities_today(forecast_doc, now, cfg)
    if not opportunities:
        return None
    best = min(opportunities, key=lambda item: item["opportunity_cost_czk_kwh"])
    return {
        "slot_start": best["slot_start"],
        "opportunity_cost_czk_kwh": best["opportunity_cost_czk_kwh"],
        "surplus_kwh": best["surplus_kwh"],
    }


def future_boiler_opportunities_today(
    forecast_doc: Optional[dict], now: datetime, cfg: Config, *, target_kw: float
) -> list[dict]:
    opportunities: list[dict] = []
    step_hours = max(1.0, float(cfg.system.planning_step_minutes)) / 60.0
    for slot in (forecast_doc or {}).get("slots", []):
        try:
            start = parse_iso_datetime(str(slot.get("slot_start", "")), ZoneInfo(cfg.system.timezone))
        except (TypeError, ValueError):
            continue
        if start <= now or start.date() != now.date() or target_kw <= 0:
            continue
        try:
            surplus_kwh = max(0.0, float(slot.get("pv_estimate_kwh", 0.0) or 0.0) - float(slot.get("fixed_load_kwh", 0.0) or 0.0))
        except (TypeError, ValueError):
            surplus_kwh = 0.0
        spot_raw = slot.get("price_eur_mwh")
        if spot_raw is not None:
            try:
                spot = float(spot_raw)
            except (TypeError, ValueError):
                continue
            import_cost = economics.import_cost_czk_per_kwh(spot, cfg)
            export_opportunity = economics.export_revenue_czk_per_kwh(spot, cfg)
            surplus_kw = min(target_kw, surplus_kwh / step_hours)
            import_kw = max(0.0, target_kw - surplus_kw)
            mixed_cost = (surplus_kw * export_opportunity + import_kw * import_cost) / target_kw
            capacity_kwh = target_kw * step_hours
        elif surplus_kwh > 0.05 and slot.get("export_revenue_czk_kwh") is not None:
            # Fallback for older/minimal forecast docs without price_eur_mwh.
            mixed_cost = float(slot.get("export_revenue_czk_kwh", 0.0) or 0.0)
            capacity_kwh = surplus_kwh
            surplus_kw = min(target_kw, surplus_kwh / step_hours)
            import_kw = max(0.0, target_kw - surplus_kw)
        else:
            continue
        opportunities.append({
            "slot_start": start.isoformat(),
            "start": start,
            "mixed_cost_czk_kwh": mixed_cost,
            "capacity_kwh": capacity_kwh,
            "surplus_kwh": surplus_kwh,
            "surplus_covered_kw": surplus_kw,
            "import_covered_kw": import_kw,
        })
    return sorted(opportunities, key=lambda item: item["start"])


def best_future_boiler_opportunity_today(
    forecast_doc: Optional[dict], now: datetime, cfg: Config, *, target_kw: float
) -> Optional[dict]:
    opportunities = future_boiler_opportunities_today(forecast_doc, now, cfg, target_kw=target_kw)
    if not opportunities:
        return None
    best = min(opportunities, key=lambda item: item["mixed_cost_czk_kwh"])
    return {
        "slot_start": best["slot_start"],
        "mixed_cost_czk_kwh": round(float(best["mixed_cost_czk_kwh"]), 6),
        "capacity_kwh": round(float(best["capacity_kwh"]), 6),
        "surplus_kwh": round(float(best["surplus_kwh"]), 6),
    }


def future_boiler_deferral_decision(
    *, current_mixed_cost: float, current_import_cost: float, current_import_kw: float, target_kw: float, gas_value: float,
    forecast_doc: Optional[dict], now: datetime, cfg: Config, remaining_need_kwh: Optional[float] = None,
) -> dict:
    future = best_future_solar_opportunity_today(forecast_doc, now, cfg)
    future_boiler = best_future_boiler_opportunity_today(forecast_doc, now, cfg, target_kw=target_kw)
    legacy_future_better = (
        current_import_kw > 0 and future is not None
        and future.get("opportunity_cost_czk_kwh") is not None
        and float(future["opportunity_cost_czk_kwh"]) + 1e-9 < current_import_cost
    )
    base = {
        "should_defer": False,
        "reason": "no_future_opportunity",
        "legacy_future_solar_better_for_import": legacy_future_better,
        "best_future_solar_opportunity_today": future,
        "best_future_boiler_opportunity_today": future_boiler,
        "current_mixed_cost_czk_kwh": round(current_mixed_cost, 6),
        "current_import_cost_czk_kwh": round(current_import_cost, 6),
        "gas_heat_value_czk_kwh": round(gas_value, 6),
        "current_import_kw": round(current_import_kw, 6),
    }
    if current_import_kw <= 0 or future_boiler is None:
        return base
    future_cost = float(future_boiler["mixed_cost_czk_kwh"])
    delta = current_mixed_cost - future_cost
    threshold = max(
        float(cfg.boiler.future_better_min_delta_czk_kwh),
        abs(current_mixed_cost) * float(cfg.boiler.future_better_min_delta_ratio),
    )
    base.update({
        "reason": "future_delta_negligible",
        "best_future_cost_czk_kwh": round(future_cost, 6),
        "delta_czk_kwh": round(delta, 6),
        "material_delta_threshold_czk_kwh": round(threshold, 6),
    })
    if delta < threshold:
        return base

    opportunities = future_boiler_opportunities_today(forecast_doc, now, cfg, target_kw=target_kw)
    material = [
        item for item in opportunities
        if float(item["mixed_cost_czk_kwh"]) <= current_mixed_cost - threshold
        and float(item["mixed_cost_czk_kwh"]) < gas_value
    ]
    planning_step_minutes = max(1.0, float(cfg.system.planning_step_minutes))
    groups: list[list[dict]] = []
    current_group: list[dict] = []
    previous_start: Optional[datetime] = None
    for item in material:
        start = item["start"]
        if previous_start is None or (start - previous_start).total_seconds() <= planning_step_minutes * 60.0 + 1.0:
            current_group.append(item)
        else:
            if current_group:
                groups.append(current_group)
            current_group = [item]
        previous_start = start
    if current_group:
        groups.append(current_group)

    def group_stats(group: list[dict]) -> dict:
        start = group[0]["start"]
        end = group[-1]["start"] + timedelta(minutes=planning_step_minutes)
        return {
            "start": start,
            "end": end,
            "duration_minutes": (end - start).total_seconds() / 60.0,
            "capacity_kwh": sum(float(item["capacity_kwh"]) for item in group),
            "surplus_kwh": sum(float(item["surplus_kwh"]) for item in group),
            "min_cost_czk_kwh": min(float(item["mixed_cost_czk_kwh"]) for item in group),
            "avg_cost_czk_kwh": sum(float(item["mixed_cost_czk_kwh"]) for item in group) / len(group),
        }

    best_group = max((group_stats(group) for group in groups), key=lambda x: (x["capacity_kwh"], x["duration_minutes"]), default=None)
    if best_group is None:
        base["reason"] = "no_material_future_window"
        return base
    remaining = (
        float(remaining_need_kwh)
        if remaining_need_kwh is not None
        else max(float(cfg.boiler.opportunistic_daily_limit_kwh), 0.0)
    )
    long_enough = best_group["duration_minutes"] >= float(cfg.boiler.future_better_min_duration_minutes)
    base.update({
        "best_window_start": best_group["start"].isoformat(),
        "best_window_end": best_group["end"].isoformat(),
        "best_window_duration_minutes": round(best_group["duration_minutes"], 3),
        "best_window_capacity_kwh": round(best_group["capacity_kwh"], 6),
        "best_window_surplus_kwh": round(best_group["surplus_kwh"], 6),
        "best_window_min_cost_czk_kwh": round(best_group["min_cost_czk_kwh"], 6),
        "best_window_avg_cost_czk_kwh": round(best_group["avg_cost_czk_kwh"], 6),
    })
    if long_enough:
        if current_mixed_cost <= gas_value - float(cfg.boiler.max_wait_if_current_mixed_below_gas_czk_kwh):
            base["reason"] = "current_materially_below_gas_progress"
            return base
        base["should_defer"] = True
        base["reason"] = "long_material_future_window"
        return base

    reserve_kwh = min(
        max(0.0, remaining) * float(cfg.boiler.future_price_spike_reserve_fraction),
        float(cfg.boiler.future_price_spike_max_reserve_kwh),
        best_group["capacity_kwh"],
    )
    base["short_spike_reserve_kwh"] = round(reserve_kwh, 6)
    if remaining > reserve_kwh and current_mixed_cost < gas_value:
        base["reason"] = "prefill_before_short_future_window"
        return base
    base["should_defer"] = True
    base["reason"] = "reserve_for_short_future_window"
    return base


def economic_boiler_candidates(
    *, slot: Optional[dict], forecast_doc: Optional[dict], now: datetime, cfg: Config, telemetry_evidence: dict,
    ledger: Optional[dict] = None,
) -> dict:
    gas_value = economics.gas_heat_value_czk_per_kwh(cfg)
    spot = float((slot or {}).get("price_eur_mwh", 0.0) or 0.0)
    import_cost = economics.import_cost_czk_per_kwh(spot, cfg)
    export_opportunity = economics.export_revenue_czk_per_kwh(spot, cfg)
    pre_surplus = max(0.0, float(telemetry_evidence.get("reconstructed_pre_boiler_surplus_kw", 0.0) or 0.0))
    today = boiler_state.today_entry(boiler_state.normalize_state(ledger or {}), now.date())
    delivered_today_kwh = max(0.0, float(today.get("estimated_delivered_kwh", 0.0) or 0.0))
    remaining_need_kwh = max(0.0, float(cfg.boiler.opportunistic_daily_limit_kwh) - delivered_today_kwh)
    rows = []
    best = 0
    for phases in range(cfg.boiler.phase_count + 1):
        target_kw = phases * cfg.boiler.phase_power_kw
        surplus_kw = min(target_kw, pre_surplus)
        import_kw = max(0.0, target_kw - surplus_kw)
        mixed_cost = 0.0 if target_kw == 0 else (surplus_kw * export_opportunity + import_kw * import_cost) / target_kw
        future_deferral = future_boiler_deferral_decision(
            current_mixed_cost=mixed_cost, current_import_cost=import_cost, current_import_kw=import_kw, target_kw=target_kw,
            gas_value=gas_value, forecast_doc=forecast_doc, now=now, cfg=cfg, remaining_need_kwh=remaining_need_kwh,
        )
        future_better = bool(future_deferral.get("legacy_future_solar_better_for_import"))
        should_defer = bool(future_deferral.get("should_defer"))
        economic = target_kw == 0 or (mixed_cost < gas_value and not should_defer)
        rows.append({
            "phases": phases, "target_kw": target_kw, "surplus_covered_kw": round(surplus_kw, 6),
            "import_covered_kw": round(import_kw, 6), "mixed_cost_czk_kwh": round(mixed_cost, 6),
            "economic": economic, "future_solar_better_for_import": future_better,
            "future_deferral": future_deferral,
        })
        if economic:
            best = phases
    return {
        "target_phases": best,
        "gas_heat_value_czk_kwh": round(gas_value, 6),
        "import_cost_czk_kwh": round(import_cost, 6),
        "export_opportunity_czk_kwh": round(export_opportunity, 6),
        "delivered_today_kwh": round(delivered_today_kwh, 6),
        "remaining_need_kwh": round(remaining_need_kwh, 6),
        "best_future_solar_opportunity_today": best_future_solar_opportunity_today(forecast_doc, now, cfg),
        "candidates": rows,
    }


def _minutes_since(raw: Any, now: datetime) -> float:
    try:
        value = parse_iso_datetime(str(raw), ZoneInfo(str(now.tzinfo)))
    except (TypeError, ValueError):
        return 1e9
    return max(0.0, (now - value).total_seconds() / 60.0)


def _parse_optional_datetime(raw: Any, tz: ZoneInfo) -> Optional[datetime]:
    try:
        return parse_iso_datetime(str(raw), tz) if raw else None
    except (TypeError, ValueError):
        return None


def select_phase_mask(
    *, target_phases: int, current_mask: tuple[bool, bool, bool], baseline_kw: list[float], ledger: dict, now: datetime, cfg: Config,
) -> tuple[tuple[bool, bool, bool], list[str], dict]:
    reasons = []
    max_phase_kw = cfg.grid.soft_phase_limit_a * cfg.grid.phase_nominal_voltage_v / 1000.0
    safe_indices = [idx for idx, base in enumerate(baseline_kw) if base + cfg.boiler.phase_power_kw <= max_phase_kw]
    desired_indices = sorted(safe_indices, key=lambda idx: (baseline_kw[idx], idx))[:target_phases]
    desired = tuple(idx in desired_indices for idx in range(3))
    if len(desired_indices) < target_phases:
        reasons.append("BOILER_REDUCED_FOR_PHASE_HEADROOM")

    last_on = ledger.get("phase_last_on_at", [None, None, None])
    last_off = ledger.get("phase_last_off_at", [None, None, None])
    mutable = list(desired)
    for idx in range(3):
        phase_is_safe = idx in safe_indices
        if current_mask[idx] and not mutable[idx] and phase_is_safe and _minutes_since(last_on[idx], now) < cfg.boiler.minimum_on_minutes:
            mutable[idx] = True
            reasons.append(f"L{idx + 1}_MINIMUM_ON_HOLD")
        if not current_mask[idx] and mutable[idx] and _minutes_since(last_off[idx], now) < cfg.boiler.minimum_off_minutes:
            mutable[idx] = False
            reasons.append(f"L{idx + 1}_MINIMUM_OFF_HOLD")
    desired = tuple(mutable)

    if sum(desired) == sum(current_mask) and desired != current_mask and sum(desired) > 0:
        current_score = sum(baseline_kw[idx] for idx, enabled in enumerate(current_mask) if enabled)
        desired_score = sum(baseline_kw[idx] for idx, enabled in enumerate(desired) if enabled)
        improvement = current_score - desired_score
        current_is_safe = all(not enabled or idx in safe_indices for idx, enabled in enumerate(current_mask))
        if current_is_safe and improvement < cfg.boiler.rebalance_hysteresis_kw:
            desired = current_mask
            reasons.append("BOILER_REBALANCE_SUPPRESSED_BY_HYSTERESIS")
    else:
        improvement = None
    return desired, reasons, {
        "max_phase_load_kw": round(max_phase_kw, 6), "safe_phase_indices": safe_indices,
        "rebalance_improvement_kw": None if improvement is None else round(improvement, 6),
    }


def execute_boiler_target(target_mask: tuple[bool, bool, bool], cfg: Config) -> dict:
    """Apply boiler target via the relay adapter. Called only after write gates."""
    from lib import relay  # noqa: PLC0415

    return relay.apply_phase_mask(
        target_mask,
        dry_run=False,
        verify_delay_s=cfg.boiler.relay_verify_delay_seconds,
    )


def check_relay_health() -> dict:
    """Read the boiler relay status independently of a target change or write gate."""
    from lib import relay  # noqa: PLC0415

    try:
        pole = relay.read_status_pole()
        parsed = relay.parse_pole(pole)
    except Exception as exc:  # noqa: BLE001 - device reachability must not abort executor.
        return {"status": "relay_status_read_failed", "relay_status_ok": False, "error": str(exc)}
    if any(value is None for value in parsed.values()):
        return {
            "status": "relay_status_read_failed",
            "relay_status_ok": False,
            "pole": pole,
            "parsed": parsed,
        }
    return {"status": "relay_status_ok", "relay_status_ok": True, "pole": pole, "parsed": parsed}


def decide_boiler_execution(
    slot: Optional[dict],
    live_state: dict,
    cfg: Config,
    forecast_valid: bool,
    relay_health: Optional[dict] = None,
    forecast_doc: Optional[dict] = None,
    now: Optional[datetime] = None,
    telemetry_evidence: Optional[dict] = None,
    ledger: Optional[dict] = None,
    export_limit_state: Optional[dict] = None,
) -> dict:
    now = now or datetime.now(ZoneInfo(cfg.system.timezone))
    telemetry_evidence = telemetry_evidence or {}
    ledger = boiler_state.normalize_state(ledger)
    planned = planned_boiler_phases(slot, cfg)
    current_mask = relay_mask_from_health(relay_health)
    if not forecast_valid:
        target_mask = (False, False, False)
        base = {
            "planned_phases": planned, "realtime_economic_phases": 0, "target_phases": 0,
            "current_mask": list(current_mask), "target_mask": list(target_mask),
            "reasons": ["BOILER_FAILSAFE_OFF"],
        }
        if relay_health is not None and relay_health.get("relay_status_ok") is False:
            return {**base, "execute": False, "status": "blocked_relay_health_check_failed", "relay_health": relay_health}
        if cfg.system.dry_run or not cfg.system.boiler_write_enabled:
            return {**base, "execute": False, "status": "blocked_failsafe_off_by_dry_run_or_write_gate"}
        adapter_result = execute_boiler_target(target_mask, cfg)
        relay_ok = (
            adapter_result.get("relay_status_ok") is True
            and adapter_result.get("verified") is not False
            and adapter_result.get("status") not in ("status_read_failed", "verify_read_failed", "write_verification_failed")
        )
        return {
            **base, "execute": True,
            "status": "failsafe_off_relay_written" if relay_ok else "relay_write_verification_failed",
            "adapter_result": adapter_result,
        }
    if relay_health is not None and relay_health.get("relay_status_ok") is False:
        return {
            "planned_phases": planned,
            "target_phases": 0,
            "execute": False,
            "status": "blocked_relay_health_check_failed",
            "reasons": ["RELAY_STATUS_UNAVAILABLE"],
            "relay_health": relay_health,
        }
    hard_active = float((slot or {}).get("boiler_hard_kwh", 0.0) or 0.0) > 1e-6
    economics_result = economic_boiler_candidates(
        slot=slot, forecast_doc=forecast_doc, now=now, cfg=cfg, telemetry_evidence=telemetry_evidence, ledger=ledger,
    )
    realtime = economics_result["target_phases"]
    requested = max(planned if hard_active else 0, realtime)
    baseline = telemetry_evidence.get("robust_phase_baseline_kw")
    if not isinstance(baseline, list) or len(baseline) != 3:
        baseline = [
            max(0.0, float(live_state.get(f"load_p{i}", 0.0) or 0.0) / 1000.0 - (cfg.boiler.phase_power_kw if current_mask[i - 1] else 0.0))
            for i in (1, 2, 3)
        ]
    target_mask, mask_reasons, phase_evidence = select_phase_mask(
        target_phases=requested, current_mask=current_mask, baseline_kw=baseline, ledger=ledger, now=now, cfg=cfg,
    )
    reasons = (["BOILER_HARD_MINIMUM"] if hard_active else []) + ["BOILER_REALTIME_ECONOMIC_EVALUATED"] + mask_reasons
    probe_transition = curtailment_probe_transition(
        current_mask=current_mask,
        requested_phases=requested,
        hard_active=hard_active,
        live_state=live_state,
        telemetry_evidence=telemetry_evidence,
        ledger=ledger,
        export_limit_state=export_limit_state or {"status": "not_read", "zero_export_active": False},
        slot=slot,
        forecast_doc=forecast_doc,
        now=now,
        cfg=cfg,
    )
    if probe_transition and probe_transition.get("kind") in ("start", "hold", "accept", "rollback"):
        target_mask = tuple(bool(value) for value in probe_transition["target_mask"])
        reasons.append(probe_transition["reason"])
    elif probe_transition:
        reasons.append(probe_transition["reason"])
    safe = sum(target_mask)
    evidence = {
        "telemetry": telemetry_evidence, "economics": economics_result, "phases": phase_evidence,
        "robust_phase_baseline_kw": baseline, "export_limit": export_limit_state or {},
        "curtailment_probe": probe_transition or {"kind": "not_applicable"},
    }
    if cfg.system.dry_run or not cfg.system.boiler_write_enabled:
        return {
            "planned_phases": planned,
            "realtime_economic_phases": realtime,
            "target_phases": safe,
            "current_mask": list(current_mask),
            "target_mask": list(target_mask),
            "execute": False,
            "status": "blocked_by_dry_run_or_write_gate",
            "reasons": reasons,
            "evidence": evidence,
        }
    adapter_result = execute_boiler_target(target_mask, cfg)
    relay_ok = (
        adapter_result.get("relay_status_ok") is True
        and adapter_result.get("verified") is not False
        and adapter_result.get("status") not in ("status_read_failed", "verify_read_failed", "write_verification_failed")
    )
    return {
        "planned_phases": planned,
        "realtime_economic_phases": realtime,
        "target_phases": safe,
        "current_mask": list(current_mask),
        "target_mask": list(target_mask),
        "execute": True,
        "status": "relay_written" if relay_ok else "relay_write_verification_failed",
        "reasons": reasons,
        "evidence": evidence,
        "adapter_result": adapter_result,
    }


def _interpolated_expected_soc_pct(slot: dict, now: datetime, cfg: Config) -> float:
    start_soc = float(slot.get("soc_start_pct"))
    end_soc = float(slot.get("soc_end_pct", start_soc))
    try:
        start = parse_iso_datetime(str(slot.get("slot_start", "")), ZoneInfo(cfg.system.timezone))
    except (TypeError, ValueError):
        return start_soc
    local_now = now.astimezone(start.tzinfo) if now.tzinfo and start.tzinfo else now
    elapsed = max(0.0, min(cfg.system.planning_step_minutes * 60.0, (local_now - start).total_seconds()))
    fraction = elapsed / (cfg.system.planning_step_minutes * 60.0)
    return start_soc + (end_soc - start_soc) * fraction


def detect_plan_deviation(slot: Optional[dict], live_state: dict, cfg: Config, *, now: Optional[datetime] = None) -> tuple[bool, str]:
    if not getattr(cfg.battery, "enabled", True):
        return False, "BATTERY_DISABLED"
    if not slot:
        return False, "NO_CURRENT_SLOT"
    actual_soc = live_state.get("battery_soc")
    expected_soc = slot.get("soc_start_pct")
    if actual_soc is None or expected_soc is None:
        return False, "SOC_COMPARISON_UNAVAILABLE"
    if now is not None:
        expected = _interpolated_expected_soc_pct(slot, now, cfg)
    else:
        expected = float(expected_soc)
    signed_deviation = float(actual_soc) - expected
    deviation = abs(signed_deviation)
    direction = "ABOVE" if signed_deviation >= 0.0 else "BELOW"
    # Konfigurovaný diagnostický práh slouží jen pro alert/report, ne jako action.
    threshold = SOC_DEVIATION_ABOVE_THRESHOLD_PCT_POINTS if signed_deviation >= 0.0 else SOC_DEVIATION_BELOW_THRESHOLD_PCT_POINTS
    if deviation >= threshold:
        return True, f"SOC_DEVIATION_{direction}_{deviation:.1f}_PCT_POINTS"
    return False, f"SOC_DEVIATION_OK_{direction}_{deviation:.1f}_PCT_POINTS"


def soc_deviation_alert_message(deviation_reason: str, actual_soc: Optional[float] = None) -> str:
    """Format the machine SoC reason as one concise Czech alert line."""

    parts = str(deviation_reason or "").split("_")
    if len(parts) >= 6 and parts[:2] == ["SOC", "DEVIATION"]:
        direction = parts[2]
        value = parts[3]
        direction_cs = {"ABOVE": "nad", "BELOW": "pod"}.get(direction)
        if direction_cs is not None:
            suffix = "" if actual_soc is None else f" (aktuálně {actual_soc:g}%)"
            return f"FVE ALERT: významná odchylka: SOC je o {value} % {direction_cs} plánem{suffix}"
    return f"FVE ALERT: významná odchylka: {deviation_reason}"


def detect_boiler_full_completion(
    ledger: dict, telemetry_evidence: dict, *, now: datetime,
) -> dict:
    """Detect the first robust thermostat stop of the local day."""

    day = boiler_state.today_entry(ledger, now.date())
    previous_kw = float(day.get("previous_confirmed_delivery_kw", 0.0) or 0.0)
    confirmed_raw = telemetry_evidence.get("confirmed_boiler_delivery_kw")
    sample_count = int(telemetry_evidence.get("sample_count", 0) or 0)
    current_mask = ledger.get("current_mask", [])
    try:
        confirmed_kw = float(confirmed_raw)
    except (TypeError, ValueError):
        confirmed_kw = 0.0
    detected_now = (
        not day.get("full_detected_at")
        and sample_count >= 3
        and any(bool(value) for value in current_mask[:3])
        and previous_kw >= 1.0
        and confirmed_kw <= 0.25
    )
    if detected_now:
        day["full_detected_at"] = now.isoformat()
    day["previous_confirmed_delivery_kw"] = round(confirmed_kw, 6)
    return {
        "detected_now": detected_now,
        "detected_at": day.get("full_detected_at"),
        "notification_sent_at": day.get("full_notification_sent_at"),
        "estimated_delivered_kwh": round(float(day.get("estimated_delivered_kwh", 0.0) or 0.0), 3),
        "previous_confirmed_delivery_kw": round(previous_kw, 3),
        "confirmed_delivery_kw": round(confirmed_kw, 3),
        "sample_count": sample_count,
    }


def detect_runtime_loads(
    *,
    now: datetime,
    cfg: Config,
    live_state: dict,
    current_slot: Optional[dict],
    boiler_ledger: Optional[dict] = None,
    telemetry_evidence: Optional[dict] = None,
    history_path: Path = STATE_HISTORY_PATH,
    detector_path: Path = DETECTED_LOADS_PATH,
    wallbox_state: Optional[dict] = None,
) -> dict:
    recent_history = read_recent_history(history_path)
    previous_state = read_json(detector_path, {})
    return detectors.detect_loads(
        now=now,
        cfg=cfg,
        live_state=live_state,
        current_slot=current_slot,
        recent_history=recent_history,
        previous_state=previous_state if isinstance(previous_state, dict) else {},
        wallbox_state=wallbox_state,
        boiler_ledger=boiler_ledger if isinstance(boiler_ledger, dict) else {},
        telemetry_evidence=telemetry_evidence if isinstance(telemetry_evidence, dict) else {},
    )


def _planned_power_kw(slot: Optional[dict], key: str, cfg: Config) -> float:
    if not isinstance(slot, dict):
        return 0.0
    try:
        value = float(slot.get(key, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if key.endswith("_kwh"):
        return value / (cfg.system.planning_step_minutes / 60.0)
    return value


def _planned_watch_power_kw(slot: Optional[dict], kind: str, cfg: Config) -> float:
    """Return user-requested power that should be monitored as missing.

    The planner stores multiple sources in `additional_load_kwh`: explicit user
    announced loads, temporary detector adjustments and unannounced-EV
    projections. The WhatsApp "Chtěli jste přídavnou zátěž..." alert must only
    track the explicit user-announced part, otherwise pool heat-pump detector
    projections look like user requests and can produce false alerts.
    """

    if kind == "ev":
        return _planned_power_kw(slot, "ev_load_kwh", cfg)
    if kind != "additional_load" or not isinstance(slot, dict):
        return 0.0

    breakdown = slot.get("additional_load_breakdown")
    if isinstance(breakdown, dict):
        try:
            if "announced_kw" in breakdown:
                return max(0.0, float(breakdown.get("announced_kw", 0.0) or 0.0))
            if "announced_kwh" in breakdown:
                return max(0.0, float(breakdown.get("announced_kwh", 0.0) or 0.0)) / (
                    cfg.system.planning_step_minutes / 60.0
                )
        except (TypeError, ValueError):
            return 0.0
        return 0.0

    # Legacy forecasts did not expose the split. Keep them compatible, but all
    # current planner outputs include `additional_load_breakdown`, so detector
    # projections are ignored in normal production operation.
    return _planned_power_kw(slot, "additional_load_kwh", cfg)


def _dt_iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _parse_watch_datetime(raw: Any, now: datetime) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None and now.tzinfo is not None:
        dt = dt.replace(tzinfo=now.tzinfo)
    elif dt.tzinfo is not None and now.tzinfo is not None:
        dt = dt.astimezone(now.tzinfo)
    return dt


def _watch_float(raw: Any) -> Optional[float]:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _ev_watch_context(forecast_doc: Optional[dict]) -> dict[str, Any]:
    """Return EV request/session metadata relevant for missing-load alerts."""

    if not isinstance(forecast_doc, dict):
        return {}

    session = forecast_doc.get("ev_charging_session")
    session = session if isinstance(session, dict) else {}
    active_request: dict[str, Any] = {}
    requests = forecast_doc.get("active_requests", [])
    if isinstance(requests, list):
        for item in requests:
            if isinstance(item, dict) and item.get("type") == "ev_charge":
                active_request = item
                break

    active_request_id = active_request.get("id") or active_request.get("request_id")
    session_request_id = session.get("request_id")
    request_id = active_request_id or session_request_id
    session_matches_active_request = bool(
        active_request_id
        and session_request_id
        and str(session_request_id) == str(active_request_id)
    )
    has_active_request = bool(active_request_id)
    active_required_kwh = _watch_float(active_request.get("required_ac_kwh"))
    session_required_kwh = _watch_float(session.get("effective_target_kwh"))
    active_delivered_kwh = _watch_float(active_request.get("delivered_kwh"))
    session_delivered_kwh = _watch_float(session.get("delivered_kwh"))
    active_remaining_kwh = _watch_float(active_request.get("request_remaining_kwh"))
    session_remaining_kwh = _watch_float(session.get("request_remaining_kwh"))
    session_credited_kwh = _watch_float(session.get("request_credited_kwh"))

    if has_active_request:
        required_kwh = active_required_kwh if active_required_kwh is not None else (
            session_required_kwh if session_matches_active_request else None
        )
        delivered_kwh = active_delivered_kwh if active_delivered_kwh is not None else (
            session_delivered_kwh if session_matches_active_request else None
        )
        request_remaining_kwh = active_remaining_kwh if active_remaining_kwh is not None else (
            session_remaining_kwh if session_matches_active_request else None
        )
        request_credited_kwh = session_credited_kwh if session_matches_active_request else None
    else:
        required_kwh = session_required_kwh
        delivered_kwh = session_delivered_kwh
        request_remaining_kwh = session_remaining_kwh
        request_credited_kwh = session_credited_kwh

    request_complete = False
    if request_remaining_kwh is not None and request_remaining_kwh <= 0.05:
        request_complete = True
    if required_kwh is not None:
        if delivered_kwh is not None and delivered_kwh >= max(0.0, required_kwh - 0.05):
            request_complete = True
        if request_credited_kwh is not None and request_credited_kwh >= max(0.0, required_kwh - 0.05):
            request_complete = True

    session_observed = bool(session.get("started_at") or session.get("last_active_at"))
    if session_delivered_kwh is not None and session_delivered_kwh > 0.05:
        session_observed = True
    active_request_observed = delivered_kwh is not None and delivered_kwh > 0.05
    if has_active_request:
        # A historical/closed EV session must not make a new active request look
        # previously observed. Only a session explicitly tied to this request, or
        # delivered energy reported on the active request itself, counts.
        observed = bool(active_request_observed or (session_matches_active_request and session_observed))
    else:
        observed = bool(session_observed)

    return {
        "request_id": str(request_id) if request_id else None,
        "active_request_id": str(active_request_id) if active_request_id else None,
        "session_request_id": str(session_request_id) if session_request_id else None,
        "session_id": session.get("session_id") or active_request.get("session_id"),
        "session_matches_active_request": session_matches_active_request,
        "request_complete": request_complete,
        "observed": observed,
        "started_at": session.get("started_at"),
        "last_active_at": session.get("last_active_at"),
        "request_remaining_kwh": request_remaining_kwh,
        "delivered_kwh": delivered_kwh,
        "required_kwh": required_kwh,
    }


def _forecast_planned_start(
    forecast_doc: Optional[dict],
    *,
    now: datetime,
    kind: str,
    cfg: Config,
) -> Optional[datetime]:
    slots = forecast_doc.get("slots", []) if isinstance(forecast_doc, dict) else []
    if not isinstance(slots, list):
        return None
    tz = ZoneInfo(cfg.system.timezone)
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        try:
            slot_start = parse_iso_datetime(str(slot.get("slot_start", "")), tz)
        except (TypeError, ValueError):
            continue
        if slot_start < now:
            continue
        if _planned_watch_power_kw(slot, kind, cfg) > 0.05:
            return slot_start.astimezone(now.tzinfo) if now.tzinfo else slot_start
    return None


def _forecast_has_planned_start(
    forecast_doc: Optional[dict],
    *,
    planned_start: datetime,
    kind: str,
    cfg: Config,
) -> bool:
    slots = forecast_doc.get("slots", []) if isinstance(forecast_doc, dict) else []
    if not isinstance(slots, list):
        return False
    tz = ZoneInfo(cfg.system.timezone)
    target = planned_start.astimezone(tz) if planned_start.tzinfo is not None else planned_start.replace(tzinfo=tz)
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        try:
            slot_start = parse_iso_datetime(str(slot.get("slot_start", "")), tz)
        except (TypeError, ValueError):
            continue
        if slot_start == target and _planned_watch_power_kw(slot, kind, cfg) > 0.05:
            return True
    return False


def _forecast_active_window_start(
    forecast_doc: Optional[dict],
    *,
    now: datetime,
    kind: str,
    cfg: Config,
) -> Optional[datetime]:
    slots = forecast_doc.get("slots", []) if isinstance(forecast_doc, dict) else []
    if not isinstance(slots, list):
        return None
    tz = ZoneInfo(cfg.system.timezone)
    step = timedelta(minutes=cfg.system.planning_step_minutes)
    parsed: list[tuple[datetime, bool]] = []
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        try:
            slot_start = parse_iso_datetime(str(slot.get("slot_start", "")), tz)
        except (TypeError, ValueError):
            continue
        parsed.append((slot_start.astimezone(now.tzinfo) if now.tzinfo else slot_start, _planned_watch_power_kw(slot, kind, cfg) > 0.05))
    parsed.sort(key=lambda item: item[0])
    active_start: Optional[datetime] = None
    previous_start: Optional[datetime] = None
    for slot_start, active in parsed:
        if active and (active_start is None or previous_start is None or slot_start - previous_start > step):
            active_start = slot_start
        if active and slot_start <= now < slot_start + step:
            return active_start or slot_start
        if not active:
            active_start = None
        previous_start = slot_start
    return None


def update_planned_load_watch(
    detected_loads: dict,
    *,
    forecast_doc: Optional[dict],
    current_slot: Optional[dict],
    now: datetime,
    cfg: Config,
) -> dict:
    """Track planned EV/additional loads that fail to appear within 15 minutes."""

    if not isinstance(detected_loads, dict):
        return detected_loads
    previous_watch = detected_loads.get("planned_load_watch", {})
    previous_watch = previous_watch if isinstance(previous_watch, dict) else {}
    ev_context = _ev_watch_context(forecast_doc)
    watch: dict[str, dict[str, Any]] = {}
    specs = (
        {
            "kind": "ev",
            "detected_kw": float(detected_loads.get("ev", {}).get("detected_kw", 0.0) or 0.0),
            "threshold_kw": 0.2,
            "message": "Chtěli jste naplánované nabíjení auta, ale po 15 minutách není detekováno.",
        },
        {
            "kind": "additional_load",
            "detected_kw": float(detected_loads.get("measured_house_kw", 0.0) or 0.0),
            "threshold_kw": 0.2,
            "message": "Chtěli jste přídavnou zátěž, ale po 15 minutách není detekována.",
        },
    )
    for spec in specs:
        kind = spec["kind"]
        planned_kw = _planned_watch_power_kw(current_slot, kind, cfg)
        prior = previous_watch.get(kind) if isinstance(previous_watch.get(kind), dict) else {}

        if kind == "ev" and ev_context.get("request_complete"):
            watch[kind] = {
                "state": "idle",
                "planned_start": None,
                "alert_due_at": None,
                "alert_key": None,
                "request_id": ev_context.get("request_id"),
                "session_id": ev_context.get("session_id"),
                "request_complete": True,
                "ever_detected": True,
                "undetected_since": None,
            }
            continue

        planned_start = None
        if planned_kw > 0.05:
            current_start = _forecast_active_window_start(forecast_doc, now=now, kind=kind, cfg=cfg)
            if current_start is None:
                current_start = _parse_watch_datetime((current_slot or {}).get("slot_start"), now)
            planned_start = current_start or _parse_watch_datetime(prior.get("planned_start"), now) or now
        elif prior.get("state") == "waiting":
            prior_start = _parse_watch_datetime(prior.get("planned_start"), now)
            next_start = _forecast_planned_start(forecast_doc, now=now, kind=kind, cfg=cfg)
            prior_still_planned = (
                prior_start is not None
                and _forecast_has_planned_start(forecast_doc, planned_start=prior_start, kind=kind, cfg=cfg)
            )
            candidates = [value for value in (prior_start if prior_still_planned else None, next_start) if value is not None]
            planned_start = max(candidates) if candidates else None
        else:
            next_start = _forecast_planned_start(forecast_doc, now=now, kind=kind, cfg=cfg)
            if next_start is not None and next_start <= now:
                planned_start = next_start

        if kind == "additional_load":
            detected = float(spec["detected_kw"]) >= max(float(spec["threshold_kw"]), planned_kw * 0.5)
        else:
            detected = float(spec["detected_kw"]) >= float(spec["threshold_kw"])

        if planned_start is None:
            watch[kind] = {"state": "idle", "planned_start": None, "alert_due_at": None, "alert_key": None}
            continue

        prior_matches_current_ev_request = True
        if kind == "ev":
            current_request_id = ev_context.get("request_id")
            prior_request_id = prior.get("request_id")
            if current_request_id or prior_request_id:
                prior_matches_current_ev_request = bool(
                    current_request_id and prior_request_id and str(current_request_id) == str(prior_request_id)
                )
        prior_ever_detected = prior_matches_current_ev_request and bool(
            prior.get("ever_detected") or prior.get("state") == "detected"
        )
        if kind == "ev" and ev_context.get("observed"):
            prior_ever_detected = True
        ever_detected = prior_ever_detected or detected
        undetected_since: Optional[datetime] = None
        if detected:
            due_at = planned_start + timedelta(minutes=PLANNED_LOAD_MISSING_GRACE_MINUTES)
        elif ever_detected:
            undetected_since = _parse_watch_datetime(prior.get("undetected_since"), now)
            if undetected_since is None or prior.get("state") == "detected":
                undetected_since = now
            due_at = undetected_since + timedelta(minutes=PLANNED_LOAD_MISSING_GRACE_MINUTES)
        else:
            undetected_since = planned_start
            due_at = planned_start + timedelta(minutes=PLANNED_LOAD_MISSING_GRACE_MINUTES)

        state = "detected" if detected else "waiting"
        alert_key = f"executor.planned_load_missing.{kind}.{planned_start.isoformat()}"
        watch[kind] = {
            "state": state,
            "planned_start": _dt_iso(planned_start),
            "alert_due_at": _dt_iso(due_at),
            "detected_kw": round(float(spec["detected_kw"]), 3),
            "planned_kw": round(planned_kw, 3),
            "missing": (not detected) and now >= due_at,
            "alert_key": alert_key,
            "message": spec["message"],
            "ever_detected": ever_detected,
            "undetected_since": _dt_iso(undetected_since) if undetected_since is not None else None,
        }
        if kind == "ev":
            watch[kind].update({
                "request_id": ev_context.get("request_id"),
                "session_id": ev_context.get("session_id"),
                "request_complete": bool(ev_context.get("request_complete")),
            })
    detected_loads["planned_load_watch"] = watch
    return detected_loads


def ev_close_replan_allowed(
    now: datetime,
    *,
    interval_minutes: float = EV_CLOSE_REPLAN_REGULAR_CRON_INTERVAL_MINUTES,
    anchor_minute: float = EV_CLOSE_REPLAN_REGULAR_CRON_ANCHOR_MINUTE,
) -> bool:
    """Return False if a regular periodic planner run is already within ±10 minutes."""

    if interval_minutes <= 0:
        return True
    minute = now.minute + now.second / 60.0 + now.microsecond / 60_000_000.0
    offset = (minute - anchor_minute) % interval_minutes
    nearest = min(offset, interval_minutes - offset)
    return nearest > EV_CLOSE_REPLAN_REGULAR_CRON_TOLERANCE_MINUTES


def read_wallbox_state_for_detection() -> dict:
    """Read wallbox state for EV detection; never raises to executor."""

    return wallbox_client.read_wallbox_state().as_dict()


def active_ev_request(now: datetime, path: Path = REQUESTS_PATH) -> Optional[dict]:
    for item in request_store.active_requests(path, now=now):
        if isinstance(item, dict) and item.get("type") == "ev_charge":
            return item
    return None


def complete_request_satisfied_at_rebind(
    session_state: dict,
    *,
    now: datetime,
    session_path: Path = EV_SESSION_STATE_PATH,
    requests_path: Path = REQUESTS_PATH,
) -> dict:
    """Mark the EV request completed when a rebound session already delivered its energy.

    The charging itself is not touched: the session stays ACTIVE and its normal closure,
    completion message and cost still follow. The marker is one-shot (acknowledged), the
    request completion is idempotent.
    """

    if not isinstance(session_state, dict) or not session_state.get("request_satisfied_at_rebind"):
        return session_state
    session_id = str(session_state.get("session_id") or "")
    request_id = str(session_state.get("request_id") or "")
    if not session_id or not request_id or request_id.startswith("synthetic:"):
        return session_state
    request_store.complete_request(
        requests_path,
        request_id,
        now=now,
        completed_kwh=float(session_state.get("delivered_kwh", 0.0) or 0.0),
        session_id=session_id,
        reason="ev_already_delivered_at_rebind",
    )
    return ev_session.acknowledge_rebind_completion(session_path, session_id=session_id, now=now)


def trigger_ev_session_replan(
    *,
    now: datetime,
    session_path: Path = EV_SESSION_STATE_PATH,
    planner_script: Path = PLANNER_DIR / "planner.py",
    log_path: Path = PLANNER_REPLAN_LOG_PATH,
) -> dict:
    """Claim and start one detached read-only planner process."""

    claimed, state = ev_session.claim_replan(session_path, now=now)
    outcome = {
        "claimed": claimed,
        "started": False,
        "reason": state.get("last_replan_reason") or state.get("replan_reason"),
    }
    if not claimed:
        return outcome
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as log_file:
            subprocess.Popen(
                [sys.executable, str(planner_script), "--dry-run", "--verbose"],
                cwd=str(planner_script.parent),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
    except OSError as exc:
        ev_session.release_replan_claim(session_path)
        outcome["error"] = str(exc)
        return outcome
    outcome["started"] = True
    return outcome


def build_runtime_state(
    *,
    now: datetime,
    cfg: Config,
    forecast_doc: Optional[dict],
    forecast_valid: bool,
    forecast_reasons: list[str],
    current_slot: Optional[dict],
    live_state: dict,
    battery_decision: dict,
    boiler_decision: dict,
    relay_health: dict,
    detected_loads: dict,
    deviation_detected: bool,
    deviation_reason: str,
    boiler_ledger: Optional[dict] = None,
    telemetry_evidence: Optional[dict] = None,
    ev_charging_session: Optional[dict] = None,
) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "model_version": MODEL_VERSION,
        "ts": now.isoformat(),
        "config_hash": cfg.config_hash,
        "forecast": {
            "valid": forecast_valid,
            "reasons": forecast_reasons,
            "generated_at": forecast_doc.get("generated_at") if forecast_doc else None,
            "valid_until": forecast_doc.get("valid_until") if forecast_doc else None,
            "model_version": forecast_doc.get("model_version") if forecast_doc else None,
        },
        "current_slot_start": current_slot.get("slot_start") if current_slot else None,
        "live_state": live_state,
        "battery_decision": battery_decision,
        "boiler_decision": boiler_decision,
        "boiler_control_ledger": boiler_ledger or {},
        "boiler_telemetry": telemetry_evidence or {},
        "relay_health": relay_health,
        "detected_loads": detected_loads,
        "ev_charging_session": ev_charging_session or {},
        "export_limit": {
            "status": "not_owned_by_v10_executor",
            "note": "existing_check_power_out_only",
        },
        "plan_deviation": {
            "detected": deviation_detected,
            "reason": deviation_reason,
        },
        "write_gates": {
            "dry_run": cfg.system.dry_run,
            "battery_write_enabled": cfg.system.battery_write_enabled,
            "boiler_write_enabled": cfg.system.boiler_write_enabled,
        },
    }


def send_executor_alerts(
    *,
    now: datetime,
    cfg: Config,
    forecast_valid: bool,
    forecast_reasons: list[str],
    boiler_decision: dict,
    relay_health: dict,
    detected_loads: dict,
    deviation_detected: bool,
    deviation_reason: str,
    battery_decision: Optional[dict] = None,
    device_failures: Optional[dict] = None,
    actual_soc: Optional[float] = None,
    boiler_ledger: Optional[dict] = None,
    ev_charging_session: Optional[dict] = None,
    forecast_doc: Optional[dict] = None,
    ev_completion_log_path: Path = EV_CHARGING_COMPLETION_LOG_PATH,
    alert_state_path: Path = ALERT_STATE_PATH,
    ev_history_path: Path = STATE_HISTORY_PATH,
) -> list[dict]:
    """Send deduplicated executor-side alerts via notify_admins.sh."""

    outcomes: list[dict] = []
    if not forecast_valid:
        reasons = ", ".join(forecast_reasons) if forecast_reasons else "unknown"
        outcomes.append(alerting.notify_once(
            "executor.forecast_invalid",
            f"FVE ALERT: executor používá fail-safe, forecast není validní: {reasons}",
            cfg=cfg,
            state_path=alert_state_path,
            now=now,
        ))

    unexpected = detected_loads.get("unexpected_load", {}) if isinstance(detected_loads, dict) else {}
    if isinstance(unexpected, dict) and unexpected.get("active"):
        kw = unexpected.get("kw", "n/a")
        phase = unexpected.get("dominant_phase") or "unknown"
        started = unexpected.get("started_at") or "unknown"
        outcomes.append(alerting.notify_once(
            f"executor.unexpected_load.{phase}",
            f"FVE ALERT: neočekávaná zátěž {kw} kW na {phase}, od {started}. Doporučen replan.",
            cfg=cfg,
            state_path=alert_state_path,
            now=now,
        ))

    watch = detected_loads.get("planned_load_watch", {}) if isinstance(detected_loads, dict) else {}
    if isinstance(watch, dict):
        for kind, item in sorted(watch.items()):
            if not isinstance(item, dict) or not item.get("missing"):
                continue
            key = str(item.get("alert_key") or f"executor.planned_load_missing.{kind}")
            outcomes.append(alerting.notify_once(
                key,
                str(item.get("message") or "Chtěli jste naplánovanou spotřebu, ale po 15 minutách není detekována."),
                cfg=cfg,
                state_path=alert_state_path,
                now=now,
                repeat_minutes=24 * 60,
            ))

    device_failures = device_failures or {}
    relay_failures = int(device_failures.get("relay", {}).get("consecutive_failures", 0) or 0)
    inverter_failures = int(device_failures.get("inverter", {}).get("consecutive_failures", 0) or 0)
    battery_failures = int(device_failures.get("battery_eco", {}).get("consecutive_failures", 0) or 0)

    if boiler_decision.get("status") == "relay_write_verification_failed" and relay_failures >= 3:
        outcomes.append(alerting.notify_once(
            "executor.relay_write_verification_failed",
            "FVE ALERT: zápis do relé bojleru neprošel read-back verifikací. Zkontroluj relátka.",
            cfg=cfg,
            state_path=alert_state_path,
            now=now,
        ))

    if relay_health.get("relay_status_ok") is False and relay_failures >= 3:
        outcomes.append(alerting.notify_once(
            "executor.relay_status_read_failed",
            "FVE ALERT: executor nedokázal ověřit dostupnost/stav relé bojleru přes /98. Zkontroluj relátka a jejich server.",
            cfg=cfg,
            state_path=alert_state_path,
            now=now,
        ))

    if inverter_failures >= 3:
        outcomes.append(alerting.notify_once(
            "executor.inverter_read_failed_after_3",
            f"FVE ALERT: střídač se neozval ve {inverter_failures} po sobě jdoucích bězích executoru.",
            cfg=cfg, state_path=alert_state_path, now=now,
        ))
    if battery_failures >= 3:
        status = (battery_decision or {}).get("status", "unknown")
        outcomes.append(alerting.notify_once(
            "executor.eco_write_failed_after_3",
            f"FVE ALERT: zápis/ověření ECO plánu selhal ve {battery_failures} po sobě jdoucích bězích (stav {status}).",
            cfg=cfg, state_path=alert_state_path, now=now,
        ))

    # In DRY_RUN/shadow mode v10 intentionally does not control the battery, so
    # SoC can diverge from MILP trajectory. Keep the deviation in state_history,
    # but do not spam admins until real battery writes are enabled.
    soc_deviation_alert_enabled = (not cfg.system.dry_run) and cfg.system.battery_write_enabled
    if deviation_detected and deviation_reason not in ("UNEXPECTED_LOAD_REPLAN",) and soc_deviation_alert_enabled:
        outcomes.append(alerting.notify_once(
            f"executor.plan_deviation.{deviation_reason.split('_')[0] if deviation_reason else 'unknown'}",
            soc_deviation_alert_message(deviation_reason, actual_soc),
            cfg=cfg,
            state_path=alert_state_path,
            now=now,
            deduplicate_message=False,
        ))

    if isinstance(boiler_ledger, dict):
        day = boiler_state.today_entry(boiler_ledger, now.date())
        if day.get("full_detected_at") and not day.get("full_notification_sent_at"):
            delivered = float(day.get("estimated_delivered_kwh", 0.0) or 0.0)
            outcomes.append(alerting.notify_once(
                f"executor.boiler_full.{now.date().isoformat()}",
                f"Bojler je nahřátý naplno, dnes spotřeboval zhruba {delivered:.1f} kWh.",
                cfg=cfg,
                state_path=alert_state_path,
                now=now,
                repeat_minutes=24 * 60,
            ))
            if outcomes[-1].get("sent"):
                day["full_notification_sent_at"] = now.isoformat()

    if isinstance(ev_charging_session, dict):
        session_id = ev_charging_session.get("session_id")
        if ev_charging_session.get("state") == "CLOSED" and session_id and not ev_charging_session.get("completion_notification_sent_at"):
            delivered = float(ev_charging_session.get("delivered_kwh", 0.0) or 0.0)
            target = float(ev_charging_session.get("effective_target_kwh", 0.0) or 0.0)
            remaining = float(ev_charging_session.get("request_remaining_kwh", 0.0) or 0.0)
            if target > 0.0:
                remaining = max(0.0, min(remaining, target - delivered))
            cost_czk = estimate_ev_session_cost_czk(
                ev_charging_session, forecast_doc, cfg, history_path=ev_history_path,
            )
            cost_suffix = f" Cena {cost_czk} Kč." if cost_czk is not None else ""
            if remaining > 0.05:
                message = f"Nabíjení auta skončilo, odebráno {delivered:.1f} kWh z {target:.1f} kWh, zbývá {remaining:.1f} kWh.{cost_suffix}"
            else:
                message = f"Auto je nabité, spotřeba {delivered:.1f} kWh.{cost_suffix}"
            outcomes.append(alerting.notify_once(
                f"executor.ev_session_completed.{session_id}",
                message,
                cfg=cfg,
                state_path=alert_state_path,
                now=now,
                repeat_minutes=24 * 60,
            ))
            if outcomes[-1].get("sent"):
                ev_charging_session["completion_notification_sent_at"] = now.isoformat()
                ev_charging_session["estimated_cost_czk"] = cost_czk
                append_ev_completion_log(
                    ev_completion_log_path,
                    now=now,
                    message=message,
                    session_state=ev_charging_session,
                    cost_czk=cost_czk,
                )

    return outcomes


def _ev_session_completed_request_id(session_state: dict) -> str | None:
    """Return request id only when a closed session satisfies its bound request."""

    if not isinstance(session_state, dict) or session_state.get("state") != "CLOSED":
        return None
    request_id = session_state.get("request_id")
    if not request_id or str(request_id).startswith("synthetic:"):
        return None
    try:
        delivered = float(session_state.get("delivered_kwh", 0.0) or 0.0)
        target = float(session_state.get("effective_target_kwh", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if target <= 0.0:
        return None
    if target - delivered < ev_session.REPLAN_DEVIATION_KWH:
        return str(request_id)
    return None


def persist_ev_completion_notification_if_sent(
    *,
    alerts: list[dict],
    session_state: dict,
    ev_session_path: Path,
    now: datetime,
    requests_path: Path = REQUESTS_PATH,
) -> dict:
    """Persist EV completion notification time and close/continue the matching request."""

    completion_alert_sent = any(
        isinstance(outcome, dict)
        and outcome.get("sent") is True
        and str(outcome.get("key") or "").startswith("executor.ev_session_completed.")
        for outcome in alerts
    )
    if completion_alert_sent and session_state.get("session_id"):
        request_id = session_state.get("request_id")
        if request_id and not str(request_id).startswith("synthetic:"):
            session_id = str(session_state["session_id"])
            request_store.complete_ev_request_or_create_continuation(
                requests_path,
                str(request_id),
                now=now,
                delivered_kwh=float(session_state.get("delivered_kwh", 0.0) or 0.0),
                session_id=session_id,
                continuation_request_id=f"{request_id}:continuation:{session_id}",
                minimum_shortfall_kwh=ev_session.REPLAN_DEVIATION_KWH,
            )
        return ev_session.mark_completion_notification_sent(
            ev_session_path,
            session_id=str(session_state["session_id"]),
            now=now,
        )
    return session_state


async def read_live_state_or_fail(cfg: Optional[Config] = None) -> dict:
    live = await planner_module.read_live_state()
    if (cfg is None or getattr(cfg.battery, "enabled", True)) and live.get("battery_soc") is None:
        raise RuntimeError("live_state neobsahuje battery_soc")
    return live


def run_executor(
    *,
    cfg: Config,
    now: datetime,
    live_state: dict,
    forecast_path: Path = FORECAST_PATH,
    runtime_path: Path = RUNTIME_STATE_PATH,
    history_path: Path = STATE_HISTORY_PATH,
    boiler_state_path: Path = BOILER_CONTROL_STATE_PATH,
    ev_session_path: Path = EV_SESSION_STATE_PATH,
    ev_completion_log_path: Path = EV_CHARGING_COMPLETION_LOG_PATH,
    requests_path: Path = REQUESTS_PATH,
    reports_dir: str = telemetry.paths.GOODWE_REPORTS_DIR,
    verbose: bool = True,
) -> dict:
    forecast_doc = load_forecast(forecast_path)
    forecast_valid, forecast_reasons = validate_forecast(forecast_doc, cfg, now)
    current_slot = find_current_slot(forecast_doc.get("slots", []) if forecast_doc else [], now, cfg)
    if forecast_valid and current_slot is None:
        forecast_valid = False
        forecast_reasons = [*forecast_reasons, "FORECAST_CURRENT_SLOT_MISSING"]

    battery_decision = decide_battery_execution(forecast_doc, current_slot, cfg, forecast_valid, now)
    relay_health = check_relay_health()
    ledger = boiler_state.normalize_state(read_json(boiler_state_path, {}))
    readback_mask = relay_mask_from_health(relay_health)
    if relay_health.get("relay_status_ok") is True:
        accounting_mask = readback_mask
        accounting_mask_source = "relay_readback"
    else:
        accounting_mask = tuple(bool(value) for value in ledger.get("current_mask", [False, False, False]))
        accounting_mask_source = "last_confirmed_ledger_mask_relay_unavailable"
    previous_at = _parse_optional_datetime(ledger.get("previous_executor_at"), ZoneInfo(cfg.system.timezone))
    samples = telemetry.load_recent_samples(
        now=now, live_state=live_state, since=previous_at, reports_dir=reports_dir, lookback_minutes=6.0,
    )
    ledger = boiler_state.update_energy_and_baselines(
        ledger, now=now, samples=samples, relay_mask=accounting_mask, phase_power_kw=cfg.boiler.phase_power_kw,
    )
    ledger["accounting_mask_source"] = accounting_mask_source
    telemetry_evidence = telemetry.robust_evidence(
        samples, accounting_mask, cfg.boiler.phase_power_kw, now=now,
        persisted_phase_baseline_kw=ledger.get("phase_baseline_kw"),
    )
    boiler_completion = detect_boiler_full_completion(ledger, telemetry_evidence, now=now)
    ledger["boiler_full_completion"] = boiler_completion
    export_limit_state = read_export_limit_state() if forecast_valid else {
        "status": "not_read_invalid_forecast", "zero_export_active": False,
    }
    battery_failure = update_device_failure_counter(
        "battery_eco",
        True if battery_decision.get("status") == "battery_disabled" else battery_decision.get("status") not in ("eco_write_failed", "eco_write_verification_failed"),
        now=now,
    )
    boiler_decision = decide_boiler_execution(
        current_slot,
        live_state,
        cfg,
        forecast_valid,
        relay_health=relay_health,
        forecast_doc=forecast_doc,
        now=now,
        telemetry_evidence=telemetry_evidence,
        ledger=ledger,
        export_limit_state=export_limit_state,
    )
    relay_cycle_healthy = (
        relay_health.get("relay_status_ok") is True
        and boiler_decision.get("status") != "relay_write_verification_failed"
    )
    relay_failure = update_device_failure_counter("relay", relay_cycle_healthy, now=now)
    confirmed_post_mask = accounting_mask
    confirmed_mask_source = accounting_mask_source
    adapter_result = boiler_decision.get("adapter_result", {})
    adapter_after_mask = adapter_result.get("after_mask") if isinstance(adapter_result, dict) else None
    if isinstance(adapter_after_mask, list) and len(adapter_after_mask) == 3 and all(isinstance(value, bool) for value in adapter_after_mask):
        confirmed_post_mask = tuple(adapter_after_mask)
        confirmed_mask_source = "relay_adapter_final_readback"
    elif boiler_decision.get("status") == "relay_written":
        target_mask = boiler_decision.get("target_mask")
        if isinstance(target_mask, list) and len(target_mask) == 3:
            confirmed_post_mask = tuple(bool(value) for value in target_mask)
            confirmed_mask_source = "verified_target"
    ledger = boiler_state.record_mask_transition(
        ledger, old_mask=accounting_mask, new_mask=confirmed_post_mask, now=now,
    )
    ledger = finalize_curtailment_probe(
        ledger,
        transition=(boiler_decision.get("evidence", {}).get("curtailment_probe") if isinstance(boiler_decision.get("evidence"), dict) else None),
        decision=boiler_decision,
        confirmed_mask=confirmed_post_mask,
        now=now,
        cfg=cfg,
    )
    ledger["current_mask_source"] = confirmed_mask_source
    atomic_write_json(boiler_state_path, ledger)
    wallbox_state = read_wallbox_state_for_detection()
    session_state = ev_session.update_persisted_session(
        ev_session_path,
        now=now,
        wallbox=wallbox_state,
        active_ev_request=active_ev_request(now, requests_path),
    )
    # A session rebound to a request whose energy was already delivered completes the request
    # BEFORE the replan is started, so the planner sees it as done. Charging is not touched.
    session_state = complete_request_satisfied_at_rebind(
        session_state, now=now, session_path=ev_session_path, requests_path=requests_path,
    )
    session_replan = {"claimed": False, "started": False, "reason": session_state.get("replan_reason")}
    replan_reason = str(session_state.get("replan_reason") or "")
    if session_state.get("replan_required") and replan_reason.startswith("EV_SESSION_CLOSED") and not ev_close_replan_allowed(now):
        claimed, claimed_state = ev_session.claim_replan(ev_session_path, now=now)
        session_replan.update({
            "claimed": claimed,
            "started": False,
            "reason": claimed_state.get("last_replan_reason") or claimed_state.get("replan_reason"),
            "skipped_near_regular_replan": True,
        })
        session_state = claimed_state
    else:
        session_replan = trigger_ev_session_replan(now=now, session_path=ev_session_path)
    detected_loads = detect_runtime_loads(
        now=now,
        cfg=cfg,
        live_state=live_state,
        current_slot=current_slot,
        boiler_ledger=ledger,
        telemetry_evidence=telemetry_evidence,
        history_path=history_path,
        detector_path=DETECTED_LOADS_PATH,
        wallbox_state=wallbox_state,
    )
    detected_loads = update_planned_load_watch(
        detected_loads,
        forecast_doc=forecast_doc,
        current_slot=current_slot,
        now=now,
        cfg=cfg,
    )
    deviation_detected, deviation_reason = detect_plan_deviation(current_slot, live_state, cfg, now=now)
    if detected_loads.get("unexpected_load", {}).get("replan_recommended"):
        deviation_detected = True
        deviation_reason = "UNEXPECTED_LOAD_REPLAN"

    runtime = build_runtime_state(
        now=now,
        cfg=cfg,
        forecast_doc=forecast_doc,
        forecast_valid=forecast_valid,
        forecast_reasons=forecast_reasons,
        current_slot=current_slot,
        live_state=live_state,
        battery_decision=battery_decision,
        boiler_decision=boiler_decision,
        relay_health=relay_health,
        detected_loads=detected_loads,
        deviation_detected=deviation_detected,
        deviation_reason=deviation_reason,
        boiler_ledger=ledger,
        telemetry_evidence=telemetry_evidence,
        ev_charging_session=session_state,
    )
    runtime["export_limit"] = export_limit_state
    runtime["ev_session_replan"] = session_replan
    runtime["device_failures"] = {"relay": relay_failure, "battery_eco": battery_failure}
    alerts = send_executor_alerts(
        now=now,
        cfg=cfg,
        forecast_valid=forecast_valid,
        forecast_reasons=forecast_reasons,
        boiler_decision=boiler_decision,
        relay_health=relay_health,
        battery_decision=battery_decision,
        device_failures=runtime["device_failures"],
        detected_loads=detected_loads,
        deviation_detected=deviation_detected,
        deviation_reason=deviation_reason,
        actual_soc=live_state.get("battery_soc"),
        boiler_ledger=ledger,
        ev_charging_session=session_state,
        forecast_doc=forecast_doc,
        ev_completion_log_path=ev_completion_log_path,
        ev_history_path=history_path,
    )
    if isinstance(ledger, dict):
        today = boiler_state.today_entry(ledger, now.date())
        if today.get("full_notification_sent_at"):
            atomic_write_json(boiler_state_path, ledger)
    session_state = persist_ev_completion_notification_if_sent(
        alerts=alerts,
        session_state=session_state,
        ev_session_path=ev_session_path,
        now=now,
        requests_path=requests_path,
    )
    runtime["ev_charging_session"] = session_state
    runtime["alerts"] = alerts
    atomic_write_json(DETECTED_LOADS_PATH, detected_loads)
    atomic_write_json(runtime_path, runtime)
    append_jsonl(history_path, runtime)
    log(
        f"runtime_state zapsán, forecast_valid={forecast_valid}, "
        f"battery={battery_decision['status']}, boiler={boiler_decision['status']}",
        verbose=verbose,
    )
    return runtime


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="executor.py v11 production tactical layer")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Cesta ke config.toml")
    parser.add_argument("--forecast", default=str(FORECAST_PATH), help="Cesta k forecast_48h.json")
    parser.add_argument("--runtime", default=str(RUNTIME_STATE_PATH), help="Výstupní runtime_state.json")
    parser.add_argument("--history", default=str(STATE_HISTORY_PATH), help="Append-only state_history.jsonl")
    parser.add_argument("--ev-completion-log", default=str(EV_CHARGING_COMPLETION_LOG_PATH), help="Append-only log pouze pro ukončení EV nabíjení")
    parser.add_argument("--initial-soc", type=float, default=None, help="Testovací override SoC; přeskočí live GoodWe read")
    parser.add_argument("--verbose", action="store_true", help="Verbose log na stdout")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2

    now = datetime.now(ZoneInfo(cfg.system.timezone))
    log(f"=== executor.py v11 start (version={VERSION}, dry_run={cfg.system.dry_run}) ===", verbose=args.verbose)

    if args.initial_soc is not None:
        live_state = {
            "inverter_reachable": False,
            "battery_soc": args.initial_soc,
            "source": "--initial-soc",
        }
    else:
        try:
            live_state = asyncio.run(read_live_state_or_fail(cfg))
        except Exception as e:
            print(f"CHYBA: nelze přečíst live stav střídače: {e}", file=sys.stderr)
            failure = update_device_failure_counter("inverter", False, now=now)
            if failure["consecutive_failures"] >= 3:
                alerting.notify_once(
                    "executor.inverter_read_failed_after_3",
                    f"FVE ALERT: střídač se neozval ve {failure['consecutive_failures']} po sobě jdoucích bězích executoru: {e}",
                    cfg=cfg,
                    state_path=ALERT_STATE_PATH,
                    now=now,
                )
            return 3

    update_device_failure_counter("inverter", True, now=now)

    run_executor(
        cfg=cfg,
        now=now,
        live_state=live_state,
        forecast_path=Path(args.forecast),
        runtime_path=Path(args.runtime),
        history_path=Path(args.history),
        ev_completion_log_path=Path(args.ev_completion_log),
        verbose=args.verbose,
    )
    log("=== executor.py v11 konec ===", verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
