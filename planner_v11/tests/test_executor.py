"""Hermetické testy pro executor.py v10 tactical helpers."""

import copy
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.config import parse_config_dict  # noqa: E402

EXECUTOR_PATH = Path(__file__).resolve().parent.parent / "executor.py"
spec = importlib.util.spec_from_file_location("executor_v10_module", EXECUTOR_PATH)
executor = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = executor
spec.loader.exec_module(executor)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.toml")


def json_load(path: Path):
    import json
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _cfg(overrides: dict | None = None):
    with open(CONFIG_PATH, "rb") as f:
        raw = tomllib.load(f)
    raw = copy.deepcopy(raw)
    if overrides:
        for section, kv in overrides.items():
            raw.setdefault(section, {}).update(kv)
    return parse_config_dict(raw)


def _forecast(cfg, now):
    slot_start = executor.round_down_to_slot(now, cfg.system.planning_step_minutes)
    return {
        "schema_version": 10,
        "generated_at": (now - timedelta(minutes=5)).isoformat(),
        "valid_until": (now + timedelta(minutes=60)).isoformat(),
        "config_hash": cfg.config_hash,
        "model_version": "10-planner-v1",
        "solver": {"name": "PuLP+CBC", "status": "optimal"},
        "slots": [
            {
                "slot_start": slot_start.isoformat(),
                "battery_action": "HOLD",
                "battery_power_kw": 0.0,
                "boiler_power_kw": 4.0,
                "soc_start_pct": 50.0,
            }
        ],
    }


def test_validate_forecast_valid_and_stale():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    valid, reasons = executor.validate_forecast(_forecast(cfg, now), cfg, now)
    assert valid
    assert reasons == []

    stale = _forecast(cfg, now)
    stale["valid_until"] = (now - timedelta(minutes=1)).isoformat()
    valid, reasons = executor.validate_forecast(stale, cfg, now)
    assert not valid
    assert "FORECAST_STALE_VALID_UNTIL" in reasons


def test_find_current_slot():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 15, 7, tzinfo=ZoneInfo(cfg.system.timezone))
    slot = executor.find_current_slot(_forecast(cfg, now)["slots"], now, cfg)
    assert slot is not None
    assert slot["battery_action"] == "HOLD"


def test_safe_boiler_phases_by_headroom_limits_to_plan_and_current():
    cfg = _cfg()
    live = {"igrid1": 10.0, "igrid2": 10.0, "igrid3": 29.0}
    safe, reasons, evidence = executor.safe_boiler_phases_by_headroom(3, live, cfg)
    assert safe == 2
    assert "L3_HEADROOM_BLOCKED" in reasons
    assert evidence["L1"]["additional_current_a"] > 0


def test_decisions_blocked_by_dry_run_write_gates():
    cfg = _cfg({"system": {"dry_run": True, "battery_write_enabled": False, "boiler_write_enabled": False}, "battery": {"enabled": True}})
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    slot = _forecast(cfg, now)["slots"][0]
    live = {"battery_soc": 50.0, "igrid1": 5.0, "igrid2": 5.0, "igrid3": 5.0}
    batt = executor.decide_battery_execution(_forecast(cfg, now), slot, cfg, forecast_valid=True, now=now)
    boil = executor.decide_boiler_execution(slot, live, cfg, forecast_valid=True)
    assert batt["execute"] is False
    assert batt["status"] == "blocked_by_dry_run_or_write_gate"
    assert boil["execute"] is False
    # Opportunistic planner target alone is no longer proof that five-minute
    # marginal heating is economic; without minute telemetry executor stays OFF.
    assert boil["target_phases"] == 0
    assert boil["status"] == "blocked_by_dry_run_or_write_gate"


def test_boiler_execution_uses_relay_adapter_after_write_gate(monkeypatch=None):
    cfg = _cfg({"system": {"dry_run": False, "boiler_write_enabled": True}})
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    slot = _forecast(cfg, now)["slots"][0]
    live = {"battery_soc": 50.0, "igrid1": 5.0, "igrid2": 5.0, "igrid3": 5.0}

    calls = []
    original = executor.execute_boiler_target
    executor.execute_boiler_target = lambda target, cfg_arg: calls.append((target, cfg_arg)) or {
        "status": "written",
        "relay_status_ok": True,
    }
    try:
        boil = executor.decide_boiler_execution(
            {**slot, "price_eur_mwh": 100.0},
            live,
            cfg,
            forecast_valid=True,
            forecast_doc={"slots": []},
            telemetry_evidence={
                "reconstructed_pre_boiler_surplus_kw": 4.0,
                "robust_phase_baseline_kw": [0.5, 0.6, 0.7],
            },
        )
    finally:
        executor.execute_boiler_target = original

    assert boil["execute"] is True
    assert boil["target_phases"] == 2
    assert boil["status"] == "relay_written"
    assert boil["adapter_result"]["status"] == "written"
    assert calls == [((True, True, False), cfg)]


def test_boiler_full_completion_detection_feeds_notification():
    cfg = _cfg()
    now = datetime(2026, 8, 10, 14, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    ledger = executor.boiler_state.empty_state()
    ledger["current_mask"] = [True, False, False]
    day = executor.boiler_state.today_entry(ledger, now.date())
    day["estimated_delivered_kwh"] = 8.236
    day["previous_confirmed_delivery_kw"] = 1.955

    completion = executor.detect_boiler_full_completion(
        ledger,
        {"confirmed_boiler_delivery_kw": 0.043, "sample_count": 5},
        now=now,
    )

    assert completion["detected_now"] is True
    assert day["full_detected_at"] == now.isoformat()

    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_boiler_full_notification_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now,
            cfg=cfg,
            forecast_valid=True,
            forecast_reasons=[],
            boiler_decision={"status": "blocked_by_dry_run_or_write_gate"},
            relay_health={"relay_status_ok": True},
            detected_loads={"unexpected_load": {"active": False}},
            deviation_detected=False,
            deviation_reason="SOC_DEVIATION_OK_0.0_PCT_POINTS",
            boiler_ledger=ledger,
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert len(outcomes) == 1
    assert calls == ["Bojler je nahřátý naplno, dnes spotřeboval zhruba 8.2 kWh."]
    assert day["full_notification_sent_at"] == now.isoformat()


def test_build_runtime_state_contract():
    cfg = _cfg({"system": {"dry_run": True, "battery_write_enabled": False, "boiler_write_enabled": False}})
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    forecast = _forecast(cfg, now)
    runtime = executor.build_runtime_state(
        now=now,
        cfg=cfg,
        forecast_doc=forecast,
        forecast_valid=True,
        forecast_reasons=[],
        current_slot=forecast["slots"][0],
        live_state={"battery_soc": 50.0},
        battery_decision={"status": "blocked_by_dry_run_or_write_gate"},
        boiler_decision={"status": "blocked_by_dry_run_or_write_gate"},
        relay_health={"status": "relay_status_ok", "relay_status_ok": True},
        detected_loads={"unexpected_load": {"active": False}},
        deviation_detected=False,
        deviation_reason="SOC_DEVIATION_OK_0.0_PCT_POINTS",
    )
    assert runtime["schema_version"] == 10
    assert runtime["forecast"]["valid"] is True
    assert runtime["current_slot_start"] == forecast["slots"][0]["slot_start"]
    assert runtime["write_gates"]["dry_run"] is True
    assert runtime["detected_loads"]["unexpected_load"]["active"] is False
    assert runtime["relay_health"]["relay_status_ok"] is True


def test_check_relay_health_reads_status_in_dry_run_context():
    from lib import relay

    original_read = relay.read_status_pole
    relay.read_status_pole = lambda: "1011"
    try:
        health = executor.check_relay_health()
    finally:
        relay.read_status_pole = original_read

    assert health["relay_status_ok"] is True
    assert health["parsed"]["phase1"] is True


def test_check_relay_health_marks_unavailable_status_as_fault():
    from lib import relay

    original_read = relay.read_status_pole
    relay.read_status_pole = lambda: None
    try:
        health = executor.check_relay_health()
    finally:
        relay.read_status_pole = original_read

    assert health["relay_status_ok"] is False
    assert health["status"] == "relay_status_read_failed"


def test_boiler_execution_blocks_real_write_when_relay_health_check_failed():
    cfg = _cfg({"system": {"dry_run": False, "boiler_write_enabled": True}})
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    slot = _forecast(cfg, now)["slots"][0]
    live = {"battery_soc": 50.0, "igrid1": 5.0, "igrid2": 5.0, "igrid3": 5.0}
    calls = []
    original = executor.execute_boiler_target
    executor.execute_boiler_target = lambda target, cfg_arg: calls.append((target, cfg_arg))
    try:
        decision = executor.decide_boiler_execution(
            slot,
            live,
            cfg,
            forecast_valid=True,
            relay_health={"relay_status_ok": False, "status": "relay_status_read_failed"},
        )
    finally:
        executor.execute_boiler_target = original

    assert decision["status"] == "blocked_relay_health_check_failed"
    assert decision["target_phases"] == 0
    assert decision["execute"] is False
    assert calls == []


def test_send_executor_alerts_for_relay_failure_and_unexpected_load():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_executor_alerts_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now,
            cfg=cfg,
            forecast_valid=True,
            forecast_reasons=[],
            boiler_decision={"status": "relay_write_verification_failed"},
            relay_health={"relay_status_ok": True},
            device_failures={"relay": {"consecutive_failures": 3}},
            detected_loads={"unexpected_load": {"active": True, "kw": 2.5, "dominant_phase": "L1", "started_at": now.isoformat()}},
            deviation_detected=True,
            deviation_reason="UNEXPECTED_LOAD_REPLAN",
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert len(outcomes) == 2
    assert any("neočekávaná zátěž" in msg for msg in calls)
    assert any("relé bojleru" in msg for msg in calls)


def test_send_executor_alerts_suppresses_soc_deviation_in_dry_run():
    cfg = _cfg({"system": {"dry_run": True, "battery_write_enabled": False, "boiler_write_enabled": False}})
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_executor_alerts_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now,
            cfg=cfg,
            forecast_valid=True,
            forecast_reasons=[],
            boiler_decision={"status": "blocked_by_dry_run_or_write_gate"},
            relay_health={"relay_status_ok": True},
            detected_loads={"unexpected_load": {"active": False}},
            deviation_detected=True,
            deviation_reason="SOC_DEVIATION_ABOVE_16.0_PCT_POINTS",
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert outcomes == []
    assert calls == []


def test_soc_deviation_threshold_and_direction():
    cfg = _cfg({"battery": {"enabled": True}})
    assert cfg.alerts.soc_deviation_threshold_pct_points == 15.0
    slot = {"soc_start_pct": 50.0}

    detected, reason = executor.detect_plan_deviation(slot, {"battery_soc": 69.9}, cfg)
    assert detected is False
    assert reason == "SOC_DEVIATION_OK_ABOVE_19.9_PCT_POINTS"

    detected, reason = executor.detect_plan_deviation(slot, {"battery_soc": 70.0}, cfg)
    assert detected is True
    assert reason == "SOC_DEVIATION_ABOVE_20.0_PCT_POINTS"

    detected, reason = executor.detect_plan_deviation(slot, {"battery_soc": 40.0}, cfg)
    assert detected is True
    assert reason == "SOC_DEVIATION_BELOW_10.0_PCT_POINTS"


def test_soc_deviation_interpolates_current_slot():
    cfg = _cfg({"battery": {"enabled": True}})
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 8, 10, 10, 7, 30, tzinfo=tz)
    slot = {
        "slot_start": datetime(2026, 8, 10, 10, 0, tzinfo=tz).isoformat(),
        "soc_start_pct": 40.0,
        "soc_end_pct": 60.0,
    }
    detected, reason = executor.detect_plan_deviation(slot, {"battery_soc": 62.0}, cfg, now=now)
    assert detected is False
    assert reason == "SOC_DEVIATION_OK_ABOVE_12.0_PCT_POINTS"

    detected, reason = executor.detect_plan_deviation(slot, {"battery_soc": 28.0}, cfg, now=now)
    assert detected is True
    assert reason == "SOC_DEVIATION_BELOW_22.0_PCT_POINTS"

    detected, reason = executor.detect_plan_deviation(slot, {"battery_soc": 48.0}, cfg, now=now)
    assert detected is False
    assert reason == "SOC_DEVIATION_OK_BELOW_2.0_PCT_POINTS"


def test_soc_deviation_alert_message_is_concise_and_directional():
    assert executor.soc_deviation_alert_message("SOC_DEVIATION_ABOVE_15.7_PCT_POINTS", 67) == (
        "FVE ALERT: významná odchylka: SOC je o 15.7 % nad plánem (aktuálně 67%)"
    )


def test_soc_alert_deduplicates_even_when_value_changes():
    cfg = _cfg({"system": {"dry_run": False, "battery_write_enabled": True}})
    now = datetime(2026, 8, 10, 10, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v11_soc_dedup_")
    kwargs = dict(
        cfg=cfg, forecast_valid=True, forecast_reasons=[], boiler_decision={},
        relay_health={"relay_status_ok": True}, detected_loads={},
        deviation_detected=True, alert_state_path=Path(tmp) / "alerts.json", actual_soc=67,
    )
    try:
        executor.send_executor_alerts(now=now, deviation_reason="SOC_DEVIATION_ABOVE_28.0_PCT_POINTS", **kwargs)
        executor.send_executor_alerts(now=now + timedelta(minutes=5), deviation_reason="SOC_DEVIATION_ABOVE_27.0_PCT_POINTS", **kwargs)
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)
    assert len(calls) == 1


def test_completion_notifications_are_retry_safe_and_mark_persisted_state():
    cfg = _cfg()
    now = datetime(2026, 8, 10, 16, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    ledger = executor.boiler_state.empty_state()
    day = executor.boiler_state.today_entry(ledger, now.date())
    day.update({"full_detected_at": now.isoformat(), "estimated_delivered_kwh": 8.24})
    session = {
        "state": "CLOSED",
        "session_id": "ev-test",
        "delivered_kwh": 7.9,
        "effective_target_kwh": 7.9,
        "request_remaining_kwh": 0.0,
        "started_at": "2026-08-10T15:00:00+02:00",
        "closed_at": "2026-08-10T16:00:00+02:00",
    }
    forecast = {
        "slots": [{
            "slot_start": "2026-08-10T15:00:00+02:00",
            "ev_load_kwh": 7.9,
            "pv_estimate_kwh": 1.0,
            "fixed_load_kwh": 0.2,
            "grid_import_kwh": 7.1,
            "import_price_czk_kwh": 6.0,
        }],
    }
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v11_completion_alerts_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now, cfg=cfg, forecast_valid=True, forecast_reasons=[], boiler_decision={},
            relay_health={"relay_status_ok": True}, detected_loads={}, deviation_detected=False,
            deviation_reason="SOC_DEVIATION_OK_ABOVE_0.0_PCT_POINTS", boiler_ledger=ledger,
            ev_charging_session=session, forecast_doc=forecast, alert_state_path=Path(tmp) / "alerts.json",
            ev_completion_log_path=Path(tmp) / "ev_completion.jsonl",
        )
        completion_lines = (Path(tmp) / "ev_completion.jsonl").read_text(encoding="utf-8").splitlines()
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)
    assert len(outcomes) == 2
    assert calls == [
        "Bojler je nahřátý naplno, dnes spotřeboval zhruba 8.2 kWh.",
        "Auto je nabité, spotřeba 7.9 kWh. Cena 43 Kč.",
    ]
    assert day["full_notification_sent_at"] == now.isoformat()
    assert session["completion_notification_sent_at"] == now.isoformat()
    assert session["estimated_cost_czk"] == 43
    assert len(completion_lines) == 1
    logged_completion = json.loads(completion_lines[0])
    assert logged_completion["message"] == "Auto je nabité, spotřeba 7.9 kWh. Cena 43 Kč."
    assert logged_completion["price"] == 43
    assert logged_completion["energy_kWh"] == 7.9
    assert isinstance(logged_completion["price"], (int, float))
    assert isinstance(logged_completion["energy_kWh"], (int, float))
    assert executor.soc_deviation_alert_message("SOC_DEVIATION_BELOW_27.0_PCT_POINTS") == (
        "FVE ALERT: významná odchylka: SOC je o 27.0 % pod plánem"
    )


def test_historical_ev_cost_uses_timestamped_samples_and_actual_prices():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_cost_replay_"))
    history_path = tmp / "history.jsonl"
    prices_dir = tmp / "prices"
    prices_dir.mkdir()
    (prices_dir / "2026-10-23.csv").write_text(
        "".join(f"{hour:02d}:{minute:02d};100,00\n" for hour in range(24) for minute in range(0, 60, 15)),
        encoding="utf-8",
    )
    stamps = [datetime(2026, 10, 23, 11, 0, tzinfo=tz), datetime(2026, 10, 23, 11, 5, tzinfo=tz)]
    with history_path.open("w", encoding="utf-8") as handle:
        for stamp, energy in zip(stamps, (0.0, 0.25)):
            record = {
                "ts": stamp.isoformat(),
                "ev_charging_session": {"session_id": "ev-test-replay"},
                "detected_loads": {"ev": {"wallbox": {"charging_energy_kwh": energy, "charging_power_w": 3000}}},
                "live_state": {"house_consumption": 4000, "ppv1": 1000, "ppv2": 1000, "meter_active_power_total": -2000},
            }
            handle.write(json.dumps(record) + "\n")
    session = {
        "session_id": "ev-test-replay", "started_at": stamps[0].isoformat(),
        "closed_at": stamps[1].isoformat(), "delivered_kwh": 0.25,
    }
    cost = executor.estimate_ev_session_cost_czk(
        session, None, cfg, history_path=history_path, prices_dir=str(prices_dir),
    )
    expected_price = executor.economics.import_cost_czk_per_kwh(100.0, cfg)
    assert cost == round(0.25 * expected_price)
    assert executor.estimate_ev_session_cost_czk(
        session, None, cfg, history_path=history_path, prices_dir=str(prices_dir),
    ) == cost
    shutil.rmtree(tmp, ignore_errors=True)


def test_historical_ev_cost_returns_none_when_samples_or_actual_prices_are_incomplete():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_cost_incomplete_"))
    history_path = tmp / "history.jsonl"
    prices_dir = tmp / "prices"
    prices_dir.mkdir()
    stamps = [datetime(2026, 10, 23, 11, 0, tzinfo=tz), datetime(2026, 10, 23, 11, 5, tzinfo=tz)]
    with history_path.open("w", encoding="utf-8") as handle:
        for stamp, energy in zip(stamps, (0.0, 0.25)):
            handle.write(json.dumps({
                "ts": stamp.isoformat(), "ev_charging_session": {"session_id": "ev-test-incomplete"},
                "detected_loads": {"ev": {"wallbox": {"charging_energy_kwh": energy, "charging_power_w": 3000}}},
                "live_state": {"house_consumption": 4000, "ppv1": 1000, "ppv2": 1000, "meter_active_power_total": -2000},
            }) + "\n")
    session = {
        "session_id": "ev-test-incomplete", "started_at": stamps[0].isoformat(),
        "closed_at": stamps[1].isoformat(), "delivered_kwh": 0.25,
    }
    try:
        cost = executor.estimate_ev_session_cost_czk(
            session, None, cfg, history_path=history_path, prices_dir=str(prices_dir),
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert cost is None


def test_historical_ev_cost_rejects_large_sampling_gap_during_delivery():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_cost_gap_"))
    history_path = tmp / "history.jsonl"
    prices_dir = tmp / "prices"
    prices_dir.mkdir()
    (prices_dir / "2026-10-23.csv").write_text(
        "".join(f"{hour:02d}:{minute:02d};100,00\n" for hour in range(24) for minute in range(0, 60, 15)),
        encoding="utf-8",
    )
    stamps = [datetime(2026, 10, 23, 11, 0, tzinfo=tz), datetime(2026, 10, 23, 11, 15, tzinfo=tz)]
    with history_path.open("w", encoding="utf-8") as handle:
        for stamp, energy in zip(stamps, (0.0, 0.75)):
            handle.write(json.dumps({
                "ts": stamp.isoformat(), "ev_charging_session": {"session_id": "ev-test-gap"},
                "detected_loads": {"ev": {"wallbox": {"charging_energy_kwh": energy, "charging_power_w": 3000}}},
                "live_state": {"house_consumption": 4000, "ppv1": 1000, "ppv2": 1000, "meter_active_power_total": -2000},
            }) + "\n")
    session = {
        "session_id": "ev-test-gap", "started_at": stamps[0].isoformat(),
        "closed_at": stamps[1].isoformat(), "delivered_kwh": 0.75,
    }
    try:
        cost = executor.estimate_ev_session_cost_czk(
            session, None, cfg, history_path=history_path, prices_dir=str(prices_dir),
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert cost is None


def test_ev_completion_alert_reports_shortfall_without_claiming_car_is_charged():
    cfg = _cfg()
    now = datetime(2026, 10, 5, 16, 43, tzinfo=ZoneInfo(cfg.system.timezone))
    session = {
        "state": "CLOSED",
        "session_id": "ev-short",
        "delivered_kwh": 6.71,
        "effective_target_kwh": 9.0,
        "request_remaining_kwh": 2.29,
        "started_at": "2026-10-05T15:00:00+02:00",
        "closed_at": "2026-10-05T16:00:00+02:00",
    }
    forecast = {"slots": [{
        "slot_start": "2026-10-05T15:00:00+02:00",
        "ev_load_kwh": 6.71,
        "pv_estimate_kwh": 0.0,
        "fixed_load_kwh": 0.2,
        "grid_import_kwh": 6.91,
        "import_price_czk_kwh": 6.4,
    }]}
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v11_ev_shortfall_alert_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now, cfg=cfg, forecast_valid=True, forecast_reasons=[], boiler_decision={},
            relay_health={"relay_status_ok": True}, detected_loads={}, deviation_detected=False,
            deviation_reason="SOC_DEVIATION_OK_ABOVE_0.0_PCT_POINTS",
            ev_charging_session=session, forecast_doc=forecast, alert_state_path=Path(tmp) / "alerts.json",
            ev_completion_log_path=Path(tmp) / "ev_completion.jsonl",
        )
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert len(outcomes) == 1
    assert calls == ["Nabíjení auta skončilo, odebráno 6.7 kWh z 9.0 kWh, zbývá 2.3 kWh. Cena 43 Kč."]
    assert session["completion_notification_sent_at"] == now.isoformat()


def test_ev_closed_session_completion_uses_same_shortfall_tolerance_as_planner():
    assert executor._ev_session_completed_request_id({
        "state": "CLOSED",
        "request_id": "ev-request",
        "delivered_kwh": 8.53,
        "effective_target_kwh": 9.0,
    }) == "ev-request"

    assert executor._ev_session_completed_request_id({
        "state": "CLOSED",
        "request_id": "ev-request",
        "delivered_kwh": 6.71,
        "effective_target_kwh": 9.0,
    }) is None


def test_planned_load_watch_uses_current_active_window_when_rescheduled_backward():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 9, 23, 12, 8, tzinfo=tz)
    slots = [
        {
            "slot_start": "2026-09-23T12:00:00+02:00",
            "ev_load_kwh": cfg.ev.planning_power_kw * cfg.system.planning_step_minutes / 60.0,
            "additional_load_kwh": 0.0,
        },
        {
            "slot_start": "2026-09-23T12:15:00+02:00",
            "ev_load_kwh": cfg.ev.planning_power_kw * cfg.system.planning_step_minutes / 60.0,
            "additional_load_kwh": 0.0,
        },
    ]
    detected = {
        "ev": {"detected_kw": 0.0},
        "planned_load_watch": {
            "ev": {"state": "waiting", "planned_start": "2026-09-23T12:15:00+02:00"}
        },
    }

    out = executor.update_planned_load_watch(
        detected,
        forecast_doc={"slots": slots},
        current_slot=slots[0],
        now=now,
        cfg=cfg,
    )

    ev_watch = out["planned_load_watch"]["ev"]
    assert ev_watch["planned_start"] == "2026-09-23T12:00:00+02:00"
    assert ev_watch["alert_due_at"] == "2026-09-23T12:15:00+02:00"


def test_planned_load_watch_alerts_after_later_rescheduled_ev_start():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 9, 4, 12, 30, tzinfo=tz)
    slot = {
        "slot_start": "2026-09-04T12:15:00+02:00",
        "ev_load_kwh": cfg.ev.planning_power_kw * cfg.system.planning_step_minutes / 60.0,
        "additional_load_kwh": 0.0,
    }
    detected = {
        "ev": {"detected_kw": 0.0},
        "announced_additional_load_kw": 0.0,
        "planned_load_watch": {
            "ev": {"state": "waiting", "planned_start": "2026-09-04T12:00:00+02:00"}
        },
    }

    out = executor.update_planned_load_watch(detected, forecast_doc={"slots": [slot]}, current_slot=slot, now=now, cfg=cfg)

    ev_watch = out["planned_load_watch"]["ev"]
    assert ev_watch["planned_start"] == "2026-09-04T12:15:00+02:00"
    assert ev_watch["missing"] is True


def test_planned_load_watch_waits_after_detected_ev_temporarily_drops_out():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    slot = {
        "slot_start": "2026-09-05T13:30:00+02:00",
        "ev_load_kwh": cfg.ev.planning_power_kw * cfg.system.planning_step_minutes / 60.0,
        "additional_load_kwh": 0.0,
    }
    detected = {
        "ev": {"detected_kw": 0.0},
        "planned_load_watch": {
            "ev": {
                "state": "detected",
                "planned_start": "2026-09-05T13:00:00+02:00",
                "alert_due_at": "2026-09-05T13:15:00+02:00",
                "detected_kw": cfg.ev.planning_power_kw,
                "planned_kw": cfg.ev.planning_power_kw,
                "missing": False,
                "alert_key": "executor.planned_load_missing.ev.2026-09-05T13:00:00+02:00",
            }
        },
    }

    out = executor.update_planned_load_watch(
        detected,
        forecast_doc={"slots": [slot]},
        current_slot=slot,
        now=datetime(2026, 9, 5, 13, 43, tzinfo=tz),
        cfg=cfg,
    )

    ev_watch = out["planned_load_watch"]["ev"]
    assert ev_watch["state"] == "waiting"
    assert ev_watch["undetected_since"] == "2026-09-05T13:43:00+02:00"
    assert ev_watch["alert_due_at"] == "2026-09-05T13:58:00+02:00"
    assert ev_watch["missing"] is False


def test_planned_load_watch_alerts_after_continuous_ev_dropout_grace_period():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    slot = {
        "slot_start": "2026-09-05T13:45:00+02:00",
        "ev_load_kwh": cfg.ev.planning_power_kw * cfg.system.planning_step_minutes / 60.0,
        "additional_load_kwh": 0.0,
    }
    detected = {
        "ev": {"detected_kw": 0.0},
        "planned_load_watch": {
            "ev": {
                "state": "waiting",
                "planned_start": "2026-09-05T13:00:00+02:00",
                "alert_due_at": "2026-09-05T13:58:00+02:00",
                "detected_kw": 0.0,
                "planned_kw": cfg.ev.planning_power_kw,
                "missing": False,
                "alert_key": "executor.planned_load_missing.ev.2026-09-05T13:00:00+02:00",
                "ever_detected": True,
                "undetected_since": "2026-09-05T13:43:00+02:00",
            }
        },
    }

    out = executor.update_planned_load_watch(
        detected,
        forecast_doc={"slots": [slot]},
        current_slot=slot,
        now=datetime(2026, 9, 5, 13, 59, tzinfo=tz),
        cfg=cfg,
    )

    ev_watch = out["planned_load_watch"]["ev"]
    assert ev_watch["state"] == "waiting"
    assert ev_watch["undetected_since"] == "2026-09-05T13:43:00+02:00"
    assert ev_watch["alert_due_at"] == "2026-09-05T13:58:00+02:00"
    assert ev_watch["missing"] is True


def test_planned_load_watch_does_not_alert_for_completed_ev_request_tail_slot():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 9, 15, 15, 18, tzinfo=tz)
    slot = {
        "slot_start": "2026-09-15T15:15:00+02:00",
        "ev_load_kwh": 0.0425,
        "additional_load_kwh": 0.0,
    }
    forecast = {
        "active_requests": [{
            "id": "99fa8637-cba4-414e-9eb2-c25b99c97806",
            "type": "ev_charge",
            "required_ac_kwh": 8.0,
            "delivered_kwh": 8.27,
            "request_remaining_kwh": 0.0,
            "session_id": "ev-20260915T113301+0200",
        }],
        "ev_charging_session": {
            "request_id": "99fa8637-cba4-414e-9eb2-c25b99c97806",
            "session_id": "ev-20260915T113301+0200",
            "started_at": "2026-09-15T11:33:01+02:00",
            "last_active_at": "2026-09-15T15:03:02+02:00",
            "effective_target_kwh": 8.0,
            "delivered_kwh": 8.27,
            "request_remaining_kwh": 0.0,
            "request_credited_kwh": 8.0,
        },
        "slots": [slot],
    }
    detected = {
        "ev": {"detected_kw": 0.0},
        "planned_load_watch": {
            "ev": {
                "state": "waiting",
                "planned_start": "2026-09-15T15:00:00+02:00",
                "alert_due_at": "2026-09-15T15:15:00+02:00",
                "missing": False,
            }
        },
    }

    out = executor.update_planned_load_watch(detected, forecast_doc=forecast, current_slot=slot, now=now, cfg=cfg)

    ev_watch = out["planned_load_watch"]["ev"]
    assert ev_watch["state"] == "idle"
    assert ev_watch.get("missing") is not True
    assert ev_watch["request_complete"] is True
    assert ev_watch["ever_detected"] is True
    assert ev_watch["request_id"] == "99fa8637-cba4-414e-9eb2-c25b99c97806"


def test_planned_load_watch_carries_observed_ev_session_across_idle_gap():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 9, 15, 15, 18, tzinfo=tz)
    slot = {
        "slot_start": "2026-09-15T15:15:00+02:00",
        "ev_load_kwh": 0.5,
        "additional_load_kwh": 0.0,
    }
    forecast = {
        "active_requests": [{
            "id": "ev-request",
            "type": "ev_charge",
            "required_ac_kwh": 8.0,
            "delivered_kwh": 6.0,
            "request_remaining_kwh": 2.0,
            "session_id": "ev-session",
        }],
        "ev_charging_session": {
            "request_id": "ev-request",
            "session_id": "ev-session",
            "started_at": "2026-09-15T11:33:01+02:00",
            "last_active_at": "2026-09-15T14:43:02+02:00",
            "effective_target_kwh": 8.0,
            "delivered_kwh": 6.0,
            "request_remaining_kwh": 2.0,
        },
        "slots": [slot],
    }
    detected = {"ev": {"detected_kw": 0.0}, "planned_load_watch": {"ev": {"state": "idle"}}}

    out = executor.update_planned_load_watch(detected, forecast_doc=forecast, current_slot=slot, now=now, cfg=cfg)

    ev_watch = out["planned_load_watch"]["ev"]
    assert ev_watch["state"] == "waiting"
    assert ev_watch["ever_detected"] is True
    assert ev_watch["undetected_since"] == "2026-09-15T15:18:00+02:00"
    assert ev_watch["alert_due_at"] == "2026-09-15T15:33:00+02:00"
    assert ev_watch["missing"] is False


def test_planned_load_watch_ignores_old_closed_ev_session_for_new_request():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    slot = {
        "slot_start": "2026-09-23T12:00:00+02:00",
        "ev_load_kwh": cfg.ev.planning_power_kw * cfg.system.planning_step_minutes / 60.0,
        "additional_load_kwh": 0.0,
    }
    forecast = {
        "active_requests": [{
            "id": "new-request",
            "type": "ev_charge",
            "required_ac_kwh": 8.0,
            "delivered_kwh": 0.0,
            "request_remaining_kwh": 8.0,
        }],
        "ev_charging_session": {
            "request_id": "old-request",
            "session_id": "old-session",
            "state": "CLOSED",
            "started_at": "2026-09-21T09:00:00+02:00",
            "last_active_at": "2026-09-21T11:00:00+02:00",
            "effective_target_kwh": 8.0,
            "delivered_kwh": 8.0,
            "request_remaining_kwh": 0.0,
            "request_credited_kwh": 8.0,
        },
        "slots": [slot],
    }
    detected = {"ev": {"detected_kw": 0.0}, "planned_load_watch": {}}

    first = executor.update_planned_load_watch(
        detected,
        forecast_doc=forecast,
        current_slot=slot,
        now=datetime(2026, 9, 23, 12, 8, tzinfo=tz),
        cfg=cfg,
    )
    first_watch = first["planned_load_watch"]["ev"]
    assert first_watch["request_id"] == "new-request"
    assert first_watch["request_complete"] is False
    assert first_watch["ever_detected"] is False
    assert first_watch["undetected_since"] == "2026-09-23T12:00:00+02:00"
    assert first_watch["alert_due_at"] == "2026-09-23T12:15:00+02:00"
    assert first_watch["missing"] is False

    second = executor.update_planned_load_watch(
        first,
        forecast_doc=forecast,
        current_slot=slot,
        now=datetime(2026, 9, 23, 12, 13, tzinfo=tz),
        cfg=cfg,
    )
    second_watch = second["planned_load_watch"]["ev"]
    assert second_watch["ever_detected"] is False
    assert second_watch["undetected_since"] == "2026-09-23T12:00:00+02:00"
    assert second_watch["alert_due_at"] == "2026-09-23T12:15:00+02:00"
    assert second_watch["missing"] is False

    third = executor.update_planned_load_watch(
        second,
        forecast_doc=forecast,
        current_slot=slot,
        now=datetime(2026, 9, 23, 12, 16, tzinfo=tz),
        cfg=cfg,
    )
    third_watch = third["planned_load_watch"]["ev"]
    assert third_watch["ever_detected"] is False
    assert third_watch["alert_due_at"] == "2026-09-23T12:15:00+02:00"
    assert third_watch["missing"] is True


def test_planned_load_watch_ignores_detector_only_additional_load_projection():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 9, 4, 15, 28, tzinfo=tz)
    slot = {
        "slot_start": "2026-09-04T15:15:00+02:00",
        "ev_load_kwh": 0.0,
        "additional_load_kwh": 0.5,
        "additional_load_breakdown": {
            "announced_kw": 0.0,
            "announced_kwh": 0.0,
            "detector_adjustment_kw": 2.0,
            "detector_adjustment_kwh": 0.5,
            "unannounced_ev_kw": 0.0,
            "unannounced_ev_kwh": 0.0,
        },
    }
    detected = {
        "ev": {"detected_kw": 0.0},
        "measured_house_kw": 0.837,
        "planned_load_watch": {
            "additional_load": {
                "state": "waiting",
                "planned_start": "2026-09-04T15:00:00+02:00",
                "alert_due_at": "2026-09-04T15:15:00+02:00",
                "alert_key": "executor.planned_load_missing.additional_load.2026-09-04T15:00:00+02:00",
            }
        },
    }

    out = executor.update_planned_load_watch(detected, forecast_doc={"slots": [slot]}, current_slot=slot, now=now, cfg=cfg)

    add_watch = out["planned_load_watch"]["additional_load"]
    assert add_watch == {"state": "idle", "planned_start": None, "alert_due_at": None, "alert_key": None}


def test_planned_load_watch_tracks_announced_additional_load_breakdown():
    cfg = _cfg()
    tz = ZoneInfo(cfg.system.timezone)
    now = datetime(2026, 9, 4, 15, 28, tzinfo=tz)
    slot = {
        "slot_start": "2026-09-04T15:00:00+02:00",
        "ev_load_kwh": 0.0,
        "additional_load_kwh": 0.5,
        "additional_load_breakdown": {
            "announced_kw": 2.0,
            "announced_kwh": 0.5,
            "detector_adjustment_kw": 0.0,
            "detector_adjustment_kwh": 0.0,
            "unannounced_ev_kw": 0.0,
            "unannounced_ev_kwh": 0.0,
        },
    }
    detected = {"ev": {"detected_kw": 0.0}, "measured_house_kw": 0.837}

    out = executor.update_planned_load_watch(detected, forecast_doc={"slots": [slot]}, current_slot=slot, now=now, cfg=cfg)

    add_watch = out["planned_load_watch"]["additional_load"]
    assert add_watch["planned_start"] == "2026-09-04T15:00:00+02:00"
    assert add_watch["planned_kw"] == 2.0
    assert add_watch["missing"] is True
    assert add_watch["message"] == "Chtěli jste přídavnou zátěž, ale po 15 minutách není detekována."


def test_send_executor_alerts_for_missing_planned_load():
    cfg = _cfg()
    now = datetime(2026, 9, 4, 12, 30, tzinfo=ZoneInfo(cfg.system.timezone))
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v11_missing_planned_load_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now,
            cfg=cfg,
            forecast_valid=True,
            forecast_reasons=[],
            boiler_decision={},
            relay_health={"relay_status_ok": True},
            detected_loads={"planned_load_watch": {"additional_load": {
                "missing": True,
                "alert_key": "executor.planned_load_missing.additional_load.test",
                "message": "Chtěli jste přídavnou zátěž, ale po 15 minutách není detekována.",
            }}},
            deviation_detected=False,
            deviation_reason="SOC_DEVIATION_OK_ABOVE_0.0_PCT_POINTS",
            alert_state_path=Path(tmp) / "alerts.json",
        )
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)
    assert len(outcomes) == 1
    assert calls == ["Chtěli jste přídavnou zátěž, ale po 15 minutách není detekována."]


def test_ev_close_replan_gate_skips_near_hourly_regular_planner():
    tz = ZoneInfo("Europe/Prague")
    assert executor.ev_close_replan_allowed(datetime(2026, 9, 4, 12, 16, tzinfo=tz)) is False
    assert executor.ev_close_replan_allowed(datetime(2026, 9, 4, 12, 30, tzinfo=tz)) is True


def test_send_executor_alerts_for_relay_health_failure():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    calls = []
    original = executor.alerting.notify.send
    executor.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_executor_relay_health_")
    try:
        outcomes = executor.send_executor_alerts(
            now=now,
            cfg=cfg,
            forecast_valid=True,
            forecast_reasons=[],
            boiler_decision={"status": "blocked_by_dry_run_or_write_gate"},
            relay_health={"relay_status_ok": False},
            device_failures={"relay": {"consecutive_failures": 3}},
            detected_loads={"unexpected_load": {"active": False}},
            deviation_detected=False,
            deviation_reason="SOC_DEVIATION_OK_0.0_PCT_POINTS",
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        executor.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert len(outcomes) == 1
    assert "relé bojleru přes /98" in calls[0]


def test_eco_mapping_for_charge_discharge_hold_and_load_following_actions():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    charge = executor.eco_schedule_for_slot(1, now, {
        "battery_action": "FORCE_CHARGE", "battery_power_kw": 2.5, "soc_end_pct": 96.0,
    }, cfg)
    discharge = executor.eco_schedule_for_slot(2, now + timedelta(minutes=15), {
        "battery_action": "DISCHARGE_TO_GRID", "battery_power_kw": -9.0,
    }, cfg)
    hold = executor.eco_schedule_for_slot(3, now + timedelta(minutes=30), {
        "battery_action": "HOLD", "battery_power_kw": 0.0,
    }, cfg)
    self_use = executor.eco_schedule_for_slot(4, now + timedelta(minutes=45), {
        "battery_action": "SELF_USE", "battery_power_kw": -1.0,
    }, cfg)
    # max_soc_grid_pct is 95; production mapping deliberately reserves 1pp.
    assert (charge["enabled"], charge["power_pct"], charge["soc_pct"]) == (True, -25, 94)
    assert (discharge["enabled"], discharge["power_pct"]) == (True, 70)
    assert (hold["enabled"], hold["power_pct"], hold["soc_pct"]) == (True, -1, 100)
    assert self_use["enabled"] is False


def test_eco_schedule_truncates_midnight_crossing_slot():
    cfg = _cfg()
    now = datetime(2026, 8, 2, 23, 45, tzinfo=ZoneInfo(cfg.system.timezone))
    schedule = executor.eco_schedule_for_slot(1, now, {
        "battery_action": "HOLD", "battery_power_kw": 0.0,
    }, cfg)
    assert schedule["day_names"] == ["Sun"]
    assert (schedule["start_h"], schedule["start_m"]) == (23, 45)
    assert (schedule["end_h"], schedule["end_m"]) == (23, 59)
    assert schedule["enabled"] is True


def test_eco_quartet_merges_active_segments_and_uses_next_weekday_after_midnight():
    cfg = _cfg()
    now = datetime(2026, 8, 2, 23, 30, tzinfo=ZoneInfo(cfg.system.timezone))
    forecast = _forecast(cfg, now)
    start = executor.round_down_to_slot(now, 15)
    forecast["slots"] = [
        {"slot_start": (start + timedelta(minutes=15 * i)).isoformat(), "battery_action": "HOLD", "battery_power_kw": 0.0}
        for i in range(4)
    ]
    quartet = executor.build_eco_quartet(forecast, now, cfg)
    assert quartet[0]["day_names"] == ["Sun"]
    assert (quartet[0]["start_h"], quartet[0]["start_m"], quartet[0]["end_h"], quartet[0]["end_m"]) == (23, 30, 23, 59)
    assert quartet[1]["day_names"] == ["Mon"]
    assert (quartet[1]["start_h"], quartet[1]["start_m"], quartet[1]["end_h"], quartet[1]["end_m"]) == (0, 0, 0, 30)
    assert quartet[2]["enabled"] is False


def test_eco_quartet_skips_load_following_and_programs_upcoming_hold():
    cfg = _cfg()
    now = datetime(2026, 8, 3, 0, 40, tzinfo=ZoneInfo(cfg.system.timezone))
    start = executor.round_down_to_slot(now, 15)
    forecast = _forecast(cfg, now)
    actions = [
        ("DISCHARGE_TO_LOAD", -0.46),
        ("DISCHARGE_TO_LOAD", -0.46),
        ("DISCHARGE_TO_LOAD", -0.46),
        ("DISCHARGE_TO_LOAD", -0.24),
        ("DISCHARGE_TO_LOAD", -0.24),
        ("HOLD", 0.0),
        ("HOLD", 0.0),
        ("HOLD", 0.0),
    ]
    forecast["slots"] = [
        {"slot_start": (start + timedelta(minutes=15 * i)).isoformat(), "battery_action": action, "battery_power_kw": power}
        for i, (action, power) in enumerate(actions)
    ]
    quartet = executor.build_eco_quartet(forecast, now, cfg)
    assert quartet[0]["action"] == "HOLD"
    assert quartet[0]["enabled"] is True
    assert (quartet[0]["start_h"], quartet[0]["start_m"], quartet[0]["end_h"], quartet[0]["end_m"]) == (1, 45, 2, 30)
    assert all(item["enabled"] is False for item in quartet[1:])


def test_eco_quartet_retained_when_current_and_next_windows_match():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    forecast = _forecast(cfg, now)
    # Give all four slots one concrete active segment.
    start = executor.round_down_to_slot(now, 15)
    forecast["slots"] = [
        {"slot_start": (start + timedelta(minutes=15 * i)).isoformat(), "battery_action": "HOLD", "battery_power_kw": 0.0}
        for i in range(4)
    ]
    first = executor.build_eco_quartet(forecast, now, cfg)
    previous = {"forecast_generated_at": forecast["generated_at"], "schedules": executor._eco_plan_fingerprint(first)}
    later = executor.build_eco_quartet(forecast, now + timedelta(minutes=15), cfg)
    needed, reason = executor.eco_plan_needs_write(previous, later, forecast)
    assert needed is False
    assert reason == "CURRENT_AND_NEXT_WINDOW_MATCH"


def test_failure_counter_alerts_only_after_third_consecutive_failure():
    now = datetime(2026, 7, 22, 15, 0, tzinfo=ZoneInfo("Europe/Prague"))
    tmp = Path(tempfile.mkdtemp(prefix="planner_v10_failure_counter_"))
    try:
        a = executor.update_device_failure_counter("relay", False, now=now, state_path=tmp / "devices.json")
        b = executor.update_device_failure_counter("relay", False, now=now, state_path=tmp / "devices.json")
        c = executor.update_device_failure_counter("relay", False, now=now, state_path=tmp / "devices.json")
        recovered = executor.update_device_failure_counter("relay", True, now=now, state_path=tmp / "devices.json")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert [a["consecutive_failures"], b["consecutive_failures"], c["consecutive_failures"]] == [1, 2, 3]
    assert recovered["consecutive_failures"] == 0

def test_battery_disabled_skips_eco_write_and_soc_deviation():
    cfg = _cfg({"battery": {"enabled": False}, "system": {"dry_run": False, "battery_write_enabled": True}})
    now = datetime(2026, 7, 22, 12, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    forecast = _forecast(cfg, now)
    slot = forecast["slots"][0]

    decision = executor.decide_battery_execution(forecast, slot, cfg, forecast_valid=True, now=now)
    assert decision["status"] == "battery_disabled"
    assert decision["execute"] is False
    assert decision["schedules"] == []

    detected, reason = executor.detect_plan_deviation({"soc_start_pct": 50.0}, {"battery_soc": None}, cfg, now=now)
    assert detected is False
    assert reason == "BATTERY_DISABLED"


def test_executor_preserves_existing_ev_completion_notification_timestamp():
    now = datetime(2026, 8, 7, 13, 0, tzinfo=ZoneInfo("Europe/Prague"))
    original = "2026-08-07T12:00:00+02:00"
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_executor_ev_completion_marker_"))
    try:
        session_path = tmp / "ev_session.json"
        executor.ev_session.write_state(session_path, {
            "session_id": "ev-session",
            "state": "CLOSED",
            "completion_notification_sent_at": original,
        })
        session_state = executor.ev_session.read_state(session_path)

        persisted = executor.persist_ev_completion_notification_if_sent(
            alerts=[{"sent": False, "reason": "deduplicated", "key": "executor.ev_session_completed.ev-session"}],
            session_state=session_state,
            ev_session_path=session_path,
            now=now,
        )

        assert persisted["completion_notification_sent_at"] == original
        assert executor.ev_session.read_state(session_path)["completion_notification_sent_at"] == original
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_persist_ev_completion_notification_marks_matching_request_completed():
    now = datetime(2026, 9, 23, 16, 38, tzinfo=ZoneInfo("Europe/Prague"))
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_executor_ev_complete_request_"))
    try:
        session_path = tmp / "ev_session.json"
        requests_path = tmp / "requests.json"
        executor.ev_session.write_state(session_path, {
            "session_id": "ev-session",
            "state": "CLOSED",
            "request_id": "ev-1",
            "effective_target_kwh": 8.0,
            "delivered_kwh": 8.2,
        })
        executor.request_store.store_request(
            requests_path,
            {
                "id": "ev-1",
                "request_id": "ev-1",
                "type": "ev_charge",
                "status": "active",
                "required_ac_kwh": 8.0,
                "deadline": "2026-09-24T09:00:00+02:00",
            },
            replace_existing_same_type=True,
        )
        session_state = executor.ev_session.read_state(session_path)

        persisted = executor.persist_ev_completion_notification_if_sent(
            alerts=[{"sent": True, "key": "executor.ev_session_completed.ev-session"}],
            session_state=session_state,
            ev_session_path=session_path,
            requests_path=requests_path,
            now=now,
        )
        request = json_load(requests_path)["requests"][0]
        assert persisted["completion_notification_sent_at"] == "2026-09-23T16:38:00+02:00"
        assert request["status"] == "completed"
        assert request["completed_kwh"] == 8.2
        assert request["completed_by_session_id"] == "ev-session"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_persist_ev_completion_notification_continues_material_shortfall_request():
    now = datetime(2026, 9, 24, 3, 13, tzinfo=ZoneInfo("Europe/Prague"))
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_executor_ev_shortfall_request_"))
    try:
        session_path = tmp / "ev_session.json"
        requests_path = tmp / "requests.json"
        executor.ev_session.write_state(session_path, {
            "session_id": "ev-session",
            "state": "CLOSED",
            "request_id": "ev-1",
            "effective_target_kwh": 8.0,
            "delivered_kwh": 0.01,
        })
        executor.request_store.store_request(
            requests_path,
            {
                "id": "ev-1",
                "request_id": "ev-1",
                "type": "ev_charge",
                "status": "active",
                "required_ac_kwh": 8.0,
                "deadline": "2026-09-24T09:00:00+02:00",
            },
            replace_existing_same_type=True,
        )
        session_state = executor.ev_session.read_state(session_path)

        executor.persist_ev_completion_notification_if_sent(
            alerts=[{"sent": True, "key": "executor.ev_session_completed.ev-session"}],
            session_state=session_state,
            ev_session_path=session_path,
            requests_path=requests_path,
            now=now,
        )
        requests = json_load(requests_path)["requests"]
        request = next(item for item in requests if item["id"] == "ev-1")
        continuation = next(item for item in requests if item.get("continuation_of") == "ev-1")
        assert request["status"] == "partially_completed"
        assert request["completed_kwh"] == 0.01
        assert continuation["status"] == "active"
        assert continuation["required_ac_kwh"] == 7.99
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_ev_partial_session_creates_continuation_and_second_session_closes_it():
    now = datetime(2026, 10, 19, 13, 13, tzinfo=ZoneInfo("Europe/Prague"))
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_executor_ev_continuation_"))
    try:
        session_path = tmp / "ev_session.json"
        requests_path = tmp / "requests.json"
        deadline = "2026-10-20T09:00:00+02:00"
        executor.request_store.store_request(requests_path, {
            "id": "ev-1", "request_id": "ev-1", "type": "ev_charge",
            "status": "active", "required_ac_kwh": 6.0,
            "requested_ac_kwh_original": 6.0, "deadline": deadline,
            "source": "whatsapp",
        }, replace_existing_same_type=True)

        first_session = {
            "session_id": "ev-session-1", "state": "CLOSED", "request_id": "ev-1",
            "effective_target_kwh": 6.0, "delivered_kwh": 3.0,
        }
        executor.ev_session.write_state(session_path, first_session)
        executor.persist_ev_completion_notification_if_sent(
            alerts=[{"sent": True, "key": "executor.ev_session_completed.ev-session-1"}],
            session_state=first_session, ev_session_path=session_path,
            requests_path=requests_path, now=now,
        )

        doc = json_load(requests_path)
        original = next(item for item in doc["requests"] if item["id"] == "ev-1")
        continuation = next(item for item in doc["requests"] if item.get("continuation_of") == "ev-1")
        assert original["status"] == "partially_completed"
        assert original["completed_kwh"] == 3.0
        assert continuation["status"] == "active"
        assert continuation["required_ac_kwh"] == 3.0
        assert continuation["deadline"] == deadline
        assert continuation["source"] == "whatsapp"

        # Retrying the first completion cannot create a duplicate continuation.
        executor.persist_ev_completion_notification_if_sent(
            alerts=[{"sent": True, "key": "executor.ev_session_completed.ev-session-1"}],
            session_state=first_session, ev_session_path=session_path,
            requests_path=requests_path, now=now,
        )
        assert len([item for item in json_load(requests_path)["requests"]
                    if item.get("continuation_of") == "ev-1"]) == 1

        second_session = {
            "session_id": "ev-session-2", "state": "CLOSED",
            "request_id": continuation["id"], "effective_target_kwh": 3.0,
            "delivered_kwh": 4.7,
        }
        executor.ev_session.write_state(session_path, second_session)
        executor.persist_ev_completion_notification_if_sent(
            alerts=[{"sent": True, "key": "executor.ev_session_completed.ev-session-2"}],
            session_state=second_session, ev_session_path=session_path,
            requests_path=requests_path, now=now + timedelta(hours=3),
        )
        final_doc = json_load(requests_path)
        final_continuation = next(item for item in final_doc["requests"]
                                  if item["id"] == continuation["id"])
        assert final_continuation["status"] == "completed"
        assert final_continuation["completed_kwh"] == 4.7
        assert not [item for item in final_doc["requests"]
                    if item.get("continuation_of") == continuation["id"]]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_battery_disabled_still_runs_boiler_decision_and_needs_no_battery_soc():
    """Switch `battery_switch.py off`: executor writes no ECO plan, needs no SoC, keeps the boiler."""
    cfg = _cfg({"battery": {"enabled": False}, "system": {"dry_run": False, "battery_write_enabled": True}})
    now = datetime(2026, 12, 13, 22, 0, tzinfo=ZoneInfo(cfg.system.timezone))
    forecast = _forecast(cfg, now)
    slot = forecast["slots"][0]

    writes = []
    original = executor.execute_battery_plan
    executor.execute_battery_plan = lambda schedules, c: writes.append(schedules) or {"status": "written"}
    try:
        decision = executor.decide_battery_execution(forecast, slot, cfg, forecast_valid=True, now=now)
        invalid = executor.decide_battery_execution(forecast, slot, cfg, forecast_valid=False, now=now)
    finally:
        executor.execute_battery_plan = original

    assert writes == []                                    # the inverter is never written
    assert decision["status"] == "battery_disabled" and decision["execute"] is False
    assert invalid["status"] == "battery_disabled"         # even with an invalid forecast
    # a missing SoC is not a deviation when the battery is switched off
    assert executor.detect_plan_deviation({"soc_start_pct": 50.0}, {}, cfg, now=now) == (False, "BATTERY_DISABLED")


def _rebind_fixture(tmp: Path, *, delivered: float, required: float):
    """Synthetic session (6 kWh default) that gets a real request; returns the paths and state."""
    now = datetime(2026, 12, 15, 13, 20, tzinfo=ZoneInfo("Europe/Prague"))
    requests_path = tmp / "requests.json"
    session_path = tmp / "ev_session.json"
    requests_path.write_text(json.dumps({"schema_version": 10, "requests": [{
        "id": "req-1", "request_id": "req-1", "type": "ev_charge", "status": "active",
        "required_ac_kwh": required, "deadline": "2026-12-15T18:00:00+01:00",
        "created_at": "2026-12-15T13:11:27+01:00",
    }]}), encoding="utf-8")
    wallbox = {"available": True, "charging_power_w": 3000.0, "charging_energy_kwh": delivered, "source": "salia.chargedata"}
    started = executor.ev_session.update_session({}, now=now - timedelta(minutes=10), wallbox=dict(wallbox, charging_energy_kwh=0.2))
    executor.ev_session.write_state(session_path, started)
    state = executor.ev_session.update_persisted_session(
        session_path, now=now, wallbox=wallbox,
        active_ev_request=executor.active_ev_request(now, requests_path),
    )
    return now, requests_path, session_path, state


def test_rebound_session_with_energy_already_delivered_completes_request_and_keeps_charging():
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_rebind_done_"))
    try:
        now, requests_path, session_path, state = _rebind_fixture(tmp, delivered=4.5, required=4.0)
        assert state["request_satisfied_at_rebind"] is True and state["state"] == "ACTIVE"
        after = executor.complete_request_satisfied_at_rebind(
            state, now=now, session_path=session_path, requests_path=requests_path,
        )
        request = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]
        assert request["status"] == "completed"
        assert request["completion_reason"] == "ev_already_delivered_at_rebind"
        assert request["completed_kwh"] == 4.5 and request["completed_by_session_id"] == state["session_id"]
        assert after["state"] == "ACTIVE"                          # the charging continues
        assert "request_satisfied_at_rebind" not in after and after["request_completed_at_rebind"]
        # one-shot: a second executor run changes nothing
        again = executor.complete_request_satisfied_at_rebind(
            after, now=now + timedelta(minutes=5), session_path=session_path, requests_path=requests_path,
        )
        assert again == after
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_rebound_session_with_energy_still_missing_leaves_request_active():
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_ev_rebind_open_"))
    try:
        now, requests_path, session_path, state = _rebind_fixture(tmp, delivered=1.0, required=9.0)
        assert state["effective_target_kwh"] == 9.0 and not state.get("request_satisfied_at_rebind")
        after = executor.complete_request_satisfied_at_rebind(
            state, now=now, session_path=session_path, requests_path=requests_path,
        )
        request = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]
        assert request["status"] == "active" and after == state
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
