import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.flow import FlowEngine, Trade, classify_opening, classify_side, occ_root, parse_occ, zone_bias
from app.models import Bar, Contract
from app.zones import ZonesStack

ET = ZoneInfo("America/New_York")


def test_parse_occ():
    assert parse_occ("O:NVDA261120C00215000") == ("NVDA", date(2026, 11, 20), "call", 215.0)
    assert parse_occ("O:SPY260918P00650000") == ("SPY", date(2026, 9, 18), "put", 650.0)
    assert parse_occ("O:BRKB261120C00500000")[0] == "BRKB"
    assert parse_occ("NVDA") is None and parse_occ("O:NVDA261120X00215000") is None


def test_classify_side_and_opening():
    assert classify_side(8.70, 8.60, 8.70) == "buy_ask"
    assert classify_side(8.60, 8.60, 8.70) == "sell_bid"
    assert classify_side(8.67, 8.60, 8.70) == "above_mid"
    assert classify_side(8.63, 8.60, 8.70) == "below_mid"
    assert classify_side(8.63, None, 8.70) == "unknown"
    assert classify_opening(1500, 900, 2000) == "confirmed"
    assert classify_opening(500, 900, 2000) == "likely"
    assert classify_opening(500, 900, 600) == "unknown"
    assert classify_opening(500, None, 600) == "unknown"


def test_trade_from_ws_and_premium():
    t = Trade.from_ws({"ev": "T", "sym": "O:NVDA261120C00215000", "p": 8.65, "s": 1450, "t": 1793300000000, "x": 312, "c": [209], "q": 7})
    assert t and t.premium == pytest.approx(8.65 * 1450 * 100)
    assert Trade.from_ws({"ev": "Q", "sym": "O:X"}) is None and Trade.from_ws({"ev": "T", "sym": "NVDA", "p": 1, "s": 1, "t": 1}) is None


# ---------------------------------------------------------------- bias
RAW = [
    (10, 11, 9, 10), (10, 12, 9.5, 11), (11, 15, 10.5, 14), (14, 14.5, 12, 12.5), (12.5, 13, 11, 11.5),
    (11.5, 12, 10, 10.5), (10.5, 12.5, 10.4, 12.3), (12.3, 15.6, 12.2, 15.4), (15.4, 15.8, 15.0, 15.5),
]


def bars_from(raw, start=None, step_min=15):
    start = start or datetime(2026, 10, 29, 9, 30, tzinfo=ET)
    return [Bar(t=int((start + timedelta(minutes=step_min * i)).timestamp() * 1000), o=o, h=h, l=l, c=c, v=1000) for i, (o, h, l, c) in enumerate(raw)]


def test_zone_bias_bullish_then_bearish():
    st = ZonesStack(prd=2)
    for b in bars_from(RAW):
        st.update(b)
    assert zone_bias(st)[0] == "bullish"
    inv = [(30 - o, 30 - l, 30 - h, 30 - c) for (o, h, l, c) in RAW]
    st2 = ZonesStack(prd=2)
    for b in bars_from(inv):
        st2.update(b)
    assert zone_bias(st2)[0] == "bearish"
    assert zone_bias(ZonesStack())[0] == "neutral"


# ---------------------------------------------------------------- engine
class FakeClient:
    def __init__(self, snap, contract_bars=None):
        self.snap = snap
        self.contract_bars = contract_bars or {}

    async def get_contract_snapshot(self, underlying, contract):
        return self.snap

    async def get_bars(self, ticker, multiplier, timespan, start_ms, end_ms):
        return self.contract_bars.get(multiplier, [])

    async def get_ticker_details(self, ticker):
        return {"name": "NVIDIA Corp", "sic_code": "3674", "sic_description": "SEMICONDUCTORS & RELATED DEVICES"}


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


def make_engine(tmp_path, snap, bullish=True, sent=None, contract_bars=None, **over):
    over.setdefault("FLOW_UNIVERSE", "all")      # the tape tests are not about the mega-cap list
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "f.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2, FLOW_CLUSTER_SEC=0.05, **over)
    raw = RAW if bullish else [(30 - o, 30 - l, 30 - h, 30 - c) for (o, h, l, c) in RAW]

    async def bars_fn(ticker, tf, now_ms):
        return bars_from(raw)

    async def send_fn(text):
        (sent if sent is not None else []).append(text)

    eng = FlowEngine(settings, FakeClient(snap, contract_bars), send_fn, bars_fn, watchlist_fn=lambda: ["NVDA"])
    eng.today_fn = lambda: date(2026, 10, 29)   # the fixture contracts expire 2026-11-20
    return eng


def snapshot(**over):
    base = dict(ticker="O:NVDA261120C00215000", underlying="NVDA", contract_type="call", expiration=date(2026, 11, 20), strike=215.0,
                bid=8.60, ask=8.70, open_interest=900, volume=2300, delta=0.46, gamma=0.015, theta=-0.25, vega=0.2, iv=0.5, underlying_price=213.66)
    base.update(over)
    return Contract(**base)


def test_large_opening_buy_is_accepted_and_monitored(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    trades = [Trade("O:NVDA261120C00215000", 8.70, 800, 1793300000000), Trade("O:NVDA261120C00215000", 8.70, 700, 1793300000500)]
    row = asyncio.run(eng.evaluate("O:NVDA261120C00215000", trades))
    assert row and row["verdict"] == "accepted" and row["side"] == "buy_ask" and row["opening"] == "confirmed"
    assert row["premium"] == pytest.approx(8.70 * 1500 * 100) and row["agree"] == 3
    assert eng.monitored == {"O:NVDA261120C00215000": row["id"]}
    assert len(sent) == 1 and "تدفق سيولة كبير" in sent[0] and "فتح مؤكد" in sent[0] and "متوافق (3/3)" in sent[0]


def test_sell_at_bid_or_closing_is_rejected(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    row = asyncio.run(eng.evaluate("O:NVDA261120C00215000", [Trade("O:NVDA261120C00215000", 8.60, 1500, 1793300000000)]))
    assert row["verdict"] == "rejected" and row["side"] == "sell_bid"
    assert eng.monitored == {} and sent == []
    # small size vs OI with low day volume -> opening unknown -> rejected
    eng2 = make_engine(tmp_path / "b", snapshot(open_interest=50000, volume=100), bullish=True, sent=sent)
    row = asyncio.run(eng2.evaluate("O:NVDA261120C00215000", [Trade("O:NVDA261120C00215000", 8.70, 1500, 1793300000000)]))
    assert row["verdict"] == "rejected" and row["opening"] == "unknown"
    # OI missing in the feed must never count as "confirmed"
    eng3 = make_engine(tmp_path / "c", snapshot(open_interest=None, volume=5000), bullish=True, sent=sent)
    row = asyncio.run(eng3.evaluate("O:NVDA261120C00215000", [Trade("O:NVDA261120C00215000", 8.70, 1500, 1793300000000)]))
    assert row["opening"] == "unknown" and row["verdict"] == "rejected"


def test_indicator_disagreement_rejects_call(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=False, sent=sent)   # bearish structure on every timeframe
    row = asyncio.run(eng.evaluate("O:NVDA261120C00215000", [Trade("O:NVDA261120C00215000", 8.70, 1500, 1793300000000)]))
    assert row["verdict"] == "rejected" and row["agree"] == 0 and sent == []
    # a put with the same bearish structure is accepted
    eng2 = make_engine(tmp_path / "p", snapshot(ticker="O:NVDA261120P00210000", contract_type="put", delta=-0.47), bullish=False, sent=sent)
    row = asyncio.run(eng2.evaluate("O:NVDA261120P00210000", [Trade("O:NVDA261120P00210000", 8.70, 1500, 1793300000000)]))
    assert row["verdict"] == "accepted" and row["direction"] == "put" and "PUT ▼" in sent[-1]


def test_cluster_merges_sweep_and_dedupes(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)

    async def go():
        base = {"ev": "T", "sym": "O:NVDA261120C00215000", "p": 8.70, "t": 1793300000000, "x": 312, "c": [209]}
        # three sweep legs of 300k each: none alone passes 500k, together they do
        for i in range(3):
            await eng.on_message({**base, "s": 345, "q": i, "t": base["t"] + i})
        await eng.on_message({**base, "s": 345, "q": 0, "t": base["t"]})   # duplicate delivery
        await asyncio.sleep(0.2)

    asyncio.run(go())
    assert eng.stats["big"] == 0          # individual legs below threshold are not counted as big
    assert eng.list_alerts() == []        # ...and therefore never clustered

    async def go2():
        base = {"ev": "T", "sym": "O:NVDA261120C00215000", "p": 8.70, "t": 1793300001000, "x": 312, "c": [209]}
        for i in range(2):
            await eng.on_message({**base, "s": 600, "q": 10 + i, "t": base["t"] + i})   # 522k each
        await eng.on_message({**base, "s": 600, "q": 10, "t": base["t"]})               # duplicate
        await asyncio.sleep(0.2)

    asyncio.run(go2())
    alerts = eng.list_alerts()
    assert len(alerts) == 1 and alerts[0]["trades"] == 2 and alerts[0]["size"] == 1200 and len(sent) == 1


def test_monitoring_alerts_on_exit_drop_and_target(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent, FLOW_EXIT_SINGLE_MIN=10_000_000)  # cumulative path only
    row = asyncio.run(eng.evaluate("O:NVDA261120C00215000", [Trade("O:NVDA261120C00215000", 8.70, 1500, 1793300000000)]))
    sym = "O:NVDA261120C00215000"

    async def go():
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.50, "ap": 8.60, "t": 1793300100000})
        # sells at the bid totalling > 50% of the 1.305M entry premium
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.50, "s": 400, "t": 1793300100100, "q": 1})   # 340k
        await settle()
        assert not any("خروج سيولة" in m for m in sent)
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.50, "s": 400, "t": 1793300100200, "q": 2})   # 680k net -> alert
        await settle()
        assert sum("خروج سيولة" in m for m in sent) == 1
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.50, "s": 400, "t": 1793300100300, "q": 3})   # no second exit alert
        await settle()
        assert sum("خروج سيولة" in m for m in sent) == 1
        # retail-sized prints (< 50k) never count toward the net
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.50, "s": 5, "t": 1793300100400, "q": 30})
        # stop: default -30% from 8.70 = 6.09
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 5.90, "ap": 6.00, "t": 1793300200000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 6.00, "s": 1, "t": 1793300200100, "q": 4})   # at the ask: not a sell
        await settle()
        assert sum("كسر وقف الخسارة" in m for m in sent) == 1
        # take-profit: default +30% = 11.31
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 11.40, "ap": 11.50, "t": 1793300300000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 11.50, "s": 1, "t": 1793300300100, "q": 5})
        await settle()
        assert sum("بلغ جني الربح" in m for m in sent) == 1

    asyncio.run(go())
    a = eng.list_alerts()[0]
    assert a["exit_alerted"] == 1 and a["drop_alerted"] == 1 and a["target_alerted"] == 1 and a["last_price"] == 11.50
    assert a["sold_premium"] == pytest.approx(8.50 * 1200 * 100)
    assert len(eng.list_events(a["id"])) == 4
    assert eng.stop_monitoring(a["id"]) is True and eng.stop_monitoring(a["id"]) is False and eng.stop_monitoring(999) is False
    assert eng.monitored == {} and eng.list_alerts()[0]["status"] == "closed"


def test_watchlist_universe_filters_other_underlyings(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent, FLOW_UNIVERSE="watchlist")

    async def go():
        await eng.on_message({"ev": "T", "sym": "O:AMD261120C00300000", "p": 10.0, "s": 1000, "t": 1793300000000, "q": 1})
        await asyncio.sleep(0.2)

    asyncio.run(go())
    assert eng.stats["big"] == 0 and eng.list_alerts() == []


def test_settings_persist_and_validate(tmp_path):
    assert Settings(MASSIVE_API_KEY="x").flow_universe == "megacap" and Settings(MASSIVE_API_KEY="x").flow_sharia == "lenient"
    eng = make_engine(tmp_path, snapshot(), FLOW_UNIVERSE="megacap")
    assert eng.universe == "megacap" and eng.min_mcap == 100e9 and eng.sharia_mode == "lenient"
    eng.set_min_premium(750_000); eng.set_universe("watchlist"); eng.set_min_agree(3); eng.set_enabled(False); eng.set_min_mcap(50e9)
    eng2 = make_engine(tmp_path, snapshot())
    assert (eng2.min_premium, eng2.universe, eng2.min_agree, eng2.enabled, eng2.min_mcap) == (750_000, "watchlist", 3, False, 50e9)
    with pytest.raises(ValueError):
        eng2.set_universe("x")
    with pytest.raises(ValueError):
        eng2.set_min_premium(5)
    for bad in (5, float("nan"), 1e15):
        with pytest.raises(ValueError):
            eng2.set_min_mcap(bad)


def test_stored_universe_all_is_migrated_once_to_megacap(tmp_path):
    import sqlite3
    db = tmp_path / "f.sqlite3"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE flow_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL); INSERT INTO flow_settings VALUES ('universe','all');")
    con.close()
    eng = make_engine(tmp_path, snapshot(), FLOW_UNIVERSE="megacap")
    assert eng.universe == "megacap"
    eng.set_universe("all")                      # an explicit choice after the migration sticks
    assert make_engine(tmp_path, snapshot(), FLOW_UNIVERSE="megacap").universe == "all"


MEGA_ROWS = [{"ticker": "NVDA", "market_cap": 3.5e12}, {"ticker": "BRK.B", "market_cap": 1.2e12}, {"ticker": "JPM", "market_cap": 850e9},
             {"ticker": "MAR", "market_cap": 106e9}, {"ticker": "SMALL", "market_cap": 5e9}]
MEGA_DETAILS = {
    "NVDA": {"name": "NVIDIA Corp", "sic_code": "3674", "sic_description": "SEMICONDUCTORS & RELATED DEVICES"},
    "BRK.B": {"name": "Berkshire Hathaway", "sic_code": "6331", "sic_description": "FIRE, MARINE & CASUALTY INSURANCE"},
    "JPM": {"name": "JPMorgan Chase", "sic_code": "6021", "sic_description": "NATIONAL COMMERCIAL BANKS"},
    "MAR": {"name": "Marriott International", "sic_code": "7011", "sic_description": "HOTELS & MOTELS"},
}


class MegaClient(FakeClient):
    def __init__(self, snap, rows=None, fail=False):
        super().__init__(snap)
        self.rows = rows if rows is not None else MEGA_ROWS
        self.fail = fail
        self.calls = 0

    async def list_megacaps(self, min_market_cap):
        self.calls += 1
        if self.fail:
            raise RuntimeError("ratios endpoint down")
        return [r for r in self.rows if r["market_cap"] >= min_market_cap]

    async def get_ticker_details(self, ticker):
        return MEGA_DETAILS.get(ticker)


def mega_engine(tmp_path, sent=None, **over):
    settings = Settings(TRACKER_DB_PATH=str(tmp_path / "f.sqlite3"), MASSIVE_API_KEY="x", PIVOT_PERIOD=2, FLOW_CLUSTER_SEC=0.05, **over)

    async def bars_fn(ticker, tf, now_ms):
        return bars_from(RAW)

    async def send_fn(text):
        (sent if sent is not None else []).append(text)

    eng = FlowEngine(settings, MegaClient(snapshot()), send_fn, bars_fn)
    eng.today_fn = lambda: date(2026, 10, 29)
    return eng


def test_megacap_universe_is_built_from_market_cap_and_sharia_screen(tmp_path):
    assert occ_root("BRK.B") == "BRKB" and occ_root("nvda") == "NVDA"
    eng = mega_engine(tmp_path)
    assert eng.universe == "megacap" and eng.megacap_stale() and not eng.in_universe("NVDA")   # nothing passes until the list exists
    assert asyncio.run(eng.refresh_megacap()) is True
    assert [r["root"] for r in eng.megacap] == ["NVDA", "MAR"]                 # sorted by market cap; bank/insurer out; small cap out
    assert {r["ticker"]: r["sharia"] for r in eng.megacap_excluded} == {"BRK.B": "non_compliant", "JPM": "non_compliant"}
    assert eng.in_universe("NVDA") and eng.in_universe("MAR") and not eng.in_universe("JPM") and not eng.in_universe("AMD")
    assert not eng.megacap_stale() and eng.megacap_error is None and eng.state()["universe_size"] == 2
    # strict mode drops the doubtful hotel chain and marks the list stale until rebuilt
    eng.set_sharia_mode("strict")
    assert eng.megacap_stale()
    asyncio.run(eng.refresh_megacap())
    assert [r["root"] for r in eng.megacap] == ["NVDA"] and eng.universe_sharia_mode == "strict"
    # a failed rebuild keeps the previous list and records the error
    eng.client.fail = True
    eng.set_min_mcap(200e9)
    assert asyncio.run(eng.refresh_megacap()) is False and "ratios" in eng.megacap_error and [r["root"] for r in eng.megacap] == ["NVDA"]
    assert eng.megacap_stale()
    # persisted: a new engine on the same database starts with the list and does not need a rebuild
    eng.client.fail = False
    assert asyncio.run(eng.refresh_megacap()) is True
    eng2 = mega_engine(tmp_path)
    assert [r["root"] for r in eng2.megacap] == ["NVDA"] and not eng2.megacap_stale() and eng2.megacap_at == eng.megacap_at
    info = eng2.universe_info()
    assert info["mode"] == "megacap" and info["min_mcap"] == 200e9 and len(info["excluded"]) == 2   # MAR is below 200B now


def test_megacap_universe_filters_the_tape_and_kick_refresh(tmp_path):
    sent = []
    eng = mega_engine(tmp_path, sent=sent)

    async def go():
        assert eng.kick_refresh() is True            # stale -> starts a background rebuild
        assert eng.kick_refresh() is False           # already running
        for _ in range(20):
            await asyncio.sleep(0.01)
            if not eng.megacap_refreshing:
                break
        assert eng.in_universe("NVDA") and eng.kick_refresh() is False     # fresh -> nothing to do
        assert eng.kick_refresh(force=True) is True
        await asyncio.sleep(0.05)
        base = {"ev": "T", "p": 8.70, "s": 1500, "t": 1793300000000, "x": 312, "c": [209]}
        await eng.on_message({**base, "sym": "O:JPM261120C00300000", "q": 1})    # bank: outside the universe
        await eng.on_message({**base, "sym": "O:AMD261120C00300000", "q": 2})    # below the cap threshold
        assert eng.stats["big"] == 0
        await eng.on_message({**base, "sym": "O:NVDA261120C00215000", "q": 3})
        assert eng.stats["big"] == 1
        await asyncio.sleep(0.2)

    asyncio.run(go())
    assert len(eng.list_alerts()) == 1 and eng.list_alerts()[0]["underlying"] == "NVDA" and len(sent) == 1


def test_single_large_sell_triggers_exit_alert(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    sym = "O:NVDA261120C00215000"
    asyncio.run(eng.evaluate(sym, [Trade(sym, 8.70, 1500, 1793300000000)]))

    async def go():
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.50, "ap": 8.60, "t": 1793300100000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.50, "s": 300, "t": 1793300100100, "q": 1})   # 255k single sell at bid
        await settle()

    asyncio.run(go())
    assert sum("خروج سيولة" in m for m in sent) == 1


# contract bars with a demand zone below the whale price (zone 3.55-3.70, target 4.60) on 5m/15m
# and a nearer green line on 3m (target 5.20 drawn from a smaller zone)
CB = [(3.2, 3.3, 3.1, 3.25), (3.25, 3.5, 3.2, 3.45), (3.45, 3.9, 3.4, 3.8), (3.8, 3.85, 3.6, 3.65), (3.65, 3.7, 3.55, 3.6),
      (3.6, 3.62, 3.5, 3.55), (3.55, 3.75, 3.52, 3.72), (3.72, 4.05, 3.7, 4.02), (4.02, 4.1, 3.95, 4.0)]


def test_contract_plan_entry_tp_stop(tmp_path):
    sent = []
    cb = {5: bars_from(CB, step_min=5), 15: bars_from(CB, step_min=15), 2: bars_from(CB, step_min=2), 3: bars_from(CB, step_min=3)}
    eng = make_engine(tmp_path, snapshot(bid=3.95, ask=4.0), bullish=True, sent=sent, contract_bars=cb)
    plan = asyncio.run(eng.contract_plan("O:NVDA261120C00215000", 4.0, now_ms=cb[5][-1].t + 10 * 60_000))
    # demand zone created on idx7 (break of pivot high 3.9): zone = idx5 bar (top 3.62, bottom 3.5), target 3.9+(3.9-3.5)=4.3
    assert plan["entry_tf"] in (5, 15) and plan["zone_top"] == pytest.approx(3.62) and plan["zone_bottom"] == pytest.approx(3.5)
    assert plan["entry"] == pytest.approx(3.62) and plan["stop"] == pytest.approx(3.5)
    assert plan["tp"] == pytest.approx(4.3) and plan["tp_tf"] in (2, 3)
    # the alert message carries the plan and monitoring uses its levels
    row = asyncio.run(eng.evaluate("O:NVDA261120C00215000", [Trade("O:NVDA261120C00215000", 4.0, 1500, 1793300000000)]))
    assert row["tp_price"] == pytest.approx(4.3) and row["stop_price"] == pytest.approx(3.5)
    assert "الدخول المقترح <b>3.62$</b>" in sent[-1] and "جني الربح المقترح: <b>4.30$</b>" in sent[-1] and "وقف الخسارة: <b>3.50$</b>" in sent[-1]


def test_contract_plan_without_zones_falls_back(tmp_path):
    eng = make_engine(tmp_path, snapshot(), bullish=True, contract_bars={})
    plan = asyncio.run(eng.contract_plan("O:NVDA261120C00215000", 4.0, now_ms=1793300000000))
    assert plan["entry"] == 4.0 and plan["zone_top"] is None and plan["tp"] == pytest.approx(5.2) and plan["stop"] == pytest.approx(2.8)
    assert "الدخول بسعر السوق" in "\n".join(eng.format_plan(plan))


def test_schema_migration_from_first_deploy(tmp_path):
    """A database created by the first flow deploy lacks reasons/plan_json/tp_price/stop_price."""
    import sqlite3
    db = tmp_path / "f.sqlite3"
    old = """
    CREATE TABLE flow_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, contract TEXT NOT NULL, underlying TEXT NOT NULL,
        direction TEXT NOT NULL, strike REAL NOT NULL, expiration TEXT NOT NULL, dte INTEGER NOT NULL, premium REAL NOT NULL,
        size INTEGER NOT NULL, trades INTEGER NOT NULL, price REAL NOT NULL, bid REAL, ask REAL, side TEXT NOT NULL,
        opening TEXT NOT NULL, open_interest INTEGER, day_volume INTEGER, underlying_price REAL, delta REAL, iv REAL,
        bias_json TEXT NOT NULL, agree INTEGER NOT NULL, verdict TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'monitoring',
        last_price REAL, bought_premium REAL NOT NULL DEFAULT 0, sold_premium REAL NOT NULL DEFAULT 0,
        exit_alerted INTEGER NOT NULL DEFAULT 0, drop_alerted INTEGER NOT NULL DEFAULT 0, target_alerted INTEGER NOT NULL DEFAULT 0,
        oi_at_alert INTEGER, oi_confirmed INTEGER, updated_at TEXT);
    INSERT INTO flow_alerts (created_at, contract, underlying, direction, strike, expiration, dte, premium, size, trades, price,
        side, opening, bias_json, agree, verdict, status) VALUES ('2026-10-29T15:00:00+00:00','O:NVDA261120C00215000','NVDA','call',
        215,'2026-11-20',22,1305000,1500,1,8.7,'buy_ask','confirmed','{}',3,'accepted','monitoring');
    """
    con = sqlite3.connect(db); con.executescript(old); con.close()
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    assert eng.monitored == {"O:NVDA261120C00215000": 1}
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(flow_alerts)")}
    assert {"reasons", "plan_json", "tp_price", "stop_price"} <= cols
    # old rows still work in monitoring (fallback levels) and new inserts succeed
    sym = "O:NVDA261120C00215000"
    asyncio.run(eng.on_message({"ev": "Q", "sym": sym, "bp": 11.40, "ap": 11.50, "t": 1}))
    asyncio.run(eng.on_message({"ev": "T", "sym": sym, "p": 11.50, "s": 1, "t": 2, "q": 1}))
    row = asyncio.run(eng.evaluate("O:AMD261120C00300000", [Trade("O:AMD261120C00300000", 8.70, 1500, 1793300000000)]))
    assert row is not None and eng.list_alerts()[0]["last_price"] in (11.5, 8.7)


def test_sells_at_bid_stay_sells_even_if_quote_drops_later(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    sym = "O:NVDA261120C00215000"

    async def go():
        eng._clusters[sym] = None  # make the Q handler keep quotes for this symbol
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.60, "ap": 8.70, "t": 1793300000000})
        trades = [Trade(sym, 8.60, 700, 1793300000100), Trade(sym, 8.60, 700, 1793300000200)]   # at the bid
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.40, "ap": 8.50, "t": 1793300000500})   # quote drops after the sells
        eng._clusters.pop(sym, None)
        return await eng.evaluate(sym, trades)

    row = asyncio.run(go())
    assert row["side"] == "sell_bid" and row["verdict"] == "rejected" and sent == []


def test_follow_on_sell_on_monitored_contract_is_not_merged(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    sym = "O:NVDA261120C00215000"
    row = asyncio.run(eng.evaluate(sym, [Trade(sym, 8.70, 1500, 1793300000000)]))

    async def go():
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.60, "ap": 8.70, "t": 1793300001000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.60, "s": 800, "t": 1793300001100, "q": 1})   # 688k sell at bid
        await asyncio.sleep(0.2)   # cluster flush -> evaluate -> must NOT merge

    asyncio.run(go())
    a = eng.list_alerts()[0]
    assert a["premium"] == pytest.approx(8.70 * 1500 * 100) and a["size"] == 1500 and a["trades"] == 1
    assert a["sold_premium"] == pytest.approx(8.60 * 800 * 100)
    assert not any("إضافة شراء" in m for m in sent) and sum("خروج سيولة" in m for m in sent) == 1

    async def go2():
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.70, "s": 700, "t": 1793300002000, "q": 2})   # 609k buy at ask
        await asyncio.sleep(0.2)

    asyncio.run(go2())
    a = eng.list_alerts()[0]
    assert a["size"] == 2200 and a["trades"] == 2 and a["bought_premium"] == 0 and any("إضافة شراء" in m for m in sent)


def test_quote_at_arrival_survives_history_eviction(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    sym = "O:NVDA261120C00215000"
    row = asyncio.run(eng.evaluate(sym, [Trade(sym, 8.70, 1500, 1793300000000)]))

    async def go():
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.60, "ap": 8.70, "t": 1793300001000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.60, "s": 800, "t": 1793300001100, "q": 1})   # sell at bid
        for i in range(300):   # flood of quotes evicts the pre-trade quote from history
            await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.40, "ap": 8.50, "t": 1793300001200 + i})
        await asyncio.sleep(0.2)

    asyncio.run(go())
    a = eng.list_alerts()[0]
    assert a["sold_premium"] == pytest.approx(8.60 * 800 * 100) and a["size"] == 1500   # booked as a sell, not merged


def test_multileg_prints_do_not_count_in_monitoring(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    sym = "O:NVDA261120C00215000"
    asyncio.run(eng.evaluate(sym, [Trade(sym, 8.70, 1500, 1793300000000)]))

    async def go():
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.60, "ap": 8.70, "t": 1793300001000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.60, "s": 300, "t": 1793300001100, "q": 1, "c": [232]})   # spread leg at bid
        await settle()

    asyncio.run(go())
    a = eng.list_alerts()[0]
    assert a["sold_premium"] == 0 and not any("خروج سيولة" in m for m in sent)


def test_merge_takes_only_buy_legs(tmp_path):
    sent = []
    eng = make_engine(tmp_path, snapshot(), bullish=True, sent=sent)
    sym = "O:NVDA261120C00215000"
    asyncio.run(eng.evaluate(sym, [Trade(sym, 8.70, 1500, 1793300000000)]))

    async def go():
        await eng.on_message({"ev": "Q", "sym": sym, "bp": 8.60, "ap": 8.70, "t": 1793300001000})
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.70, "s": 1150, "t": 1793300001100, "q": 1})   # buy 1.0M
        await eng.on_message({"ev": "T", "sym": sym, "p": 8.60, "s": 700, "t": 1793300001200, "q": 2})    # sell 602k
        await asyncio.sleep(0.25)

    asyncio.run(go())
    a = eng.list_alerts()[0]
    assert a["size"] == 1500 + 1150 and a["sold_premium"] == pytest.approx(8.60 * 700 * 100)
