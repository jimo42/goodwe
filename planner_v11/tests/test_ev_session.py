from datetime import datetime, timedelta
from pathlib import Path
import shutil
import tempfile
from zoneinfo import ZoneInfo

from lib import ev_session


TZ = ZoneInfo("Europe/Prague")


def test_completion_notification_marker_preserves_replan_claim():
    now = datetime(2026, 8, 10, 17, 0, tzinfo=TZ)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_marker_"))
    path = tmp / "ev.json"
    try:
        ev_session.write_state(path, {
            "session_id": "ev-current", "state": "CLOSED",
            "replan_required": False, "replan_claimed_at": now.isoformat(),
        })
        marked = ev_session.mark_completion_notification_sent(
            path, session_id="ev-current", now=now,
        )
        assert marked["replan_claimed_at"] == now.isoformat()
        assert marked["completion_notification_sent_at"] == now.isoformat(timespec="seconds")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _wallbox(power_w: float, energy_kwh: float) -> dict:
    return {
        "available": True,
        "charging_power_w": power_w,
        "charging_energy_kwh": energy_kwh,
        "source": "salia.chargedata",
        "error": None,
    }


def test_synthetic_session_uses_direct_counter_and_six_kwh_target():
    now = datetime(2026, 8, 7, 12, 0, tzinfo=TZ)
    state = ev_session.update_session({}, now=now, wallbox=_wallbox(3060, 6.89))
    assert state["state"] == "ACTIVE"
    assert state["request_source"] == "synthetic"
    assert state["effective_target_kwh"] == 6.0
    assert state["delivered_kwh"] == 6.89
    assert state["physical_remaining_to_max_kwh"] == 2.11


def test_first_low_power_sample_with_counter_does_not_bootstrap_session():
    now = datetime(2026, 8, 7, 18, 0, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 8.0}
    state = ev_session.update_session({}, now=now, wallbox=_wallbox(6, 7.9), active_ev_request=request)
    assert state["state"] == "IDLE"
    assert state["current_power_w"] == 6
    assert "request_id" not in state
    assert not state.get("bootstrap_from_low_power")
    assert state["replan_required"] is False


def test_low_power_request_waits_for_above_threshold_sample_to_start_session():
    start = datetime(2026, 8, 7, 18, 0, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 8.0}
    idle = ev_session.update_session({}, now=start, wallbox=_wallbox(6, 0.01), active_ev_request=request)
    active = ev_session.update_session(idle, now=start + timedelta(minutes=5), wallbox=_wallbox(3060, 0.2), active_ev_request=request)
    assert active["state"] == "ACTIVE"
    assert active["request_id"] == "ev-1"
    assert active["delivered_kwh"] == 0.2


def test_user_target_is_capped_and_original_is_audited():
    now = datetime(2026, 8, 7, 12, 0, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 12.0}
    state = ev_session.update_session({}, now=now, wallbox=_wallbox(1000, 0.5), active_ev_request=request)
    assert state["requested_ac_kwh_original"] == 12.0
    assert state["effective_target_kwh"] == 9.0


def test_exactly_thirty_minutes_is_same_session_and_resume_keeps_id():
    start = datetime(2026, 8, 7, 12, 0, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3060, 1.0))
    paused = ev_session.update_session(active, now=start + timedelta(minutes=5), wallbox=_wallbox(7, 1.1))
    exact = ev_session.update_session(paused, now=start + timedelta(minutes=35), wallbox=_wallbox(6, 1.1))
    resumed = ev_session.update_session(exact, now=start + timedelta(minutes=36), wallbox=_wallbox(2500, 1.2))
    assert exact["state"] == "PAUSED"
    assert resumed["state"] == "ACTIVE"
    assert resumed["session_id"] == active["session_id"]


def test_more_than_thirty_minutes_closes_and_large_deviation_replans():
    start = datetime(2026, 8, 7, 12, 0, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 8.0}
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3060, 3.0), active_ev_request=request)
    paused = ev_session.update_session(active, now=start + timedelta(minutes=5), wallbox=_wallbox(7, 3.0))
    closed = ev_session.update_session(paused, now=start + timedelta(minutes=36), wallbox=_wallbox(7, 3.0))
    assert closed["state"] == "CLOSED"
    assert closed["final_deviation_kwh"] == -5.0
    assert closed["replan_reason"] == "EV_SESSION_CLOSED_DEVIATION"


def test_api_outage_preserves_pause_clock_and_energy():
    start = datetime(2026, 8, 7, 12, 0, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3060, 2.0))
    paused = ev_session.update_session(active, now=start + timedelta(minutes=5), wallbox=_wallbox(5, 2.1))
    unavailable = ev_session.update_session(
        paused,
        now=start + timedelta(hours=2),
        wallbox={"available": False, "source": "unavailable", "error": "timeout"},
    )
    assert unavailable["state"] == "PAUSED"
    assert unavailable["low_power_since"] == paused["low_power_since"]
    assert unavailable["delivered_kwh"] == paused["delivered_kwh"]


def test_incomplete_low_power_sample_starts_pause_clock_without_energy_update():
    start = datetime(2026, 10, 1, 14, 28, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 7.0}
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(2119, 6.72), active_ev_request=request)

    paused = ev_session.update_session(
        active,
        now=start + timedelta(minutes=5),
        wallbox={
            "available": True,
            "charging_power_w": 9.9,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
    )

    assert paused["state"] == "PAUSED"
    assert paused["measurement_available"] is False
    assert paused["measurement_error"] == "wallbox chargedata power/energy is incomplete"
    assert paused["current_power_w"] == 9.9
    assert paused["low_power_since"] == "2026-10-01T14:33:00+02:00"
    assert paused["delivered_kwh"] == 6.72


def test_incomplete_idle_power_sample_uses_twenty_watt_threshold():
    start = datetime(2026, 10, 1, 14, 28, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 7.0}
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(2119, 6.72), active_ev_request=request)

    paused = ev_session.update_session(
        active,
        now=start + timedelta(minutes=5),
        wallbox={
            "available": True,
            "charging_power_w": 10.6,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
    )

    assert ev_session.ACTIVE_POWER_THRESHOLD_W == 20.0
    assert paused["state"] == "PAUSED"
    assert paused["measurement_available"] is False
    assert paused["current_power_w"] == 10.6
    assert paused["low_power_since"] == "2026-10-01T14:33:00+02:00"
    assert paused["delivered_kwh"] == 6.72


def test_incomplete_low_power_sample_closes_after_gap_with_last_known_energy():
    start = datetime(2026, 10, 1, 14, 28, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 7.0}
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(2119, 6.72), active_ev_request=request)
    paused = ev_session.update_session(
        active,
        now=start + timedelta(minutes=5),
        wallbox={
            "available": True,
            "charging_power_w": 9.9,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
    )

    closed = ev_session.update_session(
        paused,
        now=start + timedelta(minutes=36),
        wallbox={
            "available": True,
            "charging_power_w": 9.9,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
    )

    assert closed["state"] == "CLOSED"
    assert closed["closed_at"] == "2026-10-01T15:04:00+02:00"
    assert closed["delivered_kwh"] == 6.72
    assert closed["final_deviation_kwh"] == -0.28
    assert closed["replan_required"] is True
    assert closed["replan_reason"] == "EV_SESSION_CLOSED"
    assert closed["closure_power_source"] == "incomplete_wallbox_power"


def test_closed_session_stays_closed_on_incomplete_idle_wallbox_power():
    now = datetime(2026, 10, 2, 12, 30, tzinfo=TZ)
    previous = {
        "session_id": "ev-old",
        "state": "CLOSED",
        "request_id": "old-request",
        "delivered_kwh": 6.72,
        "closed_at": "2026-10-01T15:04:00+02:00",
        "current_power_w": 0.0,
    }

    state = ev_session.update_session(
        previous,
        now=now,
        wallbox={
            "available": True,
            "charging_power_w": 10.6,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
        active_ev_request={"id": "new-request", "required_ac_kwh": 9.0},
    )

    assert state["state"] == "CLOSED"
    assert state["closed_at"] == "2026-10-01T15:04:00+02:00"
    assert state["request_id"] == "old-request"
    assert state["measurement_available"] is False
    assert state["measurement_error"] == "wallbox chargedata power/energy is incomplete"
    assert state["measurement_source"] == "l1_current_voltage"
    assert state["current_power_w"] == 10.6
    assert state["updated_at"] == "2026-10-02T12:30:00+02:00"


def test_incomplete_active_power_keeps_session_active_without_energy_update():
    start = datetime(2026, 10, 1, 14, 28, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(2119, 6.72))

    still_active = ev_session.update_session(
        active,
        now=start + timedelta(minutes=5),
        wallbox={
            "available": True,
            "charging_power_w": 1800.0,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
    )

    assert still_active["state"] == "ACTIVE"
    assert still_active["current_power_w"] == 1800.0
    assert still_active["last_active_at"] == "2026-10-01T14:33:00+02:00"
    assert still_active["low_power_since"] is None
    assert still_active["delivered_kwh"] == 6.72


def test_wallbox_counter_reset_within_paused_session_accumulates_resumed_energy():
    start = datetime(2026, 10, 5, 14, 28, tzinfo=TZ)
    request = {"id": "ev-1", "required_ac_kwh": 9.0}
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3060, 6.71), active_ev_request=request)
    paused = ev_session.update_session(
        active,
        now=start + timedelta(minutes=5),
        wallbox={
            "available": True,
            "charging_power_w": 10.7,
            "charging_energy_kwh": None,
            "source": "l1_current_voltage",
            "error": None,
        },
        active_ev_request=request,
    )

    resumed = ev_session.update_session(paused, now=start + timedelta(minutes=30), wallbox=_wallbox(3033, 0.10), active_ev_request=request)
    later = ev_session.update_session(resumed, now=start + timedelta(minutes=95), wallbox=_wallbox(503, 1.82), active_ev_request=request)

    assert resumed["counter_reset_observed"] is True
    assert resumed["wallbox_counter_offset_kwh"] == 6.71
    assert resumed["delivered_kwh"] == 6.81
    assert later["wallbox_counter_offset_kwh"] == 6.71
    assert later["wallbox_counter_raw_kwh"] == 1.82
    assert later["delivered_kwh"] == 8.53
    assert later["request_credited_kwh"] == 8.53
    assert later["request_remaining_kwh"] == 0.47


def test_replan_claim_is_idempotent():
    now = datetime(2026, 8, 7, 12, 0, tzinfo=TZ)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_session_"))
    try:
        path = tmp / "ev_session.json"
        ev_session.write_state(path, {"replan_required": True, "replan_reason": "EV_SESSION_STARTED"})
        first, _ = ev_session.claim_replan(path, now=now)
        second, state = ev_session.claim_replan(path, now=now + timedelta(minutes=5))
        assert first is True
        assert second is False
        assert state["last_replan_reason"] == "EV_SESSION_STARTED"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_completion_notification_marker_is_idempotent():
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_completion_marker_"))
    try:
        path = tmp / "ev_session.json"
        original = "2026-08-07T12:00:00+02:00"
        ev_session.write_state(path, {
            "session_id": "ev-session",
            "state": "CLOSED",
            "completion_notification_sent_at": original,
        })

        state = ev_session.mark_completion_notification_sent(
            path,
            session_id="ev-session",
            now=datetime(2026, 8, 7, 12, 30, tzinfo=TZ),
        )

        assert state["completion_notification_sent_at"] == original
        assert ev_session.read_state(path)["completion_notification_sent_at"] == original
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def test_synthetic_session_is_rebound_to_late_request_using_its_energy_not_the_default():
    """2026-12-15: charging started 25 s before the request was stored (synthetic 6 kWh)."""
    start = datetime(2026, 12, 15, 13, 11, 2, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3061, 0.25))
    assert active["request_source"] == "synthetic" and active["effective_target_kwh"] == 6.0
    request = {
        "id": "req-9", "required_ac_kwh": 9.0, "deadline": "2026-12-15T18:00:00+01:00",
        "ev_schedule_notification": {
            "last_notified_start": "2026-12-15T14:15:00+01:00",
            "last_notified_end": "2026-12-15T17:45:00+01:00",
        },
    }
    rebound = ev_session.update_session(
        active, now=start + timedelta(minutes=5), wallbox=_wallbox(3068, 0.5), active_ev_request=request,
    )
    assert rebound["state"] == "ACTIVE"
    assert rebound["session_id"] == active["session_id"]          # same physical session
    assert rebound["request_id"] == "req-9" and rebound["request_source"] == "user"
    assert rebound["effective_target_kwh"] == 9.0                  # from the request, not 6 kWh
    assert rebound["requested_ac_kwh_original"] == 9.0
    assert rebound["delivered_kwh"] == 0.5 and rebound["request_credited_kwh"] == 0.5
    assert rebound["request_remaining_kwh"] == 8.5
    assert rebound["rebound_from_request_id"] == active["request_id"]
    assert rebound["accepted_window_start"] == "2026-12-15T14:15:00+01:00"
    assert rebound["replan_required"] is True and rebound["replan_reason"] == "EV_SESSION_REBOUND"
    assert "request_satisfied_at_rebind" not in rebound


def test_rebind_takes_a_smaller_request_target_and_caps_a_large_one():
    start = datetime(2026, 12, 15, 13, 0, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3000, 1.0))
    small = ev_session.update_session(
        dict(active), now=start + timedelta(minutes=5), wallbox=_wallbox(3000, 1.2),
        active_ev_request={"id": "req-2", "required_ac_kwh": 2.0},
    )
    assert small["effective_target_kwh"] == 2.0 and small["request_remaining_kwh"] == 0.8
    big = ev_session.update_session(
        dict(active), now=start + timedelta(minutes=5), wallbox=_wallbox(3000, 1.2),
        active_ev_request={"id": "req-12", "required_ac_kwh": 12.0},
    )
    assert big["effective_target_kwh"] == 9.0 and big["requested_ac_kwh_original"] == 12.0


def test_rebind_flags_request_already_satisfied_and_keeps_session_active():
    start = datetime(2026, 12, 15, 13, 0, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3000, 4.0))
    rebound = ev_session.update_session(
        active, now=start + timedelta(minutes=5), wallbox=_wallbox(3000, 4.3),
        active_ev_request={"id": "req-4", "required_ac_kwh": 4.0},
    )
    assert rebound["state"] == "ACTIVE"                            # charging continues
    assert rebound["request_satisfied_at_rebind"] is True
    assert rebound["request_remaining_kwh"] == 0.0
    assert rebound["effective_target_kwh"] == 4.0


def test_rebind_is_idempotent_and_does_not_touch_user_or_closed_sessions():
    start = datetime(2026, 12, 15, 13, 0, tzinfo=TZ)
    request = {"id": "req-9", "required_ac_kwh": 9.0}
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3000, 0.5))
    first = ev_session.update_session(
        active, now=start + timedelta(minutes=5), wallbox=_wallbox(3000, 0.7), active_ev_request=request,
    )
    first["replan_required"] = False             # executor claimed the replan
    first["replan_claimed_at"] = "2026-12-15T13:06:00+01:00"
    second = ev_session.update_session(
        first, now=start + timedelta(minutes=10), wallbox=_wallbox(3000, 0.9), active_ev_request=request,
    )
    assert second["rebound_at"] == first["rebound_at"]             # no second rebind
    assert second["replan_required"] is False and second["replan_claimed_at"] == first["replan_claimed_at"]

    user_session = ev_session.update_session({}, now=start, wallbox=_wallbox(3000, 0.5), active_ev_request=request)
    other = ev_session.update_session(
        user_session, now=start + timedelta(minutes=5), wallbox=_wallbox(3000, 0.7),
        active_ev_request={"id": "req-other", "required_ac_kwh": 3.0},
    )
    assert other["request_id"] == "req-9" and "rebound_at" not in other

    closed = {"session_id": "ev-old", "state": "CLOSED", "request_id": "synthetic:ev-old",
              "request_source": "synthetic", "delivered_kwh": 3.0, "effective_target_kwh": 6.0}
    stays = ev_session.update_session(
        closed, now=start, wallbox=_wallbox(5, 3.0), active_ev_request=request,
    )
    assert stays["state"] == "CLOSED" and stays["request_id"] == "synthetic:ev-old"


def test_paused_synthetic_session_is_rebound_and_no_request_keeps_default():
    start = datetime(2026, 12, 15, 13, 0, tzinfo=TZ)
    active = ev_session.update_session({}, now=start, wallbox=_wallbox(3000, 2.0))
    paused = ev_session.update_session(active, now=start + timedelta(minutes=5), wallbox=_wallbox(7, 2.0))
    assert paused["state"] == "PAUSED"
    # no request at all: nothing is rebound, the 6 kWh default stays
    unchanged = ev_session.update_session(paused, now=start + timedelta(minutes=6), wallbox=_wallbox(7, 2.0))
    assert unchanged["request_source"] == "synthetic" and unchanged["effective_target_kwh"] == 6.0
    rebound = ev_session.update_session(
        paused, now=start + timedelta(minutes=7), wallbox=_wallbox(7, 2.0),
        active_ev_request={"id": "req-5", "required_ac_kwh": 5.0},
    )
    assert rebound["state"] == "PAUSED" and rebound["effective_target_kwh"] == 5.0


def test_acknowledge_rebind_completion_is_one_shot():
    now = datetime(2026, 12, 15, 13, 0, tzinfo=TZ)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_rebind_ack_"))
    try:
        path = tmp / "ev.json"
        ev_session.write_state(path, {"session_id": "ev-1", "request_satisfied_at_rebind": True})
        other = ev_session.acknowledge_rebind_completion(path, session_id="other", now=now)
        assert other.get("request_satisfied_at_rebind") is True
        done = ev_session.acknowledge_rebind_completion(path, session_id="ev-1", now=now)
        assert "request_satisfied_at_rebind" not in done and done["request_completed_at_rebind"]
        assert ev_session.acknowledge_rebind_completion(path, session_id="ev-1", now=now) == done
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

