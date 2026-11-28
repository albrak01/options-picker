import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.models import Bar
from app.zones import ZonesStack, run_indicator

ET = ZoneInfo("America/New_York")

# (o, h, l, c) — prd=2. Pivot high 15 at idx2 confirmed on idx4; origin low 10 at idx5;
# two strong bulls at idx6-7 and a close above 15 on idx7 -> demand_break (target 20, stop 10).
# idx9 dips into the zone (top 12) and closes above its bottom -> demand_retest.
# idx10 closes below the zone bottom -> zone removed.
RAW = [
    (10, 11, 9, 10), (10, 12, 9.5, 11), (11, 15, 10.5, 14), (14, 14.5, 12, 12.5), (12.5, 13, 11, 11.5),
    (11.5, 12, 10, 10.5), (10.5, 12.5, 10.4, 12.3), (12.3, 15.6, 12.2, 15.4), (15.4, 15.8, 15.0, 15.5),
    (15.5, 15.6, 11.8, 12.6), (12.6, 12.7, 9.5, 9.6),
]


def bars_from(raw, start=None, step_min=15):
    start = start or datetime(2026, 10, 29, 9, 30, tzinfo=ET)
    out = []
    for i, (o, h, l, c) in enumerate(raw):
        t = int((start + timedelta(minutes=step_min * i)).timestamp() * 1000)
        out.append(Bar(t=t, o=o, h=h, l=l, c=c, v=1000))
    return out


def test_demand_break_retest_and_removal():
    bars = bars_from(RAW)
    st = ZonesStack(prd=2)
    sigs = []
    for b in bars:
        sigs.extend(st.update(b))
    kinds = [(s.kind, s.bar_index) for s in sigs]
    # idx10 is also a momentum close below the pivot low 10 -> a supply zone, exactly as the Pine logic does
    assert kinds == [("demand_break", 7), ("demand_retest", 9), ("supply_break", 10)]
    brk, rt = sigs[:2]
    assert brk.direction == "call" and brk.target == 20 and brk.stop == 10 and brk.close == 15.4
    assert rt.target == 20 and rt.stop == 10
    assert st.demand == []            # removed on idx10 close below the bottom
    assert st.last_ph == 15.8         # new pivot high confirmed on idx10


def test_supply_is_exact_mirror():
    inv = [(30 - o, 30 - l, 30 - h, 30 - c) for (o, h, l, c) in RAW]
    sigs = run_indicator(bars_from(inv), prd=2)
    kinds = [(s.kind, s.bar_index) for s in sigs]
    assert kinds == [("supply_break", 7), ("supply_retest", 9), ("demand_break", 10)]
    brk = sigs[0]
    assert brk.direction == "put" and brk.target == 10 and brk.stop == 20


def test_no_break_without_momentum_pair():
    raw = list(RAW)
    raw[6] = (10.5, 12.5, 10.4, 10.9)   # weak candle -> no two_strong_bulls before the break bar
    sigs = run_indicator(bars_from(raw), prd=2)
    assert all(s.kind != "demand_break" for s in sigs)


def test_retest_not_on_creation_bar_and_only_once():
    raw = list(RAW[:10])
    raw.append((12.6, 12.8, 11.9, 12.4))   # second dip into the zone -> no second retest
    sigs = run_indicator(bars_from(raw), prd=2)
    assert [s.kind for s in sigs].count("demand_retest") == 1


def test_pivot_tie_picks_earlier_bar():
    # two equal highs: the first is the pivot (right-side tie allowed), the second is not (left-side tie)
    st = ZonesStack(prd=1)
    seen = []
    for b in bars_from([(1, 4, 0, 1), (1, 5, 0, 1), (1, 5, 0, 1), (1, 4, 0, 1)]):
        st.update(b)
        seen.append(st._pivot_high(len(st.bars) - 1))
    assert seen == [None, None, 5, None] and st.last_ph == 5


def test_equal_high_retest_still_breaks_like_tradingview():
    raw = [(9.0, 9.2, 8.9, 9.1), (9.1, 9.5, 9.0, 9.4), (9.4, 10.0, 9.3, 9.8), (9.8, 10.0, 9.5, 9.6), (9.6, 9.7, 9.2, 9.3),
           (9.3, 9.6, 9.1, 9.5), (9.5, 9.9, 9.4, 9.85), (9.85, 10.4, 9.8, 10.35)]
    sigs = run_indicator(bars_from(raw), prd=2)
    assert [(s.kind, s.bar_index, round(s.target, 2), s.stop) for s in sigs] == [("demand_break", 7, 10.9, 9.1)]


# ------------------------------------------------------------- scanner
def test_completed_bars_drops_partial_and_extended_hours():
    from app.scanner import completed_bars

    start = datetime(2026, 10, 29, 9, 0, tzinfo=ET)       # first two bars are pre-market
    bars = bars_from([(1, 2, 0, 1)] * 6, start=start)
    now_ms = bars[-1].t + 5 * 60_000                        # last 15-min bar still in progress
    done = completed_bars(bars, 15, now_ms, rth_only=False)
    assert len(done) == 5
    # grace period: the bar that closed 5s ago is not complete yet with a 10s grace
    assert len(completed_bars(bars, 15, bars[-1].t + 5_000, rth_only=False, grace_ms=10_000)) == 4
    rth = completed_bars(bars, 15, now_ms, rth_only=True)
    assert len(rth) == 3 and all(datetime.fromtimestamp(b.t / 1000, tz=ET).hour >= 9 for b in rth)


class FakeClient:
    last_truncated = False

    def __init__(self, bars):
        self.bars = bars

    async def get_bars(self, ticker, multiplier, timespan, start_ms, end_ms):
        return [b for b in self.bars if start_ms <= b.t <= end_ms]

    async def market_status(self):
        return "open"


def test_scanner_sends_each_signal_once(tmp_path):
    from app.config import Settings
    from app.scanner import Scanner

    bars = bars_from(RAW[:8])                                # ends on the break bar (idx7)
    now_ms = bars[-1].t + 15 * 60_000 + 11_000              # break bar completed and past the 10s grace
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "s.sqlite3"), WATCHLIST="NVDA", SCAN_TIMEFRAME_MIN=15,
                        PIVOT_PERIOD=2, SCAN_RTH_ONLY=True, MASSIVE_API_KEY="x")
    calls, sent = [], []

    async def select_fn(ticker, direction, hold, **kw):
        calls.append((ticker, direction, hold, kw))
        from app.massive_client import FixtureClient
        from app import selector
        from app.models import SelectorParams
        from datetime import date
        return asyncio.get_event_loop().run_until_complete if False else await selector.select(
            FixtureClient("tests/fixtures"), "NVDA", direction, SelectorParams(hold_days=hold), as_of=date(2026, 10, 29), now_ns=1793312464594625015, signal=kw.get("signal"))

    async def send_fn(text):
        sent.append(text)

    sc = Scanner(settings, FakeClient(bars), select_fn, send_fn)
    assert asyncio.run(sc.scan_once(now_ms)) == 1
    assert calls[0][:3] == ("NVDA", "call", 5) and calls[0][3]["target_price"] == 20 and calls[0][3]["stop_underlying"] == 10
    assert "الماسح الداخلي" in sent[0] and "تكوّن منطقة طلب" in sent[0]
    assert asyncio.run(sc.scan_once(now_ms)) == 0             # same bar -> nothing new
    # incremental: feed the next bars (retest on idx9) through the same live state
    sc.client.bars = bars_from(RAW[:10])
    now2 = sc.client.bars[-1].t + 15 * 60_000 + 11_000
    assert asyncio.run(sc.scan_once(now2)) == 1 and "إعادة اختبار منطقة طلب" in sent[-1]
    # a fresh scanner (restart) replays history: the old signals are stale and must NOT be re-sent
    sc2 = Scanner(settings, FakeClient(bars_from(RAW[:10])), select_fn, send_fn)
    assert asyncio.run(sc2.scan_once(now2 + 6 * 3600_000)) == 0
    # manual /scan TICKER returns the last bar's signals even though they were sent
    sigs = asyncio.run(sc2.scan_ticker("NVDA", now2 + 6 * 3600_000, force_last=True))
    assert [x.kind for x in sigs] == ["demand_retest"]
    # watchlist / timeframe persistence + validation
    sc.set_watchlist(["nvda", "AMD", "AMD"]); assert sc.watchlist == ["NVDA", "AMD"]
    sc.set_timeframe(5); assert Scanner(settings, FakeClient(bars), select_fn, send_fn).timeframe_min == 5
    import pytest
    with pytest.raises(ValueError):
        sc.set_timeframe(7)


def test_aligned_start_is_session_open():
    from app.scanner import aligned_start_ms

    # 21:11 ET on a weekday -> 09:30 ET the same day
    t = int(datetime(2026, 10, 29, 21, 11, tzinfo=ET).timestamp() * 1000)
    a = datetime.fromtimestamp(aligned_start_ms(t) / 1000, tz=ET)
    assert (a.hour, a.minute, a.day) == (9, 30, 29)
    # 03:00 ET -> 09:30 ET the previous day
    t = int(datetime(2026, 10, 29, 3, 0, tzinfo=ET).timestamp() * 1000)
    a = datetime.fromtimestamp(aligned_start_ms(t) / 1000, tz=ET)
    assert (a.hour, a.minute, a.day) == (9, 30, 28)
