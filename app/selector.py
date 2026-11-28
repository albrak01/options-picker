"""Contract selection engine.

Given a direction (call/put) and a short-swing horizon, pick the single-leg
contract most likely to reach the target ROI (default +30%) within the holding
period, after theta decay and an assumed IV fade.

How the probability is estimated
--------------------------------
* sigma_h  : one standard deviation of the underlying over the hold, taken as
             the MIN of (realised close-to-close sigma × √h) and
             (spot × ATM implied vol × √(h_cal/365)).
* dS_req   : the favourable move needed for the option to return target_roi
             (solved from a delta/gamma/theta/vega expansion of the price).
* p_touch  : probability that a driftless Brownian path touches dS_req within
             the hold = erfc(z/√2) with z = dS_req / sigma_h (reflection
             principle). This ignores any edge from the user's indicator, so it
             is a base-rate, not a forecast.

Greeks come from Massive's option snapshot:
  delta per $1, gamma per $1, theta $/calendar-day (negative), vega per 1 IV point.
"""
from __future__ import annotations

import logging
import math
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .massive_client import MarketData
from .models import Bar, Contract, Direction, Pick, SelectionResult, SelectorParams

log = logging.getLogger(__name__)

TRADING_TO_CALENDAR = 7 / 5
MARKET_TZ = ZoneInfo("America/New_York")


def market_today() -> date:
    """Today's date in US market time (the container clock is UTC)."""
    return datetime.now(MARKET_TZ).date()


# ----------------------------------------------------------------- helpers
def calendar_days(trading_days: int) -> int:
    return max(1, round(trading_days * TRADING_TO_CALENDAR))


def atr(bars: list[Bar], n: int = 14) -> Optional[float]:
    """Wilder ATR over completed bars. None if fewer than n+1 bars."""
    if len(bars) < n + 1:
        return None
    trs = [max(cur.h - cur.l, abs(cur.h - prev.c), abs(cur.l - prev.c)) for prev, cur in zip(bars[:-1], bars[1:])]
    value = sum(trs[:n]) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def realized_sigma_daily(bars: list[Bar], n: int = 20) -> Optional[float]:
    """Sample standard deviation of daily log returns over the last n returns."""
    closes = [b.c for b in bars if b.c > 0]
    if len(closes) < 6:
        return None
    rets = [math.log(b / a) for a, b in zip(closes[:-1], closes[1:])][-n:]
    if len(rets) < 5:
        return None
    return statistics.stdev(rets)


def iv_at_the_money(chain: list[Contract], spot: float) -> Optional[float]:
    near = [c.iv for c in chain if c.iv and c.delta is not None and 0.40 <= abs(c.delta) <= 0.60]
    if not near:
        near = [c.iv for c in sorted((c for c in chain if c.iv), key=lambda c: abs(c.strike - spot))[:4]]
    return statistics.median(near) if near else None


def sigma_move(
    spot: float, sigma_daily: Optional[float], iv_atm: Optional[float], hold_trading_days: int
) -> tuple[float, str]:
    """ONE standard deviation of the underlying over the hold, in dollars.

    Returns (sigma_h, source). The smaller of the realised and implied estimate
    is used so the gate errs on the cautious side.
    """
    h_cal = calendar_days(hold_trading_days)
    candidates: list[tuple[float, str]] = []
    if sigma_daily:
        candidates.append((spot * sigma_daily * math.sqrt(hold_trading_days), "realized"))
    if iv_atm:
        candidates.append((spot * iv_atm * math.sqrt(h_cal / 365.0), "iv"))
    if not candidates:
        return spot * 0.015 * math.sqrt(hold_trading_days), "fallback"
    return min(candidates)


def touch_probability(required: float, sigma_h: float) -> float:
    """P(max favourable excursion >= required) for a driftless normal path."""
    if required <= 0:
        return 1.0
    if sigma_h <= 0:
        return 0.0
    z = required / sigma_h
    return min(1.0, math.erfc(z / math.sqrt(2)))


# ------------------------------------------------------------ option math
def contract_pnl(c: Contract, d_s: float, h_cal: int, div_points: float) -> tuple[float, float]:
    """Model the option exit price after the underlying moves d_s dollars
    (signed), h_cal calendar days pass and IV shifts by div_points.

    Returns (realistic_exit_price, roi_vs_ask)."""
    if not c.has_greeks:
        raise ValueError("contract has no greeks")
    exit_model = c.mid + c.delta * d_s + 0.5 * c.gamma * d_s * d_s + c.theta * h_cal + c.vega * div_points
    exit_realistic = max(exit_model - 0.5 * c.spread, 0.0)
    entry = c.ask if c.ask > 0 else c.mid
    roi = (exit_realistic - entry) / entry if entry > 0 else float("-inf")
    return exit_realistic, roi


def required_move(c: Contract, target_roi: float, h_cal: int, div_points: float) -> float:
    """Favourable underlying move ($, absolute) needed to return target_roi.
    Solves 0.5*gamma*x^2 + |delta|*x = target for x >= 0."""
    if not c.has_greeks:
        raise ValueError("contract has no greeks")
    entry = c.ask if c.ask > 0 else c.mid
    target = (1 + target_roi) * entry + 0.5 * c.spread - c.mid - c.theta * h_cal - c.vega * div_points
    if target <= 0:
        return 0.0
    a_delta = abs(c.delta)
    gamma = max(c.gamma, 0.0)
    if gamma < 1e-6:
        return target / a_delta if a_delta > 1e-6 else math.inf
    return (-a_delta + math.sqrt(a_delta * a_delta + 2 * gamma * target)) / gamma


def signed(direction: Direction, magnitude: float) -> float:
    return magnitude if direction == "call" else -magnitude


# --------------------------------------------------------------- selection
def _quote_age_sec(c: Contract, now_ns: int) -> Optional[float]:
    if not c.quote_updated_ns:
        return None
    return (now_ns - c.quote_updated_ns) / 1e9


def evaluate_contract(
    c: Contract,
    spot: float,
    atr14: Optional[float],
    sigma_h: float,
    params: SelectorParams,
    as_of: date,
    market_open: bool,
    now_ns: int,
) -> tuple[Optional[Pick], Optional[str]]:
    """Return (Pick, None) if the contract passes all filters, else (None, reason)."""
    if not c.has_greeks:
        return None, "no_greeks"
    if c.gamma < 0 or abs(c.delta) > 1:
        return None, "bad_greeks"
    dte = c.dte(as_of)
    if dte < params.dte_min:
        return None, "dte_too_short"
    if dte > params.dte_max:
        return None, "dte_too_long"
    h_cal = calendar_days(params.hold_days)
    if dte < h_cal + params.expiry_buffer_days:
        return None, "expires_too_soon_after_exit"
    a_delta = abs(c.delta)
    if a_delta < params.delta_min:
        return None, "delta_too_low"
    if a_delta > params.delta_max:
        return None, "delta_too_high"
    if c.bid < params.bid_min or c.ask <= 0:
        return None, "no_market"
    if c.spread > max(params.spread_max_abs, params.spread_max_pct * c.mid):
        return None, "spread_too_wide"
    if (c.open_interest or 0) < params.oi_min:
        return None, "low_open_interest"
    if c.volume < params.volume_min:
        return None, "low_volume"
    age = _quote_age_sec(c, now_ns)
    if market_open and age is not None and age > params.max_quote_age_sec:
        return None, "stale_quote"

    req = required_move(c, params.target_roi, h_cal, params.div_points)
    p_touch = touch_probability(req, sigma_h)
    feas = sigma_h / req if req > 0 else math.inf
    _, roi_up = contract_pnl(c, signed(c.contract_type, sigma_h), h_cal, params.div_points)
    _, roi_down = contract_pnl(c, signed(c.contract_type, -sigma_h), h_cal, params.div_points)
    theta_cost = abs(c.theta) * h_cal
    entry = c.ask
    theta_cost_pct = theta_cost / entry if entry else 0.0

    liq = max(1 - (c.spread / c.mid if c.mid else 1), 0.0)
    score = (p_touch / (1 + theta_cost_pct)) * liq
    if dte < params.dte_pref_min:
        score *= 0.85

    warnings: list[str] = []
    if theta_cost_pct > params.theta_warn_pct:
        warnings.append(f"تآكل زمني مرتفع: {theta_cost_pct:.0%} من القسط خلال فترة الاحتفاظ")
    if dte < params.dte_pref_min:
        warnings.append(f"الانتهاء قريب ({dte} يوماً)؛ الجاما والثيتا تتسارعان")
    if c.iv and c.iv > 0.80:
        warnings.append(f"تقلب ضمني مرتفع ({c.iv:.0%})؛ خطر انكماش IV بعد الحركة")
    if c.volume < 3 * params.volume_min:
        warnings.append("حجم تداول اليوم منخفض نسبياً")
    if not market_open:
        warnings.append("الأسعار من آخر إغلاق لسوق الخيارات (استرشادية)")

    stop_atr = atr14 if atr14 else spot * 0.015
    stop_underlying = spot - stop_atr * params.stop_atr_mult if c.contract_type == "call" else spot + stop_atr * params.stop_atr_mult
    ov = params.stop_underlying_override
    if ov and ((c.contract_type == "call" and ov < spot) or (c.contract_type == "put" and ov > spot)):
        stop_underlying = ov

    target_u = params.underlying_target
    roi_at_target = p_touch_target = None
    if target_u:
        d_target = target_u - spot
        if (c.contract_type == "call" and d_target > 0) or (c.contract_type == "put" and d_target < 0):
            _, roi_at_target = contract_pnl(c, d_target, h_cal, params.div_points)
            p_touch_target = touch_probability(abs(d_target), sigma_h)
        else:
            target_u = None

    pick = Pick(
        contract=c,
        entry=entry,
        target_price=round(entry * (1 + params.target_roi), 2),
        stop_price=round(entry * (1 - params.stop_loss_pct), 2),
        stop_underlying=round(stop_underlying, 2),
        required_move=req,
        required_move_pct=req / spot if spot else 0.0,
        expected_move=sigma_h,
        expected_move_pct=sigma_h / spot if spot else 0.0,
        feasibility=feas,
        p_touch=p_touch,
        target_underlying=target_u,
        roi_at_target=roi_at_target,
        p_touch_target=p_touch_target,
        expected_roi=roi_up,
        adverse_roi=roi_down,
        theta_cost=theta_cost,
        theta_cost_pct=theta_cost_pct,
        dte=dte,
        score=score,
        meets_target=p_touch >= params.min_target_prob,
        target_roi=params.target_roi,
        stop_loss_pct=params.stop_loss_pct,
        warnings=warnings,
    )
    return pick, None


def rank_contracts(
    chain: list[Contract],
    spot: float,
    atr14: Optional[float],
    sigma_h: float,
    params: SelectorParams,
    as_of: date,
    market_open: bool,
    now_ns: Optional[int] = None,
) -> tuple[list[Pick], dict[str, int]]:
    now_ns = now_ns or time.time_ns()
    picks: list[Pick] = []
    rejected: dict[str, int] = {}
    for c in chain:
        pick, reason = evaluate_contract(c, spot, atr14, sigma_h, params, as_of, market_open, now_ns)
        if pick is None:
            rejected[reason] = rejected.get(reason, 0) + 1
        else:
            picks.append(pick)
    picks.sort(key=lambda p: (p.meets_target, p.score, p.contract.open_interest or 0), reverse=True)
    return picks, rejected


def anchor_spot_to_quotes(
    snap_price: float,
    snap_updated_ns: Optional[int],
    closes_by_day: dict[date, float],
    chain: list[Contract],
    max_gap_sec: float,
) -> tuple[float, Optional[str]]:
    """If the stock print is much newer than the option quotes (after-hours,
    pre-market, weekend), use the session close of the day the quotes were
    made so spot, mids and the strike geometry describe the same moment.

    Massive's greeks/IV are solved against the price at snapshot time, so they
    remain approximate after re-anchoring; the caller flags this.
    """
    if snap_price <= 0:
        return snap_price, None
    quote_ns = max((c.quote_updated_ns for c in chain if c.quote_updated_ns), default=None)
    if not quote_ns or not snap_updated_ns:
        return snap_price, None
    gap = (snap_updated_ns - quote_ns) / 1e9
    if gap <= max_gap_sec:
        return snap_price, None
    quote_day = datetime.fromtimestamp(quote_ns / 1e9, tz=timezone.utc).astimezone(MARKET_TZ).date()
    anchored = closes_by_day.get(quote_day)
    if not anchored or abs(anchored - snap_price) / snap_price <= 0.002:
        return snap_price, None
    note = (
        f"سعر السهم ({snap_price:.2f}) أحدث من أسعار الخيارات بـ {gap / 3600:.1f} ساعة؛ "
        f"استُخدم إغلاق جلسة {quote_day.isoformat()} ({anchored:.2f}) في الحسابات، وGreeks تقريبية"
    )
    return anchored, note


async def select(
    client: MarketData,
    ticker: str,
    direction: Direction,
    params: Optional[SelectorParams] = None,
    source_price: Optional[float] = None,   # price at which the signal fired (bar close)
    as_of: Optional[date] = None,
    now_ns: Optional[int] = None,
    signal: Optional[str] = None,
) -> SelectionResult:
    params = params or SelectorParams()
    ticker = ticker.upper()
    as_of = as_of or market_today()
    now_ns = now_ns or time.time_ns()
    warnings: list[str] = []

    status = await client.market_status()
    market_open = status == "open"

    snap = await client.get_stock_snapshot(ticker)
    spot = snap.price

    bars = await client.get_daily_bars(ticker, days=40)
    if status != "closed":
        # Massive returns a partial bar for the session in progress; use completed sessions only.
        bars = [b for b in bars if b.day < as_of]
    atr14 = atr(bars, 14)
    sigma_daily = realized_sigma_daily(bars, 20)
    if atr14 is None or sigma_daily is None:
        warnings.append("بيانات الشموع غير كافية لحساب التقلب التاريخي؛ استُخدم التقلب الضمني فقط")

    exp_from = as_of + timedelta(days=params.dte_min)
    exp_to = as_of + timedelta(days=params.dte_max)
    lo, hi = spot * (1 - params.strike_window_pct), spot * (1 + params.strike_window_pct)
    chain = await client.get_option_chain(ticker, direction, exp_from, exp_to, lo, hi)
    truncated = bool(getattr(client, "last_truncated", False))
    other_side: Direction = "put" if direction == "call" else "call"
    other = await client.get_option_chain(ticker, other_side, exp_from, exp_to, lo, hi)
    truncated = truncated or bool(getattr(client, "last_truncated", False))
    if truncated:
        warnings.append("السلسلة طويلة وتم اقتطاعها؛ ضيّق نطاق الضربات أو التواريخ")
    if not chain:
        warnings.append("لم تُرجع Massive أي عقود في النطاق المطلوب")

    closes_by_day = {b.day: b.c for b in bars if b.c}
    if snap.day_close and as_of not in closes_by_day and not market_open:
        # After the close (closed or extended-hours) the snapshot's day.c is the
        # regular-session close that the 16:00 option quotes were made against.
        closes_by_day[as_of] = snap.day_close
    spot, anchor_note = anchor_spot_to_quotes(
        snap.price, snap.updated_ns, closes_by_day, chain + other, params.max_quote_age_sec * 5
    )
    if anchor_note:
        warnings.append(anchor_note)
    if source_price and abs(source_price - spot) / spot > 0.005 and abs(source_price - snap.price) / snap.price > 0.005:
        warnings.append(f"سعر الإشارة ({source_price:.2f}) يختلف عن سعر Massive ({spot:.2f}) بأكثر من 0.5%")

    iv_side = iv_at_the_money(chain, spot)
    iv_other = iv_at_the_money(other, spot)
    ivs = [v for v in (iv_side, iv_other) if v]
    iv_atm = statistics.median(ivs) if ivs else None
    if iv_side and iv_other and abs(iv_side - iv_other) > 0.05:
        warnings.append(
            f"فرق كبير بين IV الكول ({iv_side:.0%}) والبوت ({iv_other:.0%}) عند السعر؛ "
            "غالباً بسبب عروض قديمة مقابل سعر سهم أحدث، فالأرقام تقريبية"
        )
    sigma_h, move_src = sigma_move(spot, sigma_daily, iv_atm, params.hold_days)

    if params.underlying_target:
        wrong_side = (direction == "call" and params.underlying_target <= spot) or (direction == "put" and params.underlying_target >= spot)
        if wrong_side:
            warnings.append(f"هدف المؤشر ({params.underlying_target:.2f}) ليس في اتجاه الصفقة مقابل السعر {spot:.2f}؛ تم تجاهله")
    if params.stop_underlying_override:
        ov = params.stop_underlying_override
        if (direction == "call" and ov >= spot) or (direction == "put" and ov <= spot):
            warnings.append(f"وقف المؤشر ({ov:.2f}) ليس في الجهة الصحيحة مقابل السعر {spot:.2f}؛ استُخدم وقف ATR")

    picks, rejected = rank_contracts(chain, spot, atr14, sigma_h, params, as_of, market_open, now_ns)
    good = [p for p in picks if p.meets_target]
    if good:
        chosen = good[: params.max_picks]
    else:
        chosen = picks[: params.max_picks]
        if chosen:
            warnings.append(
                "لا يوجد عقد يبلغ احتمال لمس هدف +{:.0%} حد {:.0%} خلال {} أيام؛ المعروض هو الأقرب فقط".format(
                    params.target_roi, params.min_target_prob, params.hold_days
                )
            )
        else:
            warnings.append("لا يوجد عقد يمر من فلاتر السيولة والمخاطر")

    warnings.append("لم يتم التحقق من تاريخ إعلان الأرباح داخل نافذة العقد (غير متاح في الباقة)")
    if not market_open:
        warnings.append(f"حالة السوق: {status}؛ أسعار الخيارات من آخر إغلاق ولن تُسجَّل الصفقة للمتابعة")
    log.info(
        "%s %s spot=%.2f atr=%s sigma_d=%s iv_atm=%s sigma_h=%.2f(%s) scanned=%d good=%d rejected=%s",
        ticker, direction, spot, f"{atr14:.2f}" if atr14 else None, f"{sigma_daily:.4f}" if sigma_daily else None,
        f"{iv_atm:.2f}" if iv_atm else None, sigma_h, move_src, len(chain), len(good), rejected,
    )
    return SelectionResult(
        ticker=ticker,
        direction=direction,
        as_of=datetime.now(timezone.utc),
        underlying_price=spot,
        atr14=atr14,
        sigma_daily=sigma_daily,
        iv_atm=iv_atm,
        expected_move=sigma_h,
        move_source=move_src,
        hold_days=params.hold_days,
        market_status=status,
        indicative=not market_open,
        picks=chosen,
        rejected=rejected,
        scanned=len(chain),
        warnings=warnings,
        source_price=source_price,
        signal=signal,
    )
