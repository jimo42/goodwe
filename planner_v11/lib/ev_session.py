"""Persistent physical EV charging-session state machine.

VERSION = "1.7"

Changelog:
- v1.7 (2026-12-15): Rebind a running synthetic session to a real EV request that
  arrives after charging has already started (the 6 kWh default target is replaced by the
  energy of the request; energy already delivered counts towards it), request a replan
  and report when the already delivered energy satisfies the request.
- v1.6 (2026-10-05): Accumulate EV energy across wallbox counter resets
  within one physical charging session.
- v1.5 (2026-10-02): Raise EV active-power threshold to 20 W and keep already
  closed sessions closed when wallbox energy measurements are incomplete.
- v1.4 (2026-10-02): Close existing EV sessions after prolonged below-threshold
  wallbox power even when the energy counter is temporarily incomplete.
- v1.3 (2026-09-25): Do not bootstrap new EV sessions from below-threshold
  wallbox power samples; completed requests are persisted separately.
- v1.2 (2026-09-04): Request a replan on every EV session close; executor may
  skip starting it only when a regular planner run is already near.
- v1.1 (2026-08-10): Add a session-identity guarded persistence helper for
  completion notification delivery metadata.
- v1.0 (2026-08-07): Track wallbox-backed ACTIVE/PAUSED/CLOSED sessions,
  bind one user or synthetic target, and provide atomic replan claims.

The wallbox session counter is authoritative and already expressed in kWh,
but some wallbox faults can restart that counter while the car resumes within
the same physical charging session. Such resets are accumulated via an offset.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import request_store


VERSION = "1.7"
SCHEMA_VERSION = 1

MAX_SESSION_KWH = 9.0
SYNTHETIC_TARGET_KWH = 6.0
ACTIVE_POWER_THRESHOLD_W = 20.0
SESSION_END_GAP_MINUTES = 30.0
REPLAN_DEVIATION_KWH = 2.0

ACTIVE_STATES = ("ACTIVE", "PAUSED")


def _iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _parse_datetime(value: Any, now: datetime) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=now.tzinfo)
    if now.tzinfo is not None:
        return parsed.astimezone(now.tzinfo)
    return parsed


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def request_identity(request: dict[str, Any] | None) -> str | None:
    if not isinstance(request, dict):
        return None
    value = request.get("id") or request.get("request_id")
    return str(value) if value else None


def effective_request_target(request: dict[str, Any] | None) -> tuple[float, float]:
    """Return (original, effective) user target, defensively capped at 9 kWh."""

    if not isinstance(request, dict):
        return SYNTHETIC_TARGET_KWH, SYNTHETIC_TARGET_KWH
    original = max(0.0, _float(
        request.get("requested_ac_kwh_original", request.get("required_ac_kwh")),
        SYNTHETIC_TARGET_KWH,
    ))
    return original, min(original, MAX_SESSION_KWH)


def notification_window(request: dict[str, Any] | None) -> tuple[str | None, str | None]:
    metadata = request.get("ev_schedule_notification") if isinstance(request, dict) else None
    if not isinstance(metadata, dict):
        return None, None
    start = metadata.get("last_notified_start") or metadata.get("initial_notified_start")
    end = metadata.get("last_notified_end") or metadata.get("initial_notified_end")
    return (str(start) if start else None, str(end) if end else None)


def idle_state(now: datetime, wallbox: dict[str, Any] | None = None) -> dict[str, Any]:
    wallbox = wallbox if isinstance(wallbox, dict) else {}
    return {
        "schema_version": SCHEMA_VERSION,
        "session_version": VERSION,
        "state": "IDLE",
        "measurement_available": bool(wallbox.get("available")),
        "measurement_source": wallbox.get("source") or "unavailable",
        "measurement_error": wallbox.get("error"),
        "current_power_w": wallbox.get("charging_power_w"),
        "updated_at": _iso(now),
        "replan_required": False,
        "replan_reason": None,
        "replan_claimed_at": None,
    }


def read_state(path: Path) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def write_state(path: Path, state: dict[str, Any]) -> None:
    request_store.atomic_write_json(path, state)


def mark_completion_notification_sent(path: Path, *, session_id: str, now: datetime) -> dict[str, Any]:
    """Mark only the current matching session once without reverting replan claims."""

    with request_store.request_store_lock(path):
        current = read_state(path)
        if current.get("session_id") != session_id:
            return current
        if current.get("completion_notification_sent_at"):
            return current
        current["completion_notification_sent_at"] = _iso(now)
        write_state(path, current)
        return current


def _start_session(
    *,
    now: datetime,
    wallbox: dict[str, Any],
    active_ev_request: dict[str, Any] | None,
) -> dict[str, Any]:
    stamp = _iso(now)
    counter = max(0.0, _float(wallbox.get("charging_energy_kwh")))
    delivered = min(counter, MAX_SESSION_KWH)
    user_id = request_identity(active_ev_request)
    source = "user" if user_id else "synthetic"
    session_id = f"ev-{now.strftime('%Y%m%dT%H%M%S%z')}"
    request_id = user_id or f"synthetic:{session_id}"
    original, target = effective_request_target(active_ev_request)
    accepted_start, accepted_end = notification_window(active_ev_request)
    return {
        "schema_version": SCHEMA_VERSION,
        "session_version": VERSION,
        "session_id": session_id,
        "state": "ACTIVE",
        "request_id": request_id,
        "request_source": source,
        "requested_ac_kwh_original": round(original, 3),
        "effective_target_kwh": round(target, 3),
        "started_at": stamp,
        "last_active_at": stamp,
        "low_power_since": None,
        "paused_at": None,
        "closed_at": None,
        "wallbox_counter_start_kwh": round(counter, 3),
        "wallbox_counter_last_kwh": round(counter, 3),
        "wallbox_counter_raw_kwh": round(counter, 3),
        "wallbox_counter_offset_kwh": 0.0,
        "delivered_kwh": round(delivered, 3),
        "request_credited_kwh": round(min(delivered, target), 3),
        "request_remaining_kwh": round(max(0.0, target - delivered), 3),
        "physical_remaining_to_max_kwh": round(max(0.0, MAX_SESSION_KWH - delivered), 3),
        "current_power_w": round(max(0.0, _float(wallbox.get("charging_power_w"))), 1),
        "measurement_available": True,
        "measurement_source": "wallbox_api",
        "measurement_error": None,
        "counter_reset_observed": False,
        "window_locked": True,
        "accepted_window_start": accepted_start,
        "accepted_window_end": accepted_end,
        "replan_required": True,
        "replan_reason": "EV_SESSION_STARTED",
        "replan_claimed_at": None,
        "updated_at": stamp,
    }


def _start_paused_session(
    *,
    now: datetime,
    wallbox: dict[str, Any],
    active_ev_request: dict[str, Any] | None,
) -> dict[str, Any]:
    """Bootstrap an already-running physical session first seen in low-power tail."""

    state = _start_session(
        now=now, wallbox=wallbox, active_ev_request=active_ev_request
    )
    stamp = _iso(now)
    state.update({
        "state": "PAUSED",
        "last_active_at": None,
        "low_power_since": stamp,
        "paused_at": stamp,
        "bootstrap_from_low_power": True,
        "replan_reason": "EV_SESSION_DISCOVERED_PAUSED",
    })
    return state


def _update_energy(state: dict[str, Any], wallbox: dict[str, Any]) -> None:
    raw_counter = max(0.0, _float(wallbox.get("charging_energy_kwh")))
    previous = max(0.0, _float(state.get("delivered_kwh")))
    last_raw = max(0.0, _float(
        state.get("wallbox_counter_raw_kwh", state.get("wallbox_counter_last_kwh"))
    ))
    offset = max(0.0, _float(state.get("wallbox_counter_offset_kwh")))

    if raw_counter + 0.05 < last_raw:
        # The wallbox restarted its per-charge counter while this logical EV
        # session was only paused (for example after a wallbox fault/retry).
        # Keep previously credited energy as an offset and add the new counter
        # instead of dropping the resumed charging segment.
        state["counter_reset_observed"] = True
        offset = previous

    measured = min(offset + raw_counter, MAX_SESSION_KWH)
    delivered = max(previous, measured)
    target = min(MAX_SESSION_KWH, max(0.0, _float(state.get("effective_target_kwh"))))
    state["wallbox_counter_last_kwh"] = round(raw_counter, 3)
    state["wallbox_counter_raw_kwh"] = round(raw_counter, 3)
    state["wallbox_counter_offset_kwh"] = round(offset, 3)
    state["delivered_kwh"] = round(delivered, 3)
    state["request_credited_kwh"] = round(min(delivered, target), 3)
    state["request_remaining_kwh"] = round(max(0.0, target - delivered), 3)
    state["physical_remaining_to_max_kwh"] = round(max(0.0, MAX_SESSION_KWH - delivered), 3)



def _advance_low_power_session(state: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    """Pause or close an existing session after continuous below-threshold power."""

    low_since = _parse_datetime(state.get("low_power_since"), now)
    if low_since is None:
        low_since = now
        state["low_power_since"] = _iso(now)
        state["paused_at"] = _iso(now)
    if now - low_since <= timedelta(minutes=SESSION_END_GAP_MINUTES):
        state["state"] = "PAUSED"
        state["window_locked"] = True
        return state

    state["state"] = "CLOSED"
    state["closed_at"] = _iso(now)
    state["window_locked"] = False
    delivered = max(0.0, _float(state.get("delivered_kwh")))
    target = max(0.0, _float(state.get("effective_target_kwh")))
    deviation = round(delivered - target, 3)
    state["final_deviation_kwh"] = deviation
    state["replan_required"] = True
    state["replan_reason"] = "EV_SESSION_CLOSED_DEVIATION" if abs(deviation) >= REPLAN_DEVIATION_KWH else "EV_SESSION_CLOSED"
    state["replan_claimed_at"] = None
    return state


def _is_synthetic(state: dict[str, Any]) -> bool:
    return (
        state.get("request_source") == "synthetic"
        or str(state.get("request_id") or "").startswith("synthetic:")
    )


def rebind_synthetic_session(
    state: dict[str, Any],
    active_ev_request: dict[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Bind a running synthetic session to a real EV request that appeared later.

    Charging often starts a moment before (or well before) the user's request is stored;
    the session was then created with the 6 kWh default. The target is taken from the
    request (never the default), already delivered energy is credited, the planner is
    asked to replan and `request_satisfied_at_rebind` tells the executor that the
    request is already covered (the charging itself continues untouched).
    """

    request_id = request_identity(active_ev_request)
    if (
        not request_id
        or state.get("state") not in ACTIVE_STATES
        or not _is_synthetic(state)
        or request_id == state.get("request_id")
    ):
        return state

    original, target = effective_request_target(active_ev_request)
    delivered = max(0.0, _float(state.get("delivered_kwh")))
    accepted_start, accepted_end = notification_window(active_ev_request)
    stamp = _iso(now)
    state.update({
        "request_id": request_id,
        "request_source": "user",
        "requested_ac_kwh_original": round(original, 3),
        "effective_target_kwh": round(target, 3),
        "request_credited_kwh": round(min(delivered, target), 3),
        "request_remaining_kwh": round(max(0.0, target - delivered), 3),
        "rebound_from_request_id": state.get("request_id"),
        "rebound_at": stamp,
        "window_locked": True,
        "accepted_window_start": accepted_start,
        "accepted_window_end": accepted_end,
        "replan_required": True,
        "replan_reason": "EV_SESSION_REBOUND",
        "replan_claimed_at": None,
        "updated_at": stamp,
    })
    if target > 0.0 and delivered + 1e-6 >= target:
        state["request_satisfied_at_rebind"] = True
    return state


def update_session(
    previous: dict[str, Any] | None,
    *,
    now: datetime,
    wallbox: dict[str, Any] | None,
    active_ev_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Advance one physical session from one direct wallbox sample.

    Unavailable API samples preserve an existing session and never advance its
    low-power timer. A continuous available low-power interval closes only when
    it is strictly longer than 30 minutes.

    A running synthetic session is rebound to a real active EV request on every
    call (see `rebind_synthetic_session`).
    """

    state = _update_session_core(
        previous, now=now, wallbox=wallbox, active_ev_request=active_ev_request,
    )
    # Every run: a running session that was started without a request (synthetic 6 kWh)
    # is bound to the real request as soon as one exists.
    return rebind_synthetic_session(state, active_ev_request, now=now)


def _update_session_core(
    previous: dict[str, Any] | None,
    *,
    now: datetime,
    wallbox: dict[str, Any] | None,
    active_ev_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    old = previous if isinstance(previous, dict) else {}
    wallbox = wallbox if isinstance(wallbox, dict) else {}
    old_state = str(old.get("state") or "IDLE")
    measurement_complete = (
        wallbox.get("available")
        and wallbox.get("charging_power_w") is not None
        and wallbox.get("charging_energy_kwh") is not None
    )
    if not measurement_complete:
        if old_state not in (*ACTIVE_STATES, "CLOSED"):
            state = idle_state(now, wallbox)
            state["measurement_available"] = False
            if wallbox.get("available"):
                state["measurement_error"] = "wallbox chargedata power/energy is incomplete"
            return state
        state = dict(old)
        state["measurement_available"] = False
        state["measurement_source"] = wallbox.get("source") or "unavailable"
        state["measurement_error"] = (
            wallbox.get("error")
            or "wallbox chargedata power/energy is incomplete"
        )
        power_available = wallbox.get("available") and wallbox.get("charging_power_w") is not None
        if power_available:
            power_w = max(0.0, _float(wallbox.get("charging_power_w")))
            state["current_power_w"] = round(power_w, 1)
            state["updated_at"] = _iso(now)
            if old_state == "CLOSED":
                return state
            if old_state in ACTIVE_STATES and power_w <= ACTIVE_POWER_THRESHOLD_W:
                state["closure_power_source"] = "incomplete_wallbox_power"
                return _advance_low_power_session(state, now=now)
            if power_w > ACTIVE_POWER_THRESHOLD_W:
                state["state"] = "ACTIVE"
                state["last_active_at"] = _iso(now)
                state["low_power_since"] = None
                state["paused_at"] = None
                state["closed_at"] = None
                state["window_locked"] = True
            return state
        state["current_power_w"] = None
        state["updated_at"] = _iso(now)
        return state

    power_w = max(0.0, _float(wallbox.get("charging_power_w")))
    counter_kwh = max(0.0, _float(wallbox.get("charging_energy_kwh")))
    is_active = power_w > ACTIVE_POWER_THRESHOLD_W
    if old_state == "CLOSED":
        if is_active:
            return _start_session(now=now, wallbox=wallbox, active_ev_request=active_ev_request)
        state = dict(old)
        state["measurement_available"] = True
        state["measurement_source"] = "wallbox_api"
        state["measurement_error"] = None
        state["current_power_w"] = round(power_w, 1)
        state["updated_at"] = _iso(now)
        return state
    if old_state == "IDLE":
        if is_active:
            return _start_session(now=now, wallbox=wallbox, active_ev_request=active_ev_request)
        # A non-zero wallbox counter with below-threshold power can be stale or
        # residual API state. Do not bootstrap a new PAUSED session from it; wait
        # for an above-threshold sample to prove that charging really started.
        return idle_state(now, wallbox)

    state = dict(old)
    state["measurement_available"] = True
    state["measurement_source"] = "wallbox_api"
    state["measurement_error"] = None
    state["current_power_w"] = round(power_w, 1)
    state["updated_at"] = _iso(now)
    _update_energy(state, wallbox)

    if is_active:
        state["state"] = "ACTIVE"
        state["last_active_at"] = _iso(now)
        state["low_power_since"] = None
        state["paused_at"] = None
        state["closed_at"] = None
        state["window_locked"] = True
        return state

    return _advance_low_power_session(state, now=now)


def update_persisted_session(
    path: Path,
    *,
    now: datetime,
    wallbox: dict[str, Any] | None,
    active_ev_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with request_store.request_store_lock(path):
        state = update_session(
            read_state(path), now=now, wallbox=wallbox, active_ev_request=active_ev_request
        )
        write_state(path, state)
        return state


def acknowledge_rebind_completion(path: Path, *, session_id: str, now: datetime) -> dict[str, Any]:
    """Clear the one-shot `request_satisfied_at_rebind` flag after the request was completed."""

    with request_store.request_store_lock(path):
        state = read_state(path)
        if state.get("session_id") != session_id or not state.get("request_satisfied_at_rebind"):
            return state
        state.pop("request_satisfied_at_rebind", None)
        state["request_completed_at_rebind"] = _iso(now)
        write_state(path, state)
        return state


def claim_replan(path: Path, *, now: datetime) -> tuple[bool, dict[str, Any]]:
    """Atomically claim one pending replan; repeated executor runs return False."""

    with request_store.request_store_lock(path):
        state = read_state(path)
        if not state.get("replan_required") or state.get("replan_claimed_at"):
            return False, state
        state["replan_claimed_at"] = _iso(now)
        state["last_replan_reason"] = state.get("replan_reason")
        state["replan_required"] = False
        write_state(path, state)
        return True, state


def release_replan_claim(path: Path, *, reason: str | None = None) -> None:
    """Restore a claim after process-start failure so a later executor can retry."""

    with request_store.request_store_lock(path):
        state = read_state(path)
        if not state.get("replan_claimed_at"):
            return
        state["replan_required"] = True
        state["replan_reason"] = reason or state.get("last_replan_reason")
        state["replan_claimed_at"] = None
        write_state(path, state)
