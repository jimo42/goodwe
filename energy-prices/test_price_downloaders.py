"""Hermetic tests for the OTE / ENTSO-E price downloaders (DST-safe, no network).

Run: python3 test_price_downloaders.py
"""
import importlib.util
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import price_common  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


entsoe = _load("get_entsoe", "getPricesFromENTSOE.py")
ote = _load("get_ote", "getPricesFromOTE.py")


def test_day_window_uses_real_local_day_not_fixed_offset():
    summer = price_common.day_window(date(2026, 7, 1))
    winter = price_common.day_window(date(2026, 12, 14))
    assert summer[0].strftime("%Y%m%d%H%M") == "202606302200"
    assert winter[0].strftime("%Y%m%d%H%M") == "202612132300"
    assert winter[1].strftime("%Y%m%d%H%M") == "202612142300"


def test_expected_slots_for_normal_and_dst_days():
    assert price_common.expected_slots(date(2026, 12, 14)) == 96
    assert price_common.expected_slots(date(2026, 3, 29)) == 92
    assert price_common.expected_slots(date(2026, 10, 25)) == 100
    assert price_common.expected_slots(date(2027, 3, 28)) == 92
    assert price_common.expected_slots(date(2027, 10, 31)) == 100


def test_slot_labels_skip_and_repeat_the_changed_hour():
    spring = price_common.slot_labels(date(2026, 3, 29))
    assert len(spring) == 92 and "02:00" not in spring and spring[8] == "03:00"
    autumn = price_common.slot_labels(date(2026, 10, 25))
    assert len(autumn) == 100
    assert autumn[8:12] == ["02:00", "02:15", "02:30", "02:45"]
    assert autumn[12:16] == ["02:00", "02:15", "02:30", "02:45"]


def test_render_csv_rejects_missing_or_extra_positions():
    day = date(2026, 3, 29)
    full = {pos: "1,00" for pos in range(1, 93)}
    assert len(price_common.render_csv(day, full)) == 92
    broken = dict(full)
    del broken[10]
    for bad in (broken, {**full, 93: "1,00"}):
        try:
            price_common.render_csv(day, bad)
        except ValueError:
            continue
        raise AssertionError("expected ValueError")


def _xml(series):
    parts = []
    for agreement, points in series:
        pts = "".join(
            f"<Point><position>{p}</position><price.amount>{v}</price.amount></Point>" for p, v in points
        )
        parts.append(
            f"<TimeSeries><contract_MarketAgreement.type>{agreement}</contract_MarketAgreement.type>"
            f"<Period><resolution>PT15M</resolution>{pts}</Period></TimeSeries>"
        )
    return ("<Publication_MarketDocument>" + "".join(parts) + "</Publication_MarketDocument>").encode()


def test_entsoe_ignores_intraday_series_and_carries_forward_omitted_points():
    day_ahead = [(1, "10.00"), (3, "12.50"), (4, "12.50")]
    intraday = [(1, "999.00"), (2, "999.00"), (3, "999.00"), (4, "999.00")]
    prices = entsoe.parse_prices(_xml([("A01", day_ahead), ("A07", intraday)]), 4)
    assert prices == {1: "10,00", 2: "10,00", 3: "12,50", 4: "12,50"}


def test_entsoe_acknowledgement_and_empty_responses_raise():
    ack = b"<Acknowledgement_MarketDocument><Reason><code>999</code><text>No data</text></Reason></Acknowledgement_MarketDocument>"
    for payload in (ack, _xml([("A07", [(1, "1.0")])])):
        try:
            entsoe.parse_prices(payload, 4)
        except ValueError:
            continue
        raise AssertionError("expected ValueError")


def test_ote_accepts_92_and_100_slot_days(monkeypatch=None):
    class Resp:
        def __init__(self, n):
            self.n = n

        def raise_for_status(self):
            return None

        def json(self):
            points = [{"x": str(i), "y": 100 + i} for i in range(1, self.n + 1)]
            return {"data": {"dataLine": [{"title": "15min cena", "tooltip": "", "useY2": False, "point": points}]}}

    original = ote.requests.get
    try:
        for day, n in (("2026-03-29", 92), ("2026-10-25", 100), ("2026-12-14", 96)):
            ote.requests.get = lambda *a, n=n, **k: Resp(n)
            lines = ote.fetch_ote_prices(day)
            assert len(lines) == n
        ote.requests.get = lambda *a, **k: Resp(96)
        try:
            ote.fetch_ote_prices("2026-03-29")
        except ValueError:
            pass
        else:
            raise AssertionError("96 slots must be rejected on a 92-slot day")
    finally:
        ote.requests.get = original


def test_redact_hides_token_in_messages():
    msg = "401 for url: https://x/api?securityToken=abc123&documentType=A44"
    cleaned = price_common.redact(msg, "abc123")
    assert "abc123" not in cleaned and "securityToken=***" in cleaned


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print("OK", fn.__name__)
    print(f"{len(tests)}/{len(tests)} passed")
