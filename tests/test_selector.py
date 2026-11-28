import asyncio
import math
from datetime import date, timedelta

import pytest

from app.massive_client import FixtureClient
from app.models import Contract, SelectorParams
from app.selector import (
    anchor_spot_to_quotes,
    atr,
    calendar_days,
    contract_pnl,
    evaluate_contract,
    rank_contracts,
    realized_sigma_daily,
    required_move,
    select,
    sigma_move,
    signed,
    touch_probability,
)

FIX = "tests/fixtures"
AS_OF = date(2026, 10, 29)
NOW_NS = 1793312464594625015  # 2026-10-29 after hours, matches fixture timestamps
SPOT = 210.36


def _chain(direction="call"):
    client = FixtureClient(FIX)
    return asyncio.run(
        client.get_option_chain("NVDA", direction, date(2026, 11, 5), date(2026, 11, 28), 180, 240)
    )


def _sample_contract(**over) -> Contract:
    base = dict(
        ticker="O:TEST261120C00215000", underlying="TEST", contract_type="call",
        expiration=date(2026, 11, 20), strike=215.0, bid=8.60, ask=8.70, bid_size=10, ask_size=10,
        quote_updated_ns=NOW_NS, open_interest=14000, volume=2300,
        delta=0.46, gamma=0.0153, theta=-0.2455, vega=0.207, iv=0.50, underlying_price=SPOT,
    )
    base.update(over)
    return Contract(**base)


# ------------------------------------------------------------------ math
@pytest.mark.parametrize("direction", ["call", "put"])
def test_required_move_round_trips_to_target_roi(direction):
    h_cal = calendar_days(5)
    for c in _chain(direction):
        if not c.has_greeks or c.ask <= 0:
            continue
        x = required_move(c, 0.30, h_cal, -2.0)
        assert x >= 0
        _, roi = contract_pnl(c, signed(direction, x), h_cal, -2.0)
        assert roi == pytest.approx(0.30, abs=1e-6), c.ticker


def test_required_move_linear_fallback_when_gamma_zero():
    c = _sample_contract(gamma=0.0)
    h_cal = calendar_days(5)
    x = required_move(c, 0.30, h_cal, 0.0)
    target = 1.30 * c.ask + 0.5 * c.spread - c.mid - c.theta * h_cal
    assert x == pytest.approx(target / c.delta)


def test_required_move_zero_when_already_above_target():
    # absurdly cheap ask relative to mid -> target <= 0 -> no move needed
    c = _sample_contract(bid=8.60, ask=8.70, theta=0.0)
    c2 = c.model_copy(update={"ask": 1.0, "bid": 0.99})
    assert required_move(c2, 0.30, 1, 0.0) >= 0


def test_put_gets_positive_pnl_on_down_move():
    chain = _chain("put")
    c = next(x for x in chain if x.strike == 210.0)
    _, roi_down = contract_pnl(c, -10.0, 7, 0.0)
    _, roi_up = contract_pnl(c, +10.0, 7, 0.0)
    assert roi_down > 0 > roi_up


def test_calendar_days_scaling():
    assert calendar_days(5) == 7
    assert calendar_days(2) == 3
    assert calendar_days(10) == 14


def test_atr_on_fixture_bars():
    client = FixtureClient(FIX)
    bars = asyncio.run(client.get_daily_bars("NVDA"))
    a = atr(bars, 14)
    assert a is not None and 4.0 < a < 8.0
    assert atr(bars[:10], 14) is None


def test_sigma_move_takes_the_minimum():
    move, src = sigma_move(200.0, sigma_daily=0.01, iv_atm=0.80, hold_trading_days=5)
    assert src == "realized" and move == pytest.approx(200 * 0.01 * math.sqrt(5))
    move, src = sigma_move(200.0, sigma_daily=0.05, iv_atm=0.20, hold_trading_days=5)
    assert src == "iv" and move == pytest.approx(200 * 0.20 * math.sqrt(7 / 365))
    move, src = sigma_move(200.0, None, None, 4)
    assert src == "fallback" and move > 0


def test_realized_sigma_on_fixture():
    client = FixtureClient(FIX)
    bars = asyncio.run(client.get_daily_bars("NVDA"))
    s = realized_sigma_daily(bars, 20)
    assert s is not None and 0.01 < s < 0.03
    assert realized_sigma_daily(bars[:3]) is None


def test_touch_probability_shape():
    assert touch_probability(0.0, 5.0) == 1.0
    assert touch_probability(5.0, 0.0) == 0.0
    one_sigma = touch_probability(5.0, 5.0)
    assert 0.31 < one_sigma < 0.32          # erfc(1/sqrt2) = 0.3173
    assert touch_probability(10.0, 5.0) < one_sigma < touch_probability(2.5, 5.0)


def test_anchor_spot_to_quotes_uses_close_when_stock_is_newer():
    chain = _chain("call")
    quote_ns = max(c.quote_updated_ns for c in chain)
    closes = {date(2026, 10, 28): 215.38, date(2026, 10, 29): 213.66}
    # stock printed 2h21m after the option quotes -> anchor to that session's close
    spot, note = anchor_spot_to_quotes(210.36, NOW_NS, closes, chain, 300)
    assert spot == 213.66 and note and "2026-10-29" in note
    # stock print within the window -> unchanged
    spot, note = anchor_spot_to_quotes(210.36, quote_ns + 10 * 10**9, closes, chain, 300)
    assert spot == 210.36 and note is None
    # weekend / next-day request: still the close of the QUOTE day, not the previous one
    spot, _ = anchor_spot_to_quotes(210.36, NOW_NS + 2 * 86400 * 10**9, closes, chain, 300)
    assert spot == 213.66
    # no close known for the quote day -> leave spot alone rather than guess
    spot, note = anchor_spot_to_quotes(210.36, NOW_NS, {date(2026, 10, 28): 215.38}, chain, 300)
    assert spot == 210.36 and note is None
    # degenerate inputs never raise
    assert anchor_spot_to_quotes(0.0, NOW_NS, closes, chain, 300) == (0.0, None)
    assert anchor_spot_to_quotes(210.36, None, closes, chain, 300) == (210.36, None)
    assert anchor_spot_to_quotes(210.36, NOW_NS, closes, [], 300) == (210.36, None)


def test_negative_gamma_rejected():
    pick, reason = _eval(_sample_contract(gamma=-0.001))
    assert pick is None and reason == "bad_greeks"


# --------------------------------------------------------------- filters
def _eval(c, market_open=False, **params):
    p = SelectorParams(**params)
    return evaluate_contract(c, SPOT, 5.7, 12.7, p, AS_OF, market_open, NOW_NS)


def test_contract_without_greeks_rejected():
    c = _sample_contract(delta=None, gamma=None, theta=None, vega=None, iv=None)
    pick, reason = _eval(c)
    assert pick is None and reason == "no_greeks"


def test_filters_reasons():
    assert _eval(_sample_contract(expiration=date(2026, 11, 3)))[1] == "dte_too_short"
    assert _eval(_sample_contract(expiration=date(2027, 1, 15)))[1] == "dte_too_long"
    assert _eval(_sample_contract(delta=0.20))[1] == "delta_too_low"
    assert _eval(_sample_contract(delta=0.70))[1] == "delta_too_high"
    assert _eval(_sample_contract(bid=0.05, ask=0.10))[1] == "no_market"
    assert _eval(_sample_contract(bid=7.0, ask=8.70))[1] == "spread_too_wide"
    assert _eval(_sample_contract(open_interest=50))[1] == "low_open_interest"
    assert _eval(_sample_contract(volume=5))[1] == "low_volume"


def test_expiry_buffer_after_exit():
    # hold 10 trading days = 14 calendar; buffer 5 -> needs >= 19 DTE; 2026-11-13 is 15 DTE
    pick, reason = _eval(_sample_contract(expiration=date(2026, 11, 13)), hold_days=10)
    assert reason == "expires_too_soon_after_exit"


def test_stale_quote_rejected_only_when_market_open():
    stale = _sample_contract(quote_updated_ns=NOW_NS - 10 * 60 * 10**9)
    assert _eval(stale, market_open=True)[1] == "stale_quote"
    pick, reason = _eval(stale, market_open=False)
    assert pick is not None and any("استرشادية" in w for w in pick.warnings)


def test_good_contract_passes_and_targets_computed():
    pick, reason = _eval(_sample_contract())
    assert reason is None
    assert pick.target_price == pytest.approx(round(8.70 * 1.30, 2))
    assert pick.stop_price == pytest.approx(round(8.70 * 0.60, 2))
    assert pick.stop_underlying == pytest.approx(round(SPOT - 0.75 * 5.7, 2))
    assert pick.meets_target == (pick.p_touch >= SelectorParams().min_target_prob)
    assert pick.p_touch == pytest.approx(touch_probability(pick.required_move, 12.7))
    assert pick.required_move > 0
    assert pick.target_roi == 0.30 and pick.stop_loss_pct == 0.40


def test_custom_target_roi_propagates_to_pick():
    pick, _ = _eval(_sample_contract(), target_roi=0.5, stop_loss_pct=0.3)
    assert pick.target_roi == 0.5 and pick.target_price == pytest.approx(round(8.70 * 1.5, 2))
    assert pick.stop_price == pytest.approx(round(8.70 * 0.7, 2))


def test_rank_orders_meets_target_first_then_score():
    chain = _chain("call")
    picks, rejected = rank_contracts(chain, SPOT, 5.7, 12.7, SelectorParams(), AS_OF, False, NOW_NS)
    assert picks, rejected
    flags = [p.meets_target for p in picks]
    assert flags == sorted(flags, reverse=True)
    scores = [p.score for p in picks if p.meets_target]
    assert scores == sorted(scores, reverse=True)


# -------------------------------------------------------------- end-to-end
@pytest.mark.parametrize("direction,expected_strikes", [("call", {210.0, 212.5, 215.0, 217.5}), ("put", {205.0, 207.5, 210.0, 212.5})])
def test_select_on_fixture(direction, expected_strikes):
    client = FixtureClient(FIX)
    r = asyncio.run(select(client, "NVDA", direction, SelectorParams(), as_of=AS_OF, now_ns=NOW_NS))
    # after-hours print (210.36) is newer than the 16:00 option quotes -> anchored to the close
    assert r.underlying_price == pytest.approx(213.66)
    assert any("أحدث من أسعار الخيارات" in w for w in r.warnings)
    assert r.scanned > 0
    assert r.picks
    assert r.picks[0].contract.strike in expected_strikes
    assert 0.35 <= abs(r.picks[0].contract.delta) <= 0.55
    assert 0 < r.picks[0].p_touch < 1
    assert r.indicative is True  # fixture market is closed
    if direction == "put":
        assert r.rejected.get("no_greeks", 0) >= 1


def test_sigma_move_is_direction_independent():
    client = FixtureClient(FIX)
    rc = asyncio.run(select(client, "NVDA", "call", SelectorParams(), as_of=AS_OF, now_ns=NOW_NS))
    rp = asyncio.run(select(client, "NVDA", "put", SelectorParams(), as_of=AS_OF, now_ns=NOW_NS))
    assert rc.expected_move == pytest.approx(rp.expected_move)
    assert rc.iv_atm == pytest.approx(rp.iv_atm)
    # the fixture's call/put IV split (stale quotes vs after-hours spot) must be flagged
    assert any("فرق كبير بين IV" in w for w in rc.warnings)


def test_select_warns_on_price_mismatch():
    client = FixtureClient(FIX)
    r = asyncio.run(select(client, "NVDA", "call", SelectorParams(), source_price=200.0, as_of=AS_OF, now_ns=NOW_NS))
    assert any("سعر الإشارة" in w for w in r.warnings)


def test_select_anchors_in_extended_hours_too(tmp_path):
    import json, shutil
    fix = tmp_path / "fx"
    shutil.copytree(FIX, fix)
    ms = json.loads((fix / "market_status.json").read_text())
    ms["market"] = "extended-hours"
    (fix / "market_status.json").write_text(json.dumps(ms))
    r = asyncio.run(select(FixtureClient(fix), "NVDA", "call", SelectorParams(), as_of=AS_OF, now_ns=NOW_NS))
    assert r.market_status == "extended-hours" and r.indicative
    assert r.underlying_price == pytest.approx(213.66)
    assert any("أحدث من أسعار الخيارات" in w for w in r.warnings)


def test_indicator_target_and_stop_are_used():
    client = FixtureClient(FIX)
    params = SelectorParams(underlying_target=225.0, stop_underlying_override=207.0)
    r = asyncio.run(select(client, "NVDA", "call", params, as_of=AS_OF, now_ns=NOW_NS, signal="demand_break"))
    top = r.picks[0]
    assert r.signal == "demand_break"
    assert top.stop_underlying == 207.0
    assert top.target_underlying == 225.0 and top.roi_at_target > 0.3 and 0 < top.p_touch_target < 1
    # the option P&L at the indicator target must agree with contract_pnl
    _, roi = contract_pnl(top.contract, 225.0 - r.underlying_price, calendar_days(5), params.div_points)
    assert top.roi_at_target == pytest.approx(roi)


def test_indicator_target_on_wrong_side_is_ignored_with_warning():
    client = FixtureClient(FIX)
    params = SelectorParams(underlying_target=200.0, stop_underlying_override=230.0)  # both wrong for a call
    r = asyncio.run(select(client, "NVDA", "call", params, as_of=AS_OF, now_ns=NOW_NS))
    top = r.picks[0]
    assert top.target_underlying is None and top.roi_at_target is None
    assert top.stop_underlying < r.underlying_price            # fell back to the ATR stop
    assert any("هدف المؤشر" in w for w in r.warnings) and any("وقف المؤشر" in w for w in r.warnings)


def test_indicator_target_and_stop_are_used_for_put():
    client = FixtureClient(FIX)
    params = SelectorParams(underlying_target=195.5, stop_underlying_override=216.2)
    r = asyncio.run(select(client, "NVDA", "put", params, as_of=AS_OF, now_ns=NOW_NS, signal="supply_break"))
    top = r.picks[0]
    assert top.stop_underlying == 216.2 and top.stop_underlying > r.underlying_price
    assert top.target_underlying == 195.5 and top.roi_at_target > 0 and 0 < top.p_touch_target < 1
    _, roi = contract_pnl(top.contract, 195.5 - r.underlying_price, calendar_days(5), params.div_points)
    assert top.roi_at_target == pytest.approx(roi)


def test_price_mismatch_tolerates_session_close_or_last_print():
    client = FixtureClient(FIX)
    # TradingView daily close (213.66) matches the anchored spot -> no warning
    r = asyncio.run(select(client, "NVDA", "call", SelectorParams(), source_price=213.66, as_of=AS_OF, now_ns=NOW_NS))
    assert not any("سعر الإشارة" in w for w in r.warnings)
    # chart with extended hours (210.36) matches the last print -> no warning either
    r = asyncio.run(select(client, "NVDA", "call", SelectorParams(), source_price=210.36, as_of=AS_OF, now_ns=NOW_NS))
    assert not any("سعر الإشارة" in w for w in r.warnings)
