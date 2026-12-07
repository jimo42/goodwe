"""Hermetické testy pro planner.py v10 orchestration helpers.

Nečtou GoodWe ani produkční data; ověřují formát slotů, fallbacky,
terminální hodnotu a minimální forecast JSON kontrakt.
"""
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib.config import parse_config_dict  # noqa: E402
from lib import optimizer  # noqa: E402

PLANNER_PATH = Path(__file__).resolve().parent.parent / "planner.py"
spec = importlib.util.spec_from_file_location("planner_v10_module", PLANNER_PATH)
planner = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules[spec.name] = planner
spec.loader.exec_module(planner)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config.toml")


def _cfg(overrides: dict | None = None):
    with open(CONFIG_PATH, "rb") as f:
        raw = tomllib.load(f)
    raw = copy.deepcopy(raw)
    raw["system"]["horizon_hours"] = 1
    if overrides:
        for section, kv in overrides.items():
            raw.setdefault(section, {}).update(kv)
    return parse_config_dict(raw)


def _make_price_day(path: str, price: float) -> None:
    lines = []
    for h in range(24):
        for m in (0, 15, 30, 45):
            lines.append(f"{h:02d}:{m:02d};{price:.2f}".replace(".", ","))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _make_weather_day(path: str) -> None:
    lines = ["datetime;sun_pct;cloudcover_pct;shortwave_wm2;pv_estimate_kwh"]
    day = Path(path).stem
    for h in range(24):
        lines.append(f"{day}T{h:02d}:00;50;25;100;4.0")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def test_round_down_to_slot():
    dt = datetime(2026, 7, 22, 14, 44, 59)
    assert planner.round_down_to_slot(dt, 15) == datetime(2026, 7, 22, 14, 30)


def test_build_plan_inputs_uses_actual_price_weather_and_pool_load():
    cfg = _cfg()
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_planner_")
    try:
        prices_dir = os.path.join(tmp, "prices")
        weather_dir = os.path.join(tmp, "weather")
        os.makedirs(prices_dir)
        os.makedirs(weather_dir)
        day = "2026-07-22"
        _make_price_day(os.path.join(prices_dir, f"{day}.csv"), 100.0)
        _make_weather_day(os.path.join(weather_dir, f"{day}.csv"))

        starts = [datetime(2026, 7, 22, 9, 30) + timedelta(minutes=15 * i) for i in range(4)]
        opt_slots, meta = planner.build_plan_inputs(
            starts, cfg, prices_dir=prices_dir, weather_dir=weather_dir, base_profile={}
        )
        assert len(opt_slots) == 4
        assert meta[0].price_source == "actual"
        assert abs(meta[0].pv_estimate_kwh - 1.0) < 1e-9  # 4 kWh/hour / 4
        assert meta[0].base_load_source == "fallback_overnight_reserve"
        assert meta[0].pool_load_kwh > 0.0  # 09:30 je v ranním okně bazénu
        assert abs(opt_slots[0].fixed_load_kwh - meta[0].fixed_load_kwh) < 1e-9
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_weather_coverage_reports_first_missing_slot():
    cfg = _cfg()
    starts = [datetime(2026, 7, 22, 23, 45), datetime(2026, 7, 23, 0, 0)]
    tmp = tempfile.mkdtemp(prefix="planner_v11_weather_coverage_")
    try:
        weather_dir = os.path.join(tmp, "weather")
        prices_dir = os.path.join(tmp, "prices")
        os.makedirs(weather_dir)
        os.makedirs(prices_dir)
        _make_weather_day(os.path.join(weather_dir, "2026-07-22.csv"))
        _make_price_day(os.path.join(prices_dir, "2026-07-22.csv"), 100.0)
        _, meta = planner.build_plan_inputs(
            starts, cfg, prices_dir=prices_dir, weather_dir=weather_dir, base_profile={}
        )
        coverage = planner.weather_coverage(meta)
        assert coverage["complete"] is False
        assert coverage["covered_slots"] == 1
        assert coverage["missing_slots"] == 1
        assert coverage["first_missing_slot"] == "2026-07-23T00:00:00"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_terminal_value_is_capped_by_last_slot_import():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 12, 0)
    meta = [
        planner.SlotPlanInput(
            slot_start=now + timedelta(minutes=15 * i),
            price_eur_mwh=300.0,
            price_export_eur_mwh=300.0,
            price_source="actual",
            import_price_czk_kwh=high,
            export_revenue_czk_kwh=0.0,
            pv_estimate_kwh=0.0,
            base_load_expected_kwh=0.0,
            base_load_reserve_kwh=0.0,
            base_load_source="test",
            pool_load_kwh=0.0,
            pool_heat_pump_kwh=0.0,
            additional_load_kwh=0.0,
            export_allowed=True,
            effective_import_nonpositive=False,
            sun_pct=None,
            cloudcover_pct=None,
        )
        for i, high in enumerate([10.0, 10.0, 10.0, 1.0])
    ]
    assert planner.compute_terminal_value_czk_per_kwh(meta, cfg) <= 1.0


def test_build_forecast_document_minimal_contract():
    cfg = _cfg()
    start = datetime(2026, 7, 22, 12, 0)
    meta = [
        planner.SlotPlanInput(
            slot_start=start,
            price_eur_mwh=100.0,
            price_export_eur_mwh=100.0,
            price_source="actual",
            import_price_czk_kwh=1.0,
            export_revenue_czk_kwh=0.5,
            pv_estimate_kwh=0.0,
            base_load_expected_kwh=0.1,
            base_load_reserve_kwh=0.2,
            base_load_source="profile",
            pool_load_kwh=0.0,
            pool_heat_pump_kwh=0.0,
            additional_load_kwh=0.0,
            export_allowed=True,
            effective_import_nonpositive=False,
            sun_pct=None,
            cloudcover_pct=None,
        )
    ]
    result = optimizer.OptimizerResult(
        status="optimal",
        slots=[
            optimizer.SlotResult(
                slot_start=start,
                pv_to_fixed_load_kwh=0.0,
                pv_to_boiler_kwh=0.0,
                pv_to_battery_kwh=0.0,
                pv_to_grid_kwh=0.0,
                pv_curtailed_kwh=0.0,
                grid_to_fixed_load_kwh=0.1,
                grid_to_boiler_kwh=0.0,
                grid_to_battery_kwh=0.0,
                battery_to_fixed_load_kwh=0.0,
                battery_to_boiler_kwh=0.0,
                battery_to_grid_kwh=0.0,
                soc_start_kwh=7.4,
                soc_end_kwh=7.4,
                boiler_phase_on=(False, False, False),
                ev_delivered_kwh=0.0,
                grid_import_kwh=0.1,
                grid_export_kwh=0.0,
                battery_action="HOLD",
                boiler_hard_kwh=0.0,
                boiler_opportunistic_kwh=0.0,
            )
        ],
        economic_objective_czk=0.1,
        terminal_soc_kwh=7.4,
    )
    doc = planner.build_forecast_document(
        generated_at=start,
        valid_until=start + timedelta(minutes=90),
        cfg=cfg,
        live_state={"battery_soc": 50.0},
        meta=meta,
        result=result,
        active_requests=[],
        terminal_value_czk_per_kwh=0.0,
        planner_duration_seconds=1.234,
    )
    assert doc["schema_version"] == 10
    assert doc["solver"]["status"] == "optimal"
    assert doc["slots"][0]["slot_start"] == start.isoformat()
    assert "soc_start_pct" in doc["slots"][0]
    assert "reason_codes" in doc["slots"][0]
    assert doc["slots"][0]["fixed_load_kwh"] == 0.1
    assert doc["diagnostics"]["planned_boiler_kwh_next_24h"] == 0.0
    assert doc["diagnostics"]["planned_boiler_hard_kwh_next_24h"] == 0.0
    assert doc["diagnostics"]["planned_boiler_opportunistic_kwh_next_24h"] == 0.0
    assert doc["diagnostics"]["planner_duration_seconds"] == 1.234


def test_run_planner_does_not_replace_forecast_when_solver_is_nonoptimal():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 12, 0)
    tmp = Path(tempfile.mkdtemp(prefix="planner_v11_nonoptimal_forecast_"))
    output_path = tmp / "forecast_48h.json"
    original_forecast = {"solver": {"status": "optimal"}, "sentinel": "keep-me"}
    output_path.write_text(json.dumps(original_forecast), encoding="utf-8")

    originals = {
        "expire": planner.request_store.expire_past_requests,
        "additional": planner.load_additional_load_requests,
        "read_json": planner.read_json,
        "session": planner.ev_session.read_state,
        "build": planner.build_plan_inputs,
        "active": planner.load_active_requests,
        "budget": planner.boiler_daily_budget,
        "choose": planner.choose_requests,
        "optimize": planner.optimizer.optimize,
        "alerts": planner.send_planner_alerts,
    }
    meta = planner.SlotPlanInput(
        slot_start=now, price_eur_mwh=100.0, price_export_eur_mwh=100.0,
        price_source="actual", import_price_czk_kwh=1.0, export_revenue_czk_kwh=0.5,
        pv_estimate_kwh=0.0, base_load_expected_kwh=0.1, base_load_reserve_kwh=0.1,
        base_load_source="profile", pool_load_kwh=0.0, pool_heat_pump_kwh=0.0,
        additional_load_kwh=0.0, export_allowed=True, effective_import_nonpositive=False,
        sun_pct=None, cloudcover_pct=None,
    )
    opt_slot = optimizer.SlotInput(
        slot_start=now, price_import_czk_kwh=1.0, price_export_czk_kwh=0.5,
        export_allowed=True, effective_import_nonpositive=False, pv_kwh=0.0,
        fixed_load_kwh=0.1,
    )
    alert_calls = []
    try:
        planner.request_store.expire_past_requests = lambda *args, **kwargs: []
        planner.load_additional_load_requests = lambda *args, **kwargs: []
        planner.read_json = lambda *args, **kwargs: {}
        planner.ev_session.read_state = lambda *args, **kwargs: {}
        planner.build_plan_inputs = lambda *args, **kwargs: ([opt_slot], [meta])
        planner.load_active_requests = lambda *args, **kwargs: []
        planner.boiler_daily_budget = lambda *args, **kwargs: ({now.date(): 15.0}, {})
        planner.choose_requests = lambda *args, **kwargs: (None, None, [])
        planner.optimizer.optimize = lambda *args, **kwargs: optimizer.OptimizerResult(status="feasible")
        planner.send_planner_alerts = lambda **kwargs: alert_calls.append(kwargs["result"].status) or []

        result = planner.run_planner(
            cfg=cfg, now=now, live_state={"battery_soc": 50.0},
            output_path=output_path, verbose=False,
        )
    finally:
        planner.request_store.expire_past_requests = originals["expire"]
        planner.load_additional_load_requests = originals["additional"]
        planner.read_json = originals["read_json"]
        planner.ev_session.read_state = originals["session"]
        planner.build_plan_inputs = originals["build"]
        planner.load_active_requests = originals["active"]
        planner.boiler_daily_budget = originals["budget"]
        planner.choose_requests = originals["choose"]
        planner.optimizer.optimize = originals["optimize"]
        planner.send_planner_alerts = originals["alerts"]

    assert result["published"] is False
    assert result["solver"]["status"] == "feasible"
    assert json.loads(output_path.read_text(encoding="utf-8")) == original_forecast
    assert alert_calls == ["feasible"]
    shutil.rmtree(tmp, ignore_errors=True)


def test_forecast_document_splits_boiler_hard_and_opportunistic_energy():
    cfg = _cfg()
    start = datetime(2026, 7, 22, 12, 0)
    meta = [
        planner.SlotPlanInput(
            slot_start=start,
            price_eur_mwh=-50.0,
            price_export_eur_mwh=-50.0,
            price_source="actual",
            import_price_czk_kwh=-0.1,
            export_revenue_czk_kwh=-1.0,
            pv_estimate_kwh=0.0,
            base_load_expected_kwh=0.0,
            base_load_reserve_kwh=0.0,
            base_load_source="profile",
            pool_load_kwh=0.0,
            pool_heat_pump_kwh=0.0,
            additional_load_kwh=0.0,
            export_allowed=False,
            effective_import_nonpositive=True,
            sun_pct=None,
            cloudcover_pct=None,
        )
    ]
    result = optimizer.OptimizerResult(
        status="optimal",
        slots=[
            optimizer.SlotResult(
                slot_start=start,
                pv_to_fixed_load_kwh=0.0,
                pv_to_boiler_kwh=0.0,
                pv_to_battery_kwh=0.0,
                pv_to_grid_kwh=0.0,
                pv_curtailed_kwh=0.0,
                grid_to_fixed_load_kwh=0.0,
                grid_to_boiler_kwh=1.0,
                grid_to_battery_kwh=0.0,
                battery_to_fixed_load_kwh=0.0,
                battery_to_boiler_kwh=0.0,
                battery_to_grid_kwh=0.0,
                soc_start_kwh=7.4,
                soc_end_kwh=7.4,
                boiler_phase_on=(True, True, False),
                ev_delivered_kwh=0.0,
                grid_import_kwh=1.0,
                grid_export_kwh=0.0,
                battery_action="HOLD",
                boiler_hard_kwh=0.5,
                boiler_opportunistic_kwh=0.5,
            )
        ],
        economic_objective_czk=-1.0,
        terminal_soc_kwh=7.4,
    )

    doc = planner.build_forecast_document(
        generated_at=start,
        valid_until=start + timedelta(minutes=90),
        cfg=cfg,
        live_state={"battery_soc": 50.0},
        meta=meta,
        result=result,
        active_requests=[],
        terminal_value_czk_per_kwh=0.0,
    )

    slot = doc["slots"][0]
    assert slot["boiler_hard_kwh"] == 0.5
    assert slot["boiler_opportunistic_kwh"] == 0.5
    assert "BOILER_HARD_REQUEST" in slot["reason_codes"]
    assert "BOILER_OPPORTUNISTIC_ECONOMIC" in slot["reason_codes"]
    assert doc["diagnostics"]["planned_boiler_hard_kwh_next_24h"] == 0.5
    assert doc["diagnostics"]["planned_boiler_opportunistic_kwh_next_24h"] == 0.5


def test_additional_load_includes_unannounced_ev_assumption():
    cfg = _cfg()
    now = datetime(2026, 7, 22, 12, 0)
    detected = {
        "unannounced_ev_load": {
            "active": True,
            "power_kw": 1.6,
            "valid_until": (now + timedelta(hours=5)).isoformat(),
        }
    }
    kwh = planner.additional_load_kwh_for_slot(now, cfg.system.planning_step_minutes, [], detected)
    assert abs(kwh - 0.4) < 1e-9
    breakdown = planner.additional_load_breakdown_for_slot(now, cfg.system.planning_step_minutes, [], detected)
    assert breakdown["unannounced_ev_kw"] == 1.6
    assert breakdown["unannounced_ev_kwh"] == 0.4


def test_boiler_daily_budget_uses_delivered_today_and_full_future_limit():
    cfg = _cfg({"system": {"horizon_hours": 2}})
    now = datetime(2026, 8, 2, 23, 30)
    starts = [now + timedelta(minutes=15 * idx) for idx in range(8)]
    ledger = {"days": {"2026-08-02": {"commanded_kwh": 9.0, "estimated_delivered_kwh": 4.5}}}
    limits, diagnostics = planner.boiler_daily_budget(starts, cfg, now, ledger)
    assert limits[now.date()] == 10.5
    assert limits[(now + timedelta(days=1)).date()] == 15.0
    assert diagnostics["2026-08-02"]["commanded_before_plan_kwh"] == 9.0
    assert diagnostics["2026-08-02"]["estimated_delivered_before_plan_kwh"] == 4.5


def test_choose_requests_never_recommends_ev_start_in_past_for_replan():
    cfg = _cfg({"system": {"horizon_hours": 3}})
    now = datetime(2026, 9, 23, 12, 7)
    start = datetime(2026, 9, 23, 12, 0)
    starts = [start + timedelta(minutes=15 * i) for i in range(12)]
    opt_slots = [
        optimizer.SlotInput(
            slot_start=slot_start,
            price_import_czk_kwh=1.0,
            price_export_czk_kwh=0.0,
            export_allowed=True,
            effective_import_nonpositive=False,
            pv_kwh=0.0,
            fixed_load_kwh=0.1,
        )
        for slot_start in starts
    ]
    requests = [{
        "id": "ev-replan",
        "type": "ev_charge",
        "status": "active",
        "available_from": start,
        "deadline": start + timedelta(hours=3),
        "required_ac_kwh": cfg.ev.planning_power_kw * 0.5,
    }]

    ev_req, _, summary = planner.choose_requests(
        requests,
        starts,
        cfg,
        opt_slots,
        initial_soc_kwh=7.4,
        terminal_value_czk_per_kwh=0.0,
        now=now,
    )

    assert ev_req is not None
    recommended_start = summary[0]["recommendation"]["recommended_start"]
    assert recommended_start is not None
    assert datetime.fromisoformat(recommended_start) >= planner.round_up_to_slot(now, cfg.system.planning_step_minutes)
    assert ev_req.window_start_idx >= starts.index(planner.round_up_to_slot(now, cfg.system.planning_step_minutes))


def test_choose_requests_defers_far_ev_deadline_without_pv_rich_candidate():
    cfg = _cfg({"system": {"horizon_hours": 2}})
    start = datetime(2026, 7, 24, 12, 0)
    starts = [start + timedelta(minutes=15 * i) for i in range(8)]
    opt_slots = [
        optimizer.SlotInput(
            slot_start=slot_start,
            price_import_czk_kwh=1.0,
            price_export_czk_kwh=0.0,
            export_allowed=True,
            effective_import_nonpositive=False,
            pv_kwh=0.0,
            fixed_load_kwh=0.1,
        )
        for slot_start in starts
    ]
    requests = [
        {
            "id": "ev-far",
            "type": "ev_charge",
            "status": "active",
            "available_from": start,
            "deadline": start + timedelta(days=5),
            "required_ac_kwh": 2.0,
        }
    ]

    ev_req, boiler_req, summary = planner.choose_requests(
        requests,
        starts,
        cfg,
        opt_slots,
        initial_soc_kwh=7.4,
        terminal_value_czk_per_kwh=0.0,
    )

    assert ev_req is None
    assert boiler_req is None
    assert summary[0]["deadline_outside_current_horizon"] is True
    assert summary[0]["recommendation"]["recommended_start"] is None
    assert "není PV-rich" in summary[0]["recommendation"]["reason"]


def test_send_planner_alerts_for_infeasible_ev_request():
    cfg = _cfg()
    now = datetime(2026, 7, 24, 12, 0)
    result = optimizer.OptimizerResult(status="optimal", ev_unserved_kwh=0.0)
    active_requests = [
        {
            "type": "ev_charge",
            "id": "ev-impossible",
            "required_ac_kwh": 20.0,
            "deadline": "2026-07-24T14:00:00+02:00",
            "deadline_outside_current_horizon": False,
            "recommendation": {"feasible": False, "reason": "deadline příliš blízko"},
        }
    ]
    calls = []
    original = planner.alerting.notify.send
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_planner_alerts_")
    try:
        outcomes = planner.send_planner_alerts(
            now=now,
            cfg=cfg,
            result=result,
            active_requests=active_requests,
            requests_path=Path(tmp) / "requests.json",
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert len(outcomes) == 1
    assert outcomes[0]["sent"] is True
    assert "požadavek na nabití auta" in calls[0]


def test_send_planner_alerts_nonoptimal_run_emits_only_solver_alert():
    cfg = _cfg()
    now = datetime(2026, 7, 24, 12, 0)
    result = optimizer.OptimizerResult(status="feasible", ev_unserved_kwh=1.0)
    active_requests = [{
        "type": "ev_charge",
        "id": "ev-untrusted",
        "recommendation": {
            "feasible": True,
            "recommended_start": "2026-07-24T13:00:00+02:00",
            "expected_end": "2026-07-24T15:00:00+02:00",
        },
    }]
    calls = []
    original = planner.alerting.notify.send
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v11_nonoptimal_alerts_")
    try:
        outcomes = planner.send_planner_alerts(
            now=now, cfg=cfg, result=result, active_requests=active_requests,
            requests_path=Path(tmp) / "requests.json",
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert len(outcomes) == 1
    assert len(calls) == 1
    assert "solver statusem feasible" in calls[0]


def test_send_planner_alerts_does_not_alert_deferred_far_horizon_ev():
    cfg = _cfg()
    now = datetime(2026, 7, 24, 12, 0)
    result = optimizer.OptimizerResult(status="optimal")
    active_requests = [
        {
            "type": "ev_charge",
            "id": "ev-far",
            "deadline_outside_current_horizon": True,
            "recommendation": {
                "feasible": False,
                "reason": "Deadline je mimo aktuální 48h horizont a nejpozdější bezpečný start je také mimo horizont.",
            },
        }
    ]
    calls = []
    original = planner.alerting.notify.send
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_planner_alerts_")
    try:
        outcomes = planner.send_planner_alerts(
            now=now,
            cfg=cfg,
            result=result,
            active_requests=active_requests,
            requests_path=Path(tmp) / "requests.json",
            alert_state_path=Path(tmp) / "alert_state.json",
        )
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

    assert outcomes == []
    assert calls == []


def _write_ev_request_with_baseline(path: Path, *, status: str = "active", baseline: str | None = "2026-08-05T11:00:00+02:00"):
    item = {
        "id": "ev-1",
        "request_id": "ev-1",
        "type": "ev_charge",
        "status": status,
    }
    if baseline is not None:
        item["ev_schedule_notification"] = {
            "initial_notified_start": "2026-08-05T11:00:00+02:00",
            "initial_notified_end": "2026-08-05T14:00:00+02:00",
            "last_notified_start": baseline,
            "last_notified_end": "2026-08-05T14:00:00+02:00",
            "last_notified_at": "2026-08-04T00:00:00+02:00",
        }
    path.write_text(json.dumps({"schema_version": 10, "requests": [item]}), encoding="utf-8")


def _ev_summary(
    start: str | None,
    end: str | None = "2026-08-05T14:00:00+02:00",
    *,
    feasible: bool = True,
    request_id: str = "ev-1",
):
    return [{
        "id": request_id,
        "type": "ev_charge",
        "recommendation": {
            "feasible": feasible,
            "recommended_start": start,
            "expected_end": end,
        },
    }]


def test_ev_schedule_change_ignores_59_minutes_and_alerts_exactly_60_both_directions():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-08-04T00:30:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_ev_shift_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        _write_ev_request_with_baseline(requests_path)
        ignored = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:01:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        earlier = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:00:00+02:00", "2026-08-05T13:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        later = planner.send_ev_schedule_change_alerts(
            now=now + timedelta(minutes=1),
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T11:00:00+02:00", "2026-08-05T14:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        metadata = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]["ev_schedule_notification"]
        assert ignored == []
        assert earlier[0]["sent"] is True and earlier[0]["shift_minutes"] == 60.0
        assert later[0]["sent"] is True and later[0]["shift_minutes"] == 60.0
        assert "10:00–13:00" in calls[0] and "dříve" in calls[0]
        assert "11:00–14:00" in calls[1] and "později" in calls[1]
        assert metadata["initial_notified_start"] == "2026-08-05T11:00:00+02:00"
        assert metadata["last_notified_start"] == "2026-08-05T11:00:00+02:00"
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def _ev_forecast_with_cost():
    """Two 15 min slots, 1 kWh EV each, no PV, grid imports 1 kWh at 3 and 5 CZK/kWh."""
    return {"slots": [
        {
            "slot_start": "2026-08-05T10:00:00+02:00", "ev_load_kwh": 1.0, "grid_import_kwh": 1.0,
            "import_price_czk_kwh": 3.0, "pv_estimate_kwh": 0.0, "fixed_load_kwh": 0.0,
        },
        {
            "slot_start": "2026-08-05T10:15:00+02:00", "ev_load_kwh": 1.0, "grid_import_kwh": 1.0,
            "import_price_czk_kwh": 5.0, "pv_estimate_kwh": 0.0, "fixed_load_kwh": 0.0,
        },
        {   # outside the announced window, must not be priced
            "slot_start": "2026-08-05T10:30:00+02:00", "ev_load_kwh": 1.0, "grid_import_kwh": 1.0,
            "import_price_czk_kwh": 100.0, "pv_estimate_kwh": 0.0, "fixed_load_kwh": 0.0,
        },
    ]}


def test_ev_schedule_change_message_includes_estimated_price_when_forecast_given():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-08-04T00:30:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v11_test_ev_shift_cost_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        _write_ev_request_with_baseline(requests_path)
        outcomes = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:00:00+02:00", "2026-08-05T10:30:00+02:00"),
            requests_path=requests_path,
            alert_state_path=Path(tmp) / "alert_state.json",
            forecast=_ev_forecast_with_cost(),
        )
        assert outcomes[0]["sent"] is True
        assert calls[0].endswith("nový start je o 60 minut dříve. Odhadovaná cena: 8 Kč.")
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def test_ev_schedule_change_message_has_no_price_without_forecast_or_priced_slots():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-08-04T00:30:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v11_test_ev_shift_noprice_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        _write_ev_request_with_baseline(requests_path)
        planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:00:00+02:00", "2026-08-05T13:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        planner.send_ev_schedule_change_alerts(
            now=now + timedelta(minutes=1),
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T11:00:00+02:00", "2026-08-05T14:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
            forecast={"slots": []},
        )
        assert len(calls) == 2
        assert all("Odhadovaná cena" not in c for c in calls)
        assert calls[0].endswith("nový start je o 60 minut dříve.")
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def test_ev_schedule_change_accumulates_small_shifts_against_last_announced_start():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-08-04T00:30:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_ev_shift_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        _write_ev_request_with_baseline(requests_path)
        first = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:45:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        second = planner.send_ev_schedule_change_alerts(
            now=now + timedelta(minutes=1),
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:00:00+02:00", "2026-08-05T13:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        metadata = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]["ev_schedule_notification"]
        assert first == []
        assert second[0]["sent"] is True
        assert len(calls) == 1
        assert metadata["last_notified_start"] == "2026-08-05T10:00:00+02:00"
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def test_ev_schedule_change_retains_baseline_on_send_failure_and_retries():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-08-04T00:30:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_ev_shift_")
    original = planner.alerting.notify.send
    send_results = iter((False, True))
    planner.alerting.notify.send = lambda message, **kwargs: next(send_results)
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        _write_ev_request_with_baseline(requests_path)
        failed = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        after_failure = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]["ev_schedule_notification"]
        retried = planner.send_ev_schedule_change_alerts(
            now=now + timedelta(minutes=1),
            cfg=cfg,
            active_requests=_ev_summary("2026-08-05T10:00:00+02:00"),
            requests_path=requests_path,
            alert_state_path=alert_path,
        )
        after_retry = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]["ev_schedule_notification"]
        assert failed[0]["reason"] == "send_failed"
        assert after_failure["last_notified_start"] == "2026-08-05T11:00:00+02:00"
        assert retried[0]["sent"] is True
        assert after_retry["last_notified_start"] == "2026-08-05T10:00:00+02:00"
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)




def test_ev_schedule_change_suppresses_completed_stale_request():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-09-20T04:07:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v11_test_ev_stale_schedule_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        requests_path.write_text(json.dumps({
            "requests": [{
                "id": "ev-done",
                "request_id": "ev-done",
                "type": "ev_charge",
                "status": "active",
                "required_ac_kwh": 9.0,
                "remaining_kwh": 0.0,
                "deadline": "2026-09-20T06:00:00+02:00",
                "ev_schedule_notification": {
                    "initial_notified_start": "2026-09-20T01:00:00+02:00",
                    "initial_notified_end": "2026-09-20T04:00:00+02:00",
                    "initial_notified_at": "2026-09-19T15:00:00+02:00",
                    "last_notified_start": "2026-09-20T01:00:00+02:00",
                    "last_notified_end": "2026-09-20T04:00:00+02:00",
                    "last_notified_at": "2026-09-19T15:00:00+02:00",
                },
            }]
        }), encoding="utf-8")

        outcomes = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=[{
                "id": "ev-done",
                "type": "ev_charge",
                "status": "active",
                "required_ac_kwh": 9.0,
                "remaining_kwh": 0.0,
                "deadline": "2026-09-20T06:00:00+02:00",
                "recommendation": {
                    "feasible": True,
                    "recommended_start": "2026-09-20T10:15:00+02:00",
                    "expected_end": "2026-09-20T13:45:00+02:00",
                },
            }],
            requests_path=requests_path,
            alert_state_path=alert_path,
        )

        metadata = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]["ev_schedule_notification"]
        assert outcomes == [{"sent": False, "reason": "ev_schedule_request_completed", "request_id": "ev-done"}]
        assert calls == []
        assert metadata["last_notified_start"] == "2026-09-20T01:00:00+02:00"
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)

def test_ev_schedule_change_skips_mostly_completed_physical_ev_session():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-09-19T14:07:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v11_test_ev_mostly_done_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        detected_path = Path(tmp) / "detected_loads.json"
        session_path = Path(tmp) / "ev_session_state.json"
        _write_ev_request_with_baseline(requests_path, baseline="2026-09-19T12:15:00+02:00")
        detected_path.write_text(json.dumps({
            "ev": {
                "wallbox": {
                    "available": True,
                    "charging_energy_kwh": 8.5,
                    "charging_power_w": 505.0,
                }
            }
        }), encoding="utf-8")
        session_path.write_text(json.dumps({
            "state": "ACTIVE",
            "delivered_kwh": 8.5,
            "effective_target_kwh": 9.0,
            "current_power_w": 505.0,
        }), encoding="utf-8")

        outcomes = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=[{
                "id": "ev-1",
                "type": "ev_charge",
                "required_ac_kwh": 9.0,
                "requested_ac_kwh_original": 9.0,
                "recommendation": {
                    "feasible": True,
                    "recommended_start": "2026-09-20T10:15:00+02:00",
                    "expected_end": "2026-09-20T13:45:00+02:00",
                },
            }],
            requests_path=requests_path,
            alert_state_path=alert_path,
            ev_session_state_path=session_path,
            detected_loads_path=detected_path,
        )
        metadata = json.loads(requests_path.read_text(encoding="utf-8"))["requests"][0]["ev_schedule_notification"]
        assert outcomes == [{
            "sent": False,
            "reason": "ev_replan_skipped_mostly_completed",
            "request_id": "ev-1",
            "threshold_fraction": planner.EV_REPLAN_SKIP_COMPLETION_FRACTION,
        }]
        assert calls == []
        assert metadata["last_notified_start"] == "2026-09-19T12:15:00+02:00"
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def test_ev_schedule_change_does_not_skip_stopped_ev_historical_counter():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-09-19T15:20:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v11_test_ev_stopped_counter_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        detected_path = Path(tmp) / "detected_loads.json"
        session_path = Path(tmp) / "ev_session_state.json"
        _write_ev_request_with_baseline(requests_path, baseline="2026-09-19T12:15:00+02:00")
        detected_path.write_text(json.dumps({
            "ev": {
                "wallbox": {
                    "available": True,
                    "charging_energy_kwh": 8.5,
                    "charging_power_w": 6.0,
                }
            }
        }), encoding="utf-8")
        session_path.write_text(json.dumps({
            "state": "CLOSED",
            "delivered_kwh": 8.5,
            "current_power_w": 6.0,
        }), encoding="utf-8")

        outcomes = planner.send_ev_schedule_change_alerts(
            now=now,
            cfg=cfg,
            active_requests=[{
                "id": "ev-1",
                "type": "ev_charge",
                "required_ac_kwh": 9.0,
                "requested_ac_kwh_original": 9.0,
                "recommendation": {
                    "feasible": True,
                    "recommended_start": "2026-09-20T10:15:00+02:00",
                    "expected_end": "2026-09-20T13:45:00+02:00",
                },
            }],
            requests_path=requests_path,
            alert_state_path=alert_path,
            ev_session_state_path=session_path,
            detected_loads_path=detected_path,
        )
        assert len(outcomes) == 1
        assert outcomes[0]["sent"] is True
        assert len(calls) == 1
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def test_ev_schedule_change_skips_missing_baseline_start_infeasible_and_inactive_request():
    cfg = _cfg()
    now = datetime.fromisoformat("2026-08-04T00:30:00+02:00")
    tmp = tempfile.mkdtemp(prefix="planner_v10_test_ev_shift_")
    original = planner.alerting.notify.send
    calls = []
    planner.alerting.notify.send = lambda message, **kwargs: calls.append(message) or True
    try:
        requests_path = Path(tmp) / "requests.json"
        alert_path = Path(tmp) / "alert_state.json"
        cases = [
            ("active", None, _ev_summary("2026-08-05T10:00:00+02:00")),
            ("active", "2026-08-05T11:00:00+02:00", _ev_summary(None)),
            ("active", "2026-08-05T11:00:00+02:00", _ev_summary("2026-08-05T10:00:00+02:00", feasible=False)),
            ("active", "2026-08-05T11:00:00+02:00", _ev_summary("2026-08-05T10:00:00+02:00", request_id="ev-other")),
            ("replaced", "2026-08-05T11:00:00+02:00", _ev_summary("2026-08-05T10:00:00+02:00")),
        ]
        for status, baseline, summary in cases:
            _write_ev_request_with_baseline(requests_path, status=status, baseline=baseline)
            assert planner.send_ev_schedule_change_alerts(
                now=now,
                cfg=cfg,
                active_requests=summary,
                requests_path=requests_path,
                alert_state_path=alert_path,
            ) == []
        assert calls == []
    finally:
        planner.alerting.notify.send = original
        shutil.rmtree(tmp, ignore_errors=True)


def test_unrelated_active_ev_session_does_not_suppress_new_future_ev_window():
    cfg = _cfg({"system": {"horizon_hours": 48}})
    starts = [datetime(2026, 9, 19, 14, 15) + timedelta(minutes=15 * i) for i in range(192)]
    opt_slots = [
        optimizer.SlotInput(dt, 1.0, 0.0, True, False, 0.0, 0.1)
        for dt in starts
    ]
    request = {
        "id": "new-ev", "type": "ev_charge", "required_ac_kwh": 9.0,
        "requested_ac_kwh_original": 9.0,
        "deadline": datetime(2026, 9, 20, 14, 0), "available_from": starts[0],
    }
    session = {
        "state": "ACTIVE", "session_id": "ev-stale-session",
        "request_id": "old-ev", "effective_target_kwh": 9.0,
        "delivered_kwh": 8.5, "request_remaining_kwh": 0.5,
        "physical_remaining_to_max_kwh": 0.5, "current_power_w": 505.0,
    }

    ev_req, _boiler, summary = planner.choose_requests(
        [request], starts, cfg, opt_slots, 7.0, 0.0, ev_session_state=session, now=starts[0]
    )

    assert ev_req is not None
    assert ev_req.required_ac_kwh == 9.0
    ev_summary = next(item for item in summary if item.get("id") == "new-ev")
    assert ev_summary.get("window_locked") is not True
    assert ev_summary.get("mostly_completed_by_active_session", False) is False
    assert ev_summary["delivered_kwh"] == 0.0
    assert ev_summary["request_remaining_kwh"] == 9.0
    assert ev_summary["recommendation"]["recommended_start"] is not None
    assert "více než dvě třetiny" not in ev_summary["recommendation"]["reason"]
    assert ev_summary["ignored_session_request_id"] == "old-ev"


def test_active_ev_session_locks_current_window_and_reserves_to_physical_max():
    cfg = _cfg({"system": {"horizon_hours": 4}})
    starts = [datetime(2026, 8, 7, 12, 0) + timedelta(minutes=15 * i) for i in range(16)]
    opt_slots = [
        optimizer.SlotInput(dt, 1.0, 0.0, True, False, 0.0, 0.1)
        for dt in starts
    ]
    request = {
        "id": "ev-user", "type": "ev_charge", "required_ac_kwh": 4.0,
        "deadline": starts[-1] + timedelta(minutes=15), "available_from": starts[0],
    }
    session = {
        "state": "ACTIVE", "session_id": "ev-session", "request_id": "ev-user",
        "request_source": "user", "effective_target_kwh": 4.0,
        "delivered_kwh": 4.5, "request_remaining_kwh": 0.0,
        "physical_remaining_to_max_kwh": 4.5, "current_power_w": 3060.0,
    }
    ev_req, _boiler, summary = planner.choose_requests(
        [request], starts, cfg, opt_slots, 7.0, 0.0, ev_session_state=session
    )
    assert ev_req is not None
    assert ev_req.window_start_idx == 0
    assert ev_req.required_ac_kwh == 4.5
    assert ev_req.fixed_profile is True
    ev_summary = next(item for item in summary if item.get("session_id") == "ev-session")
    assert ev_summary["window_locked"] is True
    assert ev_summary["request_remaining_kwh"] == 0.0


def test_detected_ev_is_removed_when_persistent_session_models_it():
    detected = {
        "planning_adjustment": {"kw": 4.0, "components_kw": {"ev": 3.0, "boiler": 1.0}},
        "unannounced_ev_load": {"active": True, "power_kw": 3.0, "assumed_total_kwh": 8.0},
    }
    cleaned = planner.detected_loads_without_session_ev(detected, {"state": "PAUSED"})
    assert cleaned["planning_adjustment"]["kw"] == 1.0
    assert cleaned["planning_adjustment"]["components_kw"]["ev"] == 0.0
    assert cleaned["unannounced_ev_load"]["active"] is False


def test_closed_ev_shortfall_below_two_kwh_is_tolerated_not_replanned():
    cfg = _cfg({"system": {"horizon_hours": 4}})
    starts = [datetime(2026, 8, 7, 12, 0) + timedelta(minutes=15 * i) for i in range(16)]
    opt_slots = [optimizer.SlotInput(dt, 1.0, 0.0, True, False, 0.0, 0.1) for dt in starts]
    request = {
        "id": "ev-user", "type": "ev_charge", "required_ac_kwh": 8.0,
        "deadline": starts[-1] + timedelta(minutes=15), "available_from": starts[0],
    }
    session = {
        "state": "CLOSED", "request_id": "ev-user", "delivered_kwh": 7.9,
    }
    ev_req, _boiler, summary = planner.choose_requests(
        [request], starts, cfg, opt_slots, 7.0, 0.0, ev_session_state=session
    )
    assert ev_req is None
    ev_summary = next(item for item in summary if item.get("id") == "ev-user")
    assert ev_summary["closure_shortfall_tolerated"] is True
    assert ev_summary["actual_request_shortfall_kwh"] == 0.1


def test_unrelated_active_ev_session_does_not_complete_new_request():
    cfg = _cfg({"system": {"horizon_hours": 4}})
    starts = [datetime(2026, 10, 2, 13, 0) + timedelta(minutes=15 * i) for i in range(16)]
    opt_slots = [optimizer.SlotInput(dt, 1.0, 0.0, True, False, 0.0, 0.1) for dt in starts]
    request = {
        "id": "new-request",
        "request_id": "new-request",
        "type": "ev_charge",
        "required_ac_kwh": 9.0,
        "available_from": starts[0],
        "deadline": starts[-1] + timedelta(minutes=15),
    }
    session = {
        "session_id": "ev-old",
        "state": "ACTIVE",
        "request_id": "old-request",
        "delivered_kwh": 6.72,
        "current_power_w": 10.6,
    }

    ev_req, _boiler, summary = planner.choose_requests(
        [request], starts, cfg, opt_slots, 7.0, 0.0, ev_session_state=session
    )

    assert ev_req is not None
    assert ev_req.required_ac_kwh == 9.0
    ev_summary = next(item for item in summary if item.get("id") == "new-request")
    assert ev_summary.get("mostly_completed_by_active_session", False) is False
    assert ev_summary["delivered_kwh"] == 0.0
    assert ev_summary["request_remaining_kwh"] == 9.0
    assert ev_summary["recommendation"]["recommended_start"] is not None
    assert "Probíhající fyzické nabíjení" not in ev_summary["recommendation"]["reason"]
    assert ev_summary["ignored_session_request_id"] == "old-request"


def test_same_request_active_ev_session_still_locks_current_window():
    cfg = _cfg({"system": {"horizon_hours": 4}})
    starts = [datetime(2026, 10, 2, 13, 0) + timedelta(minutes=15 * i) for i in range(16)]
    opt_slots = [optimizer.SlotInput(dt, 1.0, 0.0, True, False, 0.0, 0.1) for dt in starts]
    request = {
        "id": "same-request",
        "request_id": "same-request",
        "type": "ev_charge",
        "required_ac_kwh": 9.0,
        "available_from": starts[0],
        "deadline": starts[-1] + timedelta(minutes=15),
    }
    session = {
        "session_id": "ev-current",
        "state": "ACTIVE",
        "request_id": "same-request",
        "delivered_kwh": 6.72,
        "current_power_w": 2500.0,
    }

    ev_req, _boiler, summary = planner.choose_requests(
        [request], starts, cfg, opt_slots, 7.0, 0.0, ev_session_state=session
    )

    assert ev_req is None
    ev_summary = next(item for item in summary if item.get("id") == "same-request")
    assert ev_summary["window_locked"] is True
    assert ev_summary["session_request_id"] == "same-request"
    assert ev_summary["delivered_kwh"] == 6.72
    assert ev_summary["planning_remaining_to_physical_max_kwh"] == 0.0
    assert "Probíhající fyzická relace" in ev_summary["recommendation"]["reason"]

def test_config_battery_enabled_defaults_true_and_can_be_disabled():
    with open(CONFIG_PATH, "rb") as f:
        raw = tomllib.load(f)
    raw = copy.deepcopy(raw)
    raw.get("battery", {}).pop("enabled", None)
    cfg = parse_config_dict(raw)
    assert cfg.battery.enabled is True
    disabled = _cfg({"battery": {"enabled": False}})
    assert disabled.battery.enabled is False
    effective = planner.no_battery_config(disabled)
    assert effective.battery.enabled is False
    assert effective.battery.capacity_kwh == 0.0
    assert effective.battery.max_charge_kw == 0.0
    assert effective.battery.max_discharge_kw == 0.0
    assert planner.soc_pct_to_kwh(50.0, disabled) == 0.0



def test_choose_requests_with_disabled_battery_uses_effective_zero_battery_config():
    cfg = _cfg({"system": {"horizon_hours": 2}, "battery": {"enabled": False}})
    effective_cfg = planner.no_battery_config(cfg)
    starts = [datetime(2026, 9, 17, 9, 0) + timedelta(minutes=15 * i) for i in range(8)]
    opt_slots = [
        optimizer.SlotInput(
            slot_start=dt,
            price_import_czk_kwh=3.0,
            price_export_czk_kwh=0.5,
            export_allowed=True,
            effective_import_nonpositive=False,
            pv_kwh=0.0,
            fixed_load_kwh=0.1,
        )
        for dt in starts
    ]
    request = {
        "id": "ev-no-battery",
        "request_id": "ev-no-battery",
        "type": "ev_charge",
        "required_ac_kwh": 3.0,
        "available_from": starts[0],
        "deadline": starts[-1] + timedelta(minutes=15),
    }

    ev_req, _boiler_req, summary = planner.choose_requests(
        [request],
        starts,
        effective_cfg,
        opt_slots,
        initial_soc_kwh=0.0,
        terminal_value_czk_per_kwh=0.0,
        ev_session_state={},
    )

    assert ev_req is not None
    assert ev_req.required_ac_kwh == 3.0
    ev_summary = next(item for item in summary if item.get("id") == "ev-no-battery")
    rec = ev_summary["recommendation"]
    assert rec["feasible"] is True
    assert rec["expected_delivered_kwh"] == 3.0





def test_active_ev_session_user_facing_start_is_not_in_past():
    cfg = _cfg({"system": {"horizon_hours": 2}, "battery": {"enabled": False}})
    effective_cfg = planner.no_battery_config(cfg)
    starts = [datetime(2026, 9, 18, 13, 15) + timedelta(minutes=15 * i) for i in range(8)]
    opt_slots = [optimizer.SlotInput(dt, 3.0, 0.5, True, False, 0.0, 0.1) for dt in starts]
    session = {
        "state": "ACTIVE",
        "request_id": "same-ev",
        "session_id": "ev-same-session",
        "request_source": "whatsapp",
        "requested_ac_kwh_original": 9.0,
        "effective_target_kwh": 9.0,
        "delivered_kwh": 3.7,
        "request_remaining_kwh": 5.3,
        "physical_remaining_to_max_kwh": 5.3,
        "current_power_w": None,
    }
    current_request = {
        "id": "same-ev",
        "request_id": "same-ev",
        "type": "ev_charge",
        "required_ac_kwh": 9.0,
        "requested_ac_kwh_original": 9.0,
        "source": "whatsapp",
        "available_from": starts[0],
        "deadline": datetime(2026, 9, 19, 14, 0),
    }

    ev_req, _boiler_req, summary = planner.choose_requests(
        [current_request],
        starts,
        effective_cfg,
        opt_slots,
        0.0,
        0.0,
        ev_session_state=session,
        now=datetime(2026, 9, 18, 13, 29, 2),
    )

    assert ev_req is not None
    assert ev_req.window_start_idx == 0
    ev_summary = next(item for item in summary if item.get("type") == "ev_charge")
    rec = ev_summary["recommendation"]
    assert rec["recommended_start"] == datetime(2026, 9, 18, 13, 30).isoformat()
    assert rec["latest_safe_start"] == datetime(2026, 9, 18, 13, 30).isoformat()

def test_active_ev_session_does_not_lock_different_new_user_request():
    cfg = _cfg({"system": {"horizon_hours": 24}, "battery": {"enabled": False}})
    effective_cfg = planner.no_battery_config(cfg)
    starts = [datetime(2026, 9, 18, 11, 15) + timedelta(minutes=15 * i) for i in range(96)]
    opt_slots = [
        optimizer.SlotInput(
            slot_start=dt,
            price_import_czk_kwh=1.0 if 16 <= i < 29 else 10.0,
            price_export_czk_kwh=0.5,
            export_allowed=True,
            effective_import_nonpositive=False,
            pv_kwh=0.0,
            fixed_load_kwh=0.1,
        )
        for i, dt in enumerate(starts)
    ]
    current_request = {
        "id": "new-ev",
        "request_id": "new-ev",
        "type": "ev_charge",
        "required_ac_kwh": 9.0,
        "requested_ac_kwh_original": 9.0,
        "source": "whatsapp",
        "available_from": starts[0],
        "deadline": starts[-1] + timedelta(minutes=15),
    }
    old_session = {
        "state": "ACTIVE",
        "request_id": "old-ev",
        "session_id": "ev-old-session",
        "request_source": "user",
        "requested_ac_kwh_original": 3.0,
        "effective_target_kwh": 3.0,
        "delivered_kwh": 3.7,
        "request_remaining_kwh": 0.0,
        "physical_remaining_to_max_kwh": 5.3,
        "current_power_w": None,
    }

    ev_req, _boiler_req, summary = planner.choose_requests(
        [current_request],
        starts,
        effective_cfg,
        opt_slots,
        initial_soc_kwh=0.0,
        terminal_value_czk_per_kwh=0.0,
        ev_session_state=old_session,
    )

    assert ev_req is not None
    assert ev_req.fixed_profile is False
    ev_summary = next(item for item in summary if item.get("type") == "ev_charge")
    assert ev_summary["id"] == "new-ev"
    assert ev_summary["deadline"] == "2026-09-19T11:15:00"
    assert ev_summary["requested_ac_kwh_original"] == 9.0
    assert ev_summary["required_ac_kwh"] == 9.0
    assert ev_summary["delivered_kwh"] == 0.0
    assert ev_summary["request_remaining_kwh"] == 9.0
    rec = ev_summary["recommendation"]
    assert rec["feasible"] is True
    assert rec["recommended_start"] != starts[0].isoformat()
    assert starts[12].isoformat() <= rec["recommended_start"] <= starts[20].isoformat()
    assert rec["expected_delivered_kwh"] == 9.0



def test_active_ev_session_locks_matching_request_for_forecast_correlation():
    cfg = _cfg({"system": {"horizon_hours": 2}, "battery": {"enabled": False}})
    effective_cfg = planner.no_battery_config(cfg)
    starts = [datetime(2026, 9, 18, 11, 15) + timedelta(minutes=15 * i) for i in range(8)]
    opt_slots = [optimizer.SlotInput(dt, 3.0, 0.5, True, False, 0.0, 0.1) for dt in starts]
    current_request = {
        "id": "same-ev",
        "request_id": "same-ev",
        "type": "ev_charge",
        "required_ac_kwh": 9.0,
        "requested_ac_kwh_original": 9.0,
        "source": "whatsapp",
        "available_from": starts[0],
        "deadline": datetime(2026, 9, 19, 14, 0),
    }
    session = {
        "state": "ACTIVE",
        "request_id": "same-ev",
        "session_id": "ev-same-session",
        "request_source": "whatsapp",
        "requested_ac_kwh_original": 9.0,
        "effective_target_kwh": 9.0,
        "delivered_kwh": 3.7,
        "request_remaining_kwh": 5.3,
        "physical_remaining_to_max_kwh": 5.3,
        "current_power_w": None,
    }

    ev_req, _boiler_req, summary = planner.choose_requests(
        [current_request], starts, effective_cfg, opt_slots, 0.0, 0.0, ev_session_state=session
    )

    assert ev_req is not None
    assert ev_req.fixed_profile is True
    ev_summary = next(item for item in summary if item.get("type") == "ev_charge")
    assert ev_summary["id"] == "same-ev"
    assert ev_summary["session_request_id"] == "same-ev"
    assert ev_summary["deadline"] == "2026-09-19T14:00:00"
    rec = ev_summary["recommendation"]
    assert rec["feasible"] is True
    assert rec["recommended_start"] == starts[0].isoformat()
    assert rec["expected_delivered_kwh"] == 5.3

def test_build_forecast_document_marks_disabled_battery_without_soc_percentages():
    cfg = _cfg({"battery": {"enabled": False}})
    now = datetime(2026, 7, 22, 12, 0)
    meta = [planner.SlotPlanInput(
        slot_start=now,
        price_eur_mwh=50.0,
        price_export_eur_mwh=50.0,
        price_source="actual",
        import_price_czk_kwh=1.0,
        export_revenue_czk_kwh=0.5,
        pv_estimate_kwh=1.0,
        base_load_expected_kwh=0.2,
        base_load_reserve_kwh=0.0,
        base_load_source="profile",
        pool_load_kwh=0.0,
        pool_heat_pump_kwh=0.0,
        additional_load_kwh=0.0,
        export_allowed=True,
        effective_import_nonpositive=False,
        sun_pct=None,
        cloudcover_pct=None,
    )]
    result = optimizer.OptimizerResult(status="optimal", slots=[optimizer.SlotResult(
        slot_start=now,
        pv_to_fixed_load_kwh=0.2,
        pv_to_boiler_kwh=0.0,
        pv_to_battery_kwh=0.0,
        pv_to_grid_kwh=0.8,
        pv_curtailed_kwh=0.0,
        grid_to_fixed_load_kwh=0.0,
        grid_to_boiler_kwh=0.0,
        grid_to_battery_kwh=0.0,
        battery_to_fixed_load_kwh=0.0,
        battery_to_boiler_kwh=0.0,
        battery_to_grid_kwh=0.0,
        soc_start_kwh=0.0,
        soc_end_kwh=0.0,
        boiler_phase_on=(False, False, False),
        ev_delivered_kwh=0.0,
        grid_import_kwh=0.0,
        grid_export_kwh=0.8,
        battery_action=optimizer.ACTION_DISABLED,
    )])

    doc = planner.build_forecast_document(
        generated_at=now,
        valid_until=now + timedelta(minutes=30),
        cfg=cfg,
        live_state={"battery_soc": None},
        meta=meta,
        result=result,
        active_requests=[],
        terminal_value_czk_per_kwh=0.0,
        additional_requests=[],
        detected_loads={},
        planner_duration_seconds=0.001,
        boiler_budget_diagnostics={},
    )

    assert doc["battery_mode"] == "disabled"
    assert doc["current_soc_pct"] is None
    assert doc["slots"][0]["soc_start_pct"] is None
    assert doc["slots"][0]["soc_end_pct"] is None
    assert doc["slots"][0]["battery_action"] == "DISABLED"
    assert doc["slots"][0]["battery_power_kw"] == 0.0


def test_load_active_requests_ignores_completed_ev_request():
    tmp = tempfile.mkdtemp(prefix="planner_v11_completed_request_")
    try:
        path = Path(tmp) / "requests.json"
        path.write_text(json.dumps({"requests": [
            {
                "id": "ev-completed",
                "request_id": "ev-completed",
                "type": "ev_charge",
                "status": "completed",
                "required_ac_kwh": 8.0,
                "deadline": "2026-09-24T09:00:00+02:00",
                "completed_at": "2026-09-23T16:38:00+02:00",
            },
            {
                "id": "load-active",
                "request_id": "load-active",
                "type": "additional_load",
                "status": "active",
                "power_kw": 1.0,
                "start": "2026-09-24T10:00:00+02:00",
                "end": "2026-09-24T11:00:00+02:00",
            },
        ]}), encoding="utf-8")

        active = planner.load_active_requests(path)

        assert [item["id"] for item in active] == ["load-active"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
