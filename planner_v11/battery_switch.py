#!/usr/bin/env python3
"""Hands-off switch for the battery (planner_v11).

VERSION = "1.0"

Changelog:
- v1.0 (2026-12-13): `status`, `off`, `on`. Used after the BMS replacement to leave the
  inverter in its default (GENERAL) operation mode for a few days while the planner and
  the executor keep running (boiler, EV, alerts).

What `off` does:
  1. Sets `enabled = false` in the `[battery]` section of config.toml (backup first). The
     planner then plans without any battery (capacity 0, no SoC needed) and the executor
     writes no ECO plan and sends no SoC alerts, exactly like in the months without a battery.
  2. Runs the planner once, so the forecast carries the new config hash. Without it the
     executor would stay in fail-safe (boiler off) until the next hourly planner run.
  3. Sets the inverter operation mode back to GENERAL and reads it back. The four ECO
     groups stay stored in the inverter but are not used in GENERAL.

`on` flips the flag back and re-plans; the executor writes the ECO plan within 5 minutes
(it needs a valid forecast and a readable battery SoC). `status` is read-only.

Usage:
  battery_switch.py status
  battery_switch.py off [--dry-run] [--no-inverter] [--no-replan]
  battery_switch.py on  [--dry-run] [--no-replan]
Exit codes: 0 ok, 1 planner run failed, 2 inverter mode not confirmed, 3 config error.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Callable

VERSION = "1.0"

PLANNER_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PLANNER_DIR / "config.toml"
PLANNER_SCRIPT = PLANNER_DIR / "planner.py"
PLANNER_LOG = PLANNER_DIR.parent / "logs" / "planner_v11.log"
BACKUP_DIR = PLANNER_DIR.parent / "backups"
FORECAST_PATH = PLANNER_DIR / "state" / "forecast_48h.json"
RUNTIME_PATH = PLANNER_DIR / "state" / "runtime_state.json"
REPLAN_TIMEOUT_SECONDS = 300

_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_ENABLED_RE = re.compile(r"^(\s*enabled\s*=\s*)(true|false)(\s*(?:#.*)?)$")


def _battery_enabled_line(lines: list[str]) -> int:
    """Index of the `enabled = ...` line inside the [battery] section."""
    in_battery = False
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        section = _SECTION_RE.match(body)
        if section:
            in_battery = section.group(1).strip() == "battery"
        elif in_battery and _ENABLED_RE.match(body):
            return index
    raise ValueError("`enabled` was not found in the [battery] section of config.toml")


def read_battery_enabled(text: str) -> bool:
    lines = text.splitlines(keepends=True)
    match = _ENABLED_RE.match(lines[_battery_enabled_line(lines)].rstrip("\r\n"))
    return match.group(2) == "true"


def set_battery_enabled(text: str, value: bool) -> tuple[str, bool]:
    """Return (new_text, previous_value). Only `enabled` in [battery] is touched."""
    lines = text.splitlines(keepends=True)
    index = _battery_enabled_line(lines)
    body = lines[index].rstrip("\r\n")
    ending = lines[index][len(body):]
    match = _ENABLED_RE.match(body)
    previous = match.group(2) == "true"
    lines[index] = f"{match.group(1)}{'true' if value else 'false'}{match.group(3)}{ending}"
    return "".join(lines), previous


def write_config_atomic(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def backup_config(path: Path, backup_dir: Path | None = None) -> Path:
    backup_dir = backup_dir or BACKUP_DIR  # resolved at call time (tests patch it)
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"config_battery_switch_{datetime.now():%Y%m%d_%H%M%S}.toml"
    shutil.copy2(path, target)
    return target



def read_operation_mode() -> str:
    """Read-only: current operation mode of the inverter, e.g. 'GENERAL' or 'ECO'."""
    from lib import inverter_client  # noqa: PLC0415

    async def _read() -> str:
        inverter = await inverter_client.connect()
        mode = await inverter.get_operation_mode()
        return getattr(mode, "name", repr(mode))

    return asyncio.run(_read())


def set_general_mode() -> dict:
    """Set the inverter to GENERAL and read it back. Does not touch the ECO groups."""
    from lib import inverter_client  # noqa: PLC0415

    async def _set() -> dict:
        if inverter_client.GOODWE_LIB_DIR not in sys.path:
            sys.path.insert(0, inverter_client.GOODWE_LIB_DIR)
        import goodwe  # noqa: PLC0415

        inverter = await inverter_client.connect()
        before = await inverter.get_operation_mode()
        await inverter.set_operation_mode(goodwe.OperationMode.GENERAL)
        after = await inverter.get_operation_mode()
        return {
            "before": getattr(before, "name", repr(before)),
            "after": getattr(after, "name", repr(after)),
            "confirmed": after == goodwe.OperationMode.GENERAL,
        }

    return asyncio.run(_set())


def run_planner(timeout_seconds: int = REPLAN_TIMEOUT_SECONDS) -> int:
    """Run planner.py once (it appends its own log lines, like the cron job)."""
    PLANNER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(PLANNER_LOG, "a", encoding="utf-8") as log_file:
        try:
            result = subprocess.run(
                [sys.executable, str(PLANNER_SCRIPT), "--verbose"],
                cwd=str(PLANNER_DIR),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds,
                check=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        except subprocess.TimeoutExpired:
            return 124
    return result.returncode



def _forecast_summary() -> str:
    try:
        doc = json.loads(FORECAST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "forecast: unreadable"
    solver = doc.get("solver", {}) if isinstance(doc.get("solver"), dict) else {}
    return (
        f"forecast generated_at={doc.get('generated_at')} solver={solver.get('status')} "
        f"battery_mode={doc.get('battery_mode')}"
    )


def cmd_status() -> int:
    text = CONFIG_PATH.read_text(encoding="utf-8")
    print(f"battery.enabled in config.toml: {read_battery_enabled(text)}")
    print(_forecast_summary())
    try:
        runtime = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
        battery = runtime.get("battery_decision", {}) if isinstance(runtime.get("battery_decision"), dict) else {}
        print(f"executor battery status: {battery.get('status')} (runtime ts {runtime.get('ts')})")
    except (OSError, ValueError):
        print("executor runtime state: unreadable")
    try:
        print(f"inverter operation mode: {read_operation_mode()}")
    except Exception as exc:  # noqa: BLE001 - read-only diagnostics must not crash
        print(f"inverter operation mode: unavailable ({type(exc).__name__})")
    return 0



def _switch(
    target_enabled: bool,
    *,
    dry_run: bool,
    set_inverter: bool,
    replan: bool,
    runner: Callable[[], int] = run_planner,
    mode_setter: Callable[[], dict] = set_general_mode,
) -> int:
    text = CONFIG_PATH.read_text(encoding="utf-8")
    try:
        new_text, previous = set_battery_enabled(text, target_enabled)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3
    print(f"battery.enabled: {previous} -> {target_enabled}")
    if dry_run:
        print("dry-run: nothing written, planner not run, inverter not touched")
        return 0

    if previous != target_enabled:
        backup = backup_config(CONFIG_PATH)
        write_config_atomic(CONFIG_PATH, new_text)
        print(f"config updated, backup: {backup}")
    else:
        print("config already has the requested value; not rewritten")

    exit_code = 0
    if replan:
        returncode = runner()
        print(f"planner run exit code: {returncode}")
        print(_forecast_summary())
        if returncode != 0:
            exit_code = 1
    else:
        print("planner not run; the executor stays in fail-safe until the next planner run")

    if not target_enabled and set_inverter:
        try:
            info = mode_setter()
        except Exception as exc:  # noqa: BLE001
            print(f"inverter mode not changed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        print(f"inverter operation mode: {info['before']} -> {info['after']} (confirmed={info['confirmed']})")
        if not info["confirmed"]:
            return 2
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hands-off switch for the battery (planner_v11)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="read-only overview")
    off = sub.add_parser("off", help="plan without battery and leave the inverter in GENERAL")
    off.add_argument("--dry-run", action="store_true", help="show the change only")
    off.add_argument("--no-inverter", action="store_true", help="do not set the inverter mode")
    off.add_argument("--no-replan", action="store_true", help="do not run the planner")
    on = sub.add_parser("on", help="plan with the battery again (executor writes ECO within 5 minutes)")
    on.add_argument("--dry-run", action="store_true", help="show the change only")
    on.add_argument("--no-replan", action="store_true", help="do not run the planner")
    args = parser.parse_args(argv)

    print(f"battery_switch.py v{VERSION}")
    if args.command == "status":
        return cmd_status()
    if args.command == "off":
        return _switch(False, dry_run=args.dry_run, set_inverter=not args.no_inverter, replan=not args.no_replan)
    return _switch(True, dry_run=args.dry_run, set_inverter=False, replan=not args.no_replan)


if __name__ == "__main__":
    sys.path.insert(0, str(PLANNER_DIR))
    sys.exit(main())
