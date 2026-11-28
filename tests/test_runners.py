import asyncio
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.models import Bar
from app.runners import RunnerScanner, prefilter

ET = ZoneInfo("America/New_York")


def snap_row(ticker="AZTR", price=1.53, pc=0.71, vol=148e6, pvol=80e3, high=1.6, vw=1.4):
    return {"ticker": ticker, "day": {"o": 1.04, "h": high, "l": 0.9, "c": price, "v": vol, "vw": vw},
            "prevDay": {"c": pc, "v": pvol}, "lastTrade": {"p": price}, "min": {"c": price, "av": vol}}


def test_prefilter_matches_the_studied_runners_and_rejects_noise():
    s = Settings(MASSIVE_API_KEY="x")
    c = prefilter(snap_row(), s)
    assert c and c["ticker"] == "AZTR" and c["change_pct"] == pytest.approx(115.5, abs=0.1)
    assert prefilter(snap_row(price=0.6), s) is None                      # below the 0.70 floor
    assert prefilter(snap_row(price=31.0, pc=20.0, high=32.0, vw=30.0), s) is None   # above the 30$ cap
    assert prefilter(snap_row(price=0.78, high=2.13), s) is None           # collapsed far from the high
    assert prefilter(snap_row(pc=1.45), s) is None                          # +5% only
    assert prefilter(snap_row(vol=200e3, pvol=80e3), s) is None            # volume only 2.5x yesterday
    assert prefilter(snap_row(vol=600e3, vw=1.4), s) is None               # dollar volume < $1M
    assert prefilter(snap_row(ticker="ABC.U"), s) is None                  # unit/preferred-style symbol
    assert prefilter({"ticker": "X"}, s) is None
    # stale extended-hours print with no session volume / no yesterday volume is not a candidate
    r = snap_row(); r["day"]["v"] = 0; r["min"]["av"] = 1.5e6
    assert prefilter(r, s) is None
    r = snap_row(); r["prevDay"].pop("v")
    assert prefilter(r, s) is None


RAW = [(1.0, 1.05, 0.98, 1.02), (1.02, 1.1, 1.0, 1.08), (1.08, 1.3, 1.05, 1.25), (1.25, 1.27, 1.15, 1.18), (1.18, 1.2, 1.1, 1.12),
       (1.12, 1.14, 1.05, 1.08), (1.08, 1.2, 1.07, 1.19), (1.19, 1.45, 1.18, 1.44), (1.44, 1.55, 1.4, 1.53)]


def bars_from(raw, step_min, start=None):
    start = start or datetime(2026, 10, 26, 9, 30, tzinfo=ET)
    return [Bar(t=int((start + timedelta(minutes=step_min * i)).timestamp() * 1000), o=o, h=h, l=l, c=c, v=10000) for i, (o, h, l, c) in enumerate(raw)]


class FakeClient:
    def __init__(self, rows, daily=None, bars=None, news=None, fl=None, details=None):
        self.rows, self.daily, self.bars, self.news, self.fl, self.details = rows, daily or [], bars or {}, news or [], fl, details
        self.status = "open"

    async def get_full_snapshot(self, include_otc=False):
        return self.rows

    async def get_daily_bars(self, ticker, days=40):
        return self.daily

    async def get_bars(self, ticker, multiplier, timespan, start_ms, end_ms):
        return [b for b in self.bars.get(multiplier, []) if b.t <= end_ms]

    async def get_news(self, ticker, since_utc, limit=5):
        return self.news

    async def get_float(self, ticker):
        return self.fl

    async def get_ticker_details(self, ticker):
        return self.details

    async def get_ratios(self, ticker):
        return {"market_cap": 20e6, "enterprise_value": 22e6}

    async def market_status(self):
        return self.status

    async def market_session(self):
        return {"open": "open", "extended-hours": "extended", "closed": "closed"}.get(self.status, "unknown")


def daily(n=12, vol=80e3):
    start = datetime(2026, 10, 1, tzinfo=ET)
    return [Bar(t=int((start + timedelta(days=i)).timestamp() * 1000), o=0.7, h=0.75, l=0.65, c=0.71, v=vol) for i in range(n)]


def test_runner_alert_with_plan_news_and_reentry(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2)
    sent = []

    async def send(t):
        sent.append(t)

    bars = {5: bars_from(RAW, 5), 15: bars_from(RAW, 15), 2: bars_from(RAW, 2), 3: bars_from(RAW, 3)}
    client = FakeClient([snap_row()], daily=daily(), bars=bars, news=[{"publisher": {"name": "GlobeNewswire"}, "title": "Aztronics wins contract"}],
                        fl={"ticker": "AZTR", "free_float": 4_900_000}, details={"name": "Aztronics Inc", "type": "CS", "sic_code": "3674", "sic_description": "SEMICONDUCTORS"})
    rs = RunnerScanner(settings, client, send)
    now_ms = bars[5][-1].t + 5 * 60_000
    assert asyncio.run(rs.scan_once(now_ms)) == 1
    a = rs.list_alerts()[0]
    assert a["ticker"] == "AZTR" and a["kind"] == "breakout" and a["rvol10"] == pytest.approx(148e6 / 80e3)
    assert a["entry"] and a["tp"] and a["stop"] and "Aztronics wins contract" in a["news"]
    msg = sent[0]
    assert "سهم متفجر | AZTR" in msg and "1850× متوسط 10 أيام" in msg and "التعويم 4.9M" in msg and "الدخول المقترح" in msg
    assert "الفحص الشرعي للنشاط" in msg and a["sharia_status"] == "compliant"
    # same stock is not alerted twice in a day
    assert asyncio.run(rs.scan_once(now_ms)) == 0
    assert "AZTR" in rs.state()["hot"]
    # a later 5m demand retest on the hot stock -> one re-entry message
    extra = RAW + [(1.53, 1.56, 1.5, 1.54), (1.54, 1.55, 1.12, 1.2)]   # dips into the 1.05-1.14 zone and holds
    client.bars[5] = bars_from(extra, 5)
    assert asyncio.run(rs.scan_once(client.bars[5][-1].t + 5 * 60_000)) == 1
    assert "دخول ثانٍ محتمل | AZTR" in sent[-1]


def test_runner_rejections(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2)
    sent = []

    async def send(t):
        sent.append(t)

    # float too large
    rs = RunnerScanner(settings, FakeClient([snap_row()], daily=daily(), fl={"free_float": 90_000_000}, details={"type": "CS"}), send)
    assert asyncio.run(rs.scan_once(1793300000000)) == 0 and rs.stats["rejected"] == 1
    # not a stock (warrant); foreign ordinary shares (OS) ARE accepted
    rs2 = RunnerScanner(settings, FakeClient([snap_row()], daily=daily(), fl=None, details={"type": "WARRANT"}), send)
    assert asyncio.run(rs2.scan_once(1793300000000)) == 0
    sent_os = []

    async def send_os(t):
        sent_os.append(t)

    rs2b = RunnerScanner(Settings(TRACKER_DB_PATH=str(tmp_path / "os.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2),
                         FakeClient([snap_row()], daily=daily(), fl=None, details={"type": "OS", "sic_code": "3674"}), send_os)
    assert asyncio.run(rs2b.scan_once(1793300000000)) == 1 and len(sent_os) == 1
    # prohibited activity (bank) is rejected in lenient mode, doubtful passes lenient but not strict
    rs4 = RunnerScanner(settings, FakeClient([snap_row()], daily=daily(), fl=None, details={"type": "CS", "sic_code": "6022", "sic_description": "STATE COMMERCIAL BANKS"}), send)
    assert asyncio.run(rs4.scan_once(1793300000000)) == 0
    rs5 = RunnerScanner(settings, FakeClient([snap_row()], daily=daily(), fl=None, bars={}, details={"type": "CS", "sic_code": "7011", "sic_description": "HOTELS"}), send)
    rs5.set_sharia_mode("strict")
    assert asyncio.run(rs5.scan_once(1793300000000)) == 0
    # relative volume vs 10-day average too low
    rs3 = RunnerScanner(settings, FakeClient([snap_row()], daily=daily(vol=60e6), fl=None, details={"type": "CS"}), send)
    assert asyncio.run(rs3.scan_once(1793300000000)) == 0
    assert sent == []


def test_runner_settings_persist(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x")

    async def send(t):
        pass

    rs = RunnerScanner(settings, FakeClient([]), send)
    rs.set_max_float(10e6); rs.set_min_change_pct(25); rs.set_price_max(10); rs.set_price_min(1.0); rs.set_sharia_mode("strict"); rs.set_enabled(False)
    rs2 = RunnerScanner(settings, FakeClient([]), send)
    assert (rs2.max_float, rs2.min_change_pct, rs2.price_max, rs2.price_min, rs2.sharia_mode, rs2.enabled) == (10e6, 25, 10, 1.0, "strict", False)
    with pytest.raises(ValueError):
        rs2.set_price_min(50)
    with pytest.raises(ValueError):
        rs2.set_min_change_pct(0)


def test_send_first_then_journal_and_retry_on_send_failure(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2)
    calls = {"n": 0}

    async def flaky_send(t):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("telegram timeout")

    client = FakeClient([snap_row()], daily=daily(), fl=None, details={"type": "CS", "sic_code": "3674"})
    rs = RunnerScanner(settings, client, flaky_send)
    assert asyncio.run(rs.scan_once(1793300000000)) == 0 and rs.list_alerts() == [] and "telegram" in rs.last_error
    assert asyncio.run(rs.scan_once(1793300000000)) == 1 and len(rs.list_alerts()) == 1 and rs.last_error is None
    assert calls["n"] == 2


def test_concurrent_scans_do_not_duplicate(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2)
    sent = []

    class SlowClient(FakeClient):
        async def get_ticker_details(self, ticker):
            await asyncio.sleep(0.02)
            return self.details

    async def send(t):
        sent.append(t)

    rs = RunnerScanner(settings, SlowClient([snap_row()], daily=daily(), fl=None, details={"type": "CS", "sic_code": "3674"}), send)

    async def go():
        return await asyncio.gather(rs.scan_once(1793300000000), rs.scan_once(1793300000000))

    assert sorted(asyncio.run(go())) == [0, 1] and len(sent) == 1 and len(rs.list_alerts()) == 1


def test_hot_list_rebuilt_after_restart_and_rejections_remembered(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2)
    sent = []

    async def send(t):
        sent.append(t)

    bars = {5: bars_from(RAW, 5)}
    client = FakeClient([snap_row()], daily=daily(), bars=bars, fl=None, details={"type": "CS", "sic_code": "3674"})
    rs = RunnerScanner(settings, client, send)
    now = bars[5][-1].t + 5 * 60_000
    assert asyncio.run(rs.scan_once(now)) == 1
    # a second instance on the same DB (redeploy) rebuilds the hot list from the journal...
    rs2 = RunnerScanner(settings, client, send)
    assert asyncio.run(rs2.scan_once(now)) == 0 and "AZTR" in rs2.state()["hot"]
    # ...and still sends the re-entry that happens after the restart
    client.bars[5] = bars_from(RAW + [(1.53, 1.56, 1.5, 1.54), (1.54, 1.55, 1.12, 1.2)], 5)
    assert asyncio.run(rs2.scan_once(client.bars[5][-1].t + 5 * 60_000)) == 1 and "دخول ثانٍ" in sent[-1]
    # rejected tickers are not re-evaluated for the rest of the day
    client2 = FakeClient([snap_row(ticker="BIGF")], daily=daily(), fl={"free_float": 90e6}, details={"type": "CS", "sic_code": "3674"})
    rs3 = RunnerScanner(Settings(TRACKER_DB_PATH=str(tmp_path / "r3.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2), client2, send)
    assert asyncio.run(rs3.scan_once(now)) == 0 and rs3.stats["rejected"] == 1
    assert asyncio.run(rs3.scan_once(now)) == 0 and rs3.stats["rejected"] == 1   # not evaluated again


def test_setters_reject_nan_and_inconsistent_ranges(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x")

    async def send(t):
        pass

    rs = RunnerScanner(settings, FakeClient([]), send)
    for bad in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            rs.set_max_float(bad)
    with pytest.raises(ValueError):
        rs.set_price_range(5, 3)
    assert (rs.price_min, rs.price_max) == (0.7, 30.0)   # nothing was half-applied
    rs.set_price_range(1, 50)
    assert (rs.price_min, rs.price_max) == (1.0, 50.0)


def test_candidates_list_shows_every_match_with_its_verdict(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2, RUNNER_MAX_ALERTS_PER_DAY=2)
    sent = []

    async def send(t):
        sent.append(t)

    class PerTickerClient(FakeClient):
        async def get_float(self, ticker):
            return {"free_float": 90e6} if ticker == "BIGF" else None

    rows = [snap_row(ticker="AZTR"), snap_row(ticker="BIGF", vol=120e6), snap_row(ticker="LATE", vol=100e6),
            snap_row(ticker="LAST", vol=90e6), snap_row(ticker="NOPE", pc=1.5)]
    rs = RunnerScanner(settings, PerTickerClient(rows, daily=daily(), fl=None, details={"type": "CS", "sic_code": "3674"}), send)
    assert rs.candidates == [] and rs.state()["candidates_at"] is None
    assert asyncio.run(rs.scan_once(1793300000000)) == 2 and len(sent) == 2
    by = {c["ticker"]: c for c in rs.candidates}
    assert set(by) == {"AZTR", "BIGF", "LATE", "LAST"}              # NOPE (+2%) never passes the pre-filter
    assert by["AZTR"]["status"] == "alerted" and by["LATE"]["status"] == "alerted"
    assert by["BIGF"]["status"] == "rejected" and "التعويم" in by["BIGF"]["why"]
    assert by["LAST"]["status"] == "pending" and "الحد اليومي" in by["LAST"]["why"]
    st = rs.state()
    assert st["candidates_at"] and st["max_alerts_per_day"] == 2 and st["extended_hours"] is True and st["session"] == "unknown"
    assert [c["ticker"] for c in rs.candidates] == ["AZTR", "BIGF", "LATE", "LAST"]   # sorted by dollar volume


def test_session_gating_and_extended_hours_setting(tmp_path):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "r.sqlite3"), MASSIVE_API_KEY="x")

    async def send(t):
        pass

    rs = RunnerScanner(settings, FakeClient([]), send)
    assert rs._should_scan("open") and rs._should_scan("extended") and not rs._should_scan("closed") and not rs._should_scan("unknown")
    rs.set_extended_hours(False)
    assert rs._should_scan("open") and not rs._should_scan("extended")
    rs.set_enabled(False)
    assert not rs._should_scan("open")
    rs2 = RunnerScanner(settings, FakeClient([]), send)
    assert rs2.extended_hours is False and rs2.enabled is False
