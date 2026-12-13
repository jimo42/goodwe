"""Hermetic tests for battery_switch.py (no inverter, no planner run, temp files only)."""

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

_SPEC = importlib.util.spec_from_file_location("battery_switch_module", HERE.parent / "battery_switch.py")
bs = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = bs
_SPEC.loader.exec_module(bs)

SAMPLE = (
    "[system]\n"
    "enabled = true  # not the battery\n"
    "\n"
    "[battery]\n"
    "# Docasny provoz bez baterie: nastavte enabled = false.\n"
    "enabled = true   # keep this comment\n"
    "capacity_kwh = 14.8\n"
    "\n"
    "[boiler]\n"
    "enabled = true\n"
)


def test_set_battery_enabled_changes_only_the_battery_flag():
    new_text, previous = bs.set_battery_enabled(SAMPLE, False)
    assert previous is True
    assert "enabled = false   # keep this comment\n" in new_text
    assert new_text.count("enabled = true") == 2          # [system] and [boiler] untouched
    assert "# Docasny provoz bez baterie: nastavte enabled = false.\n" in new_text
    assert new_text.replace("enabled = false   # keep", "enabled = true   # keep") == SAMPLE


def test_set_battery_enabled_preserves_crlf_and_reads_back():
    crlf = SAMPLE.replace("\n", "\r\n")
    new_text, _ = bs.set_battery_enabled(crlf, False)
    assert "enabled = false   # keep this comment\r\n" in new_text
    assert "\n" not in new_text.replace("\r\n", "")
    assert bs.read_battery_enabled(new_text) is False
    assert bs.read_battery_enabled(crlf) is True


def test_missing_battery_enabled_raises():
    for text in ("[battery]\ncapacity_kwh = 1\n", "[system]\nenabled = true\n", ""):
        try:
            bs.set_battery_enabled(text, False)
        except ValueError:
            continue
        raise AssertionError("expected ValueError")


def _patched(tmp: Path):
    config = tmp / "config.toml"
    config.write_text(SAMPLE, encoding="utf-8")
    bs.CONFIG_PATH = config
    bs.BACKUP_DIR = tmp / "backups"
    bs.FORECAST_PATH = tmp / "missing_forecast.json"
    bs.RUNTIME_PATH = tmp / "missing_runtime.json"
    return config


def test_off_writes_config_backup_replans_then_sets_general():
    calls = []
    with tempfile.TemporaryDirectory() as raw:
        config = _patched(Path(raw))
        code = bs._switch(
            False, dry_run=False, set_inverter=True, replan=True,
            runner=lambda: calls.append("planner") or 0,
            mode_setter=lambda: calls.append("inverter") or {"before": "ECO", "after": "GENERAL", "confirmed": True},
        )
        assert code == 0
        assert calls == ["planner", "inverter"]           # re-plan first, then the inverter
        assert bs.read_battery_enabled(config.read_text(encoding="utf-8")) is False
        backups = list((Path(raw) / "backups").glob("config_battery_switch_*.toml"))
        assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == SAMPLE


def test_dry_run_changes_nothing():
    calls = []
    with tempfile.TemporaryDirectory() as raw:
        config = _patched(Path(raw))
        code = bs._switch(
            False, dry_run=True, set_inverter=True, replan=True,
            runner=lambda: calls.append("planner") or 0,
            mode_setter=lambda: calls.append("inverter") or {},
        )
        assert code == 0 and calls == []
        assert config.read_text(encoding="utf-8") == SAMPLE
        assert not (Path(raw) / "backups").exists()


def test_unconfirmed_inverter_mode_returns_2_and_planner_failure_returns_1():
    with tempfile.TemporaryDirectory() as raw:
        _patched(Path(raw))
        code = bs._switch(
            False, dry_run=False, set_inverter=True, replan=True, runner=lambda: 0,
            mode_setter=lambda: {"before": "ECO", "after": "ECO", "confirmed": False},
        )
        assert code == 2
    with tempfile.TemporaryDirectory() as raw:
        _patched(Path(raw))
        calls = []
        code = bs._switch(
            False, dry_run=False, set_inverter=True, replan=True, runner=lambda: 4,
            mode_setter=lambda: calls.append("inverter") or {"before": "ECO", "after": "GENERAL", "confirmed": True},
        )
        assert code == 1 and calls == ["inverter"]          # inverter still gets the safe mode


def test_inverter_error_is_reported_without_crash():
    def boom():
        raise RuntimeError("no connection")

    with tempfile.TemporaryDirectory() as raw:
        _patched(Path(raw))
        assert bs._switch(False, dry_run=False, set_inverter=True, replan=False, runner=lambda: 0, mode_setter=boom) == 2


def test_on_re_enables_and_never_touches_the_inverter():
    calls = []
    with tempfile.TemporaryDirectory() as raw:
        config = _patched(Path(raw))
        config.write_text(SAMPLE.replace("[battery]\n# Docasny provoz bez baterie: nastavte enabled = false.\nenabled = true",
                                         "[battery]\n# Docasny provoz bez baterie: nastavte enabled = false.\nenabled = false"),
                          encoding="utf-8")
        code = bs._switch(
            True, dry_run=False, set_inverter=False, replan=True,
            runner=lambda: calls.append("planner") or 0,
            mode_setter=lambda: calls.append("inverter") or {},
        )
        assert code == 0 and calls == ["planner"]
        assert bs.read_battery_enabled(config.read_text(encoding="utf-8")) is True


def test_already_in_requested_state_is_not_rewritten():
    with tempfile.TemporaryDirectory() as raw:
        config = _patched(Path(raw))
        before = os.stat(config).st_mtime_ns
        code = bs._switch(True, dry_run=False, set_inverter=False, replan=False)
        assert code == 0
        assert os.stat(config).st_mtime_ns == before
        assert not (Path(raw) / "backups").exists()
