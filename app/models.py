"""Pydantic models shared by the client, selector, server and notifier."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

Direction = Literal["call", "put"]
MARKET_TZ = ZoneInfo("America/New_York")


class Bar(BaseModel):
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float = 0
    vw: Optional[float] = None
    n: Optional[int] = None

    @property
    def day(self) -> date:
        # Massive daily bars start at 00:00 ET (04:00/05:00 UTC); convert in market time.
        return datetime.fromtimestamp(self.t / 1000, tz=timezone.utc).astimezone(MARKET_TZ).date()


class StockSnap(BaseModel):
    ticker: str
    price: float
    prev_close: Optional[float] = None
    day_open: Optional[float] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    day_close: Optional[float] = None
    change_pct: Optional[float] = None
    updated_ns: Optional[int] = None

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "StockSnap":
        t = payload.get("ticker", payload)
        last_trade = t.get("lastTrade") or {}
        minute = t.get("min") or {}
        day = t.get("day") or {}
        prev = t.get("prevDay") or {}
        price = last_trade.get("p") or minute.get("c") or day.get("c")
        if price is None or float(price) <= 0:
            raise ValueError("snapshot has no usable price")
        return cls(
            ticker=t.get("ticker", ""),
            price=float(price),
            prev_close=prev.get("c"),
            day_open=day.get("o"),
            day_high=day.get("h"),
            day_low=day.get("l"),
            day_close=day.get("c"),
            change_pct=t.get("todaysChangePerc"),
            updated_ns=t.get("updated") or last_trade.get("t"),
        )


class Contract(BaseModel):
    ticker: str
    underlying: str
    contract_type: Direction
    expiration: date
    strike: float
    bid: float = 0.0
    ask: float = 0.0
    bid_size: int = 0
    ask_size: int = 0
    quote_updated_ns: Optional[int] = None
    last_trade_price: Optional[float] = None
    open_interest: Optional[int] = None   # None when the feed does not provide it
    volume: int = 0
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    iv: Optional[float] = None
    underlying_price: Optional[float] = None

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2
        return self.ask or self.bid or (self.last_trade_price or 0.0)

    @property
    def spread(self) -> float:
        return max(self.ask - self.bid, 0.0) if self.ask and self.bid else 0.0

    @property
    def has_greeks(self) -> bool:
        return None not in (self.delta, self.gamma, self.theta, self.vega)

    def dte(self, as_of: date) -> int:
        return (self.expiration - as_of).days

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> "Contract":
        d = item.get("details") or {}
        q = item.get("last_quote") or {}
        g = item.get("greeks") or {}
        day = item.get("day") or {}
        lt = item.get("last_trade") or {}
        ua = item.get("underlying_asset") or {}
        ticker = d.get("ticker", "")
        underlying = ua.get("ticker") or _underlying_from_occ(ticker)
        return cls(
            ticker=ticker,
            underlying=underlying,
            contract_type=d.get("contract_type", "call"),
            expiration=date.fromisoformat(d["expiration_date"]),
            strike=float(d["strike_price"]),
            bid=float(q.get("bid") or 0.0),
            ask=float(q.get("ask") or 0.0),
            bid_size=int(q.get("bid_size") or 0),
            ask_size=int(q.get("ask_size") or 0),
            quote_updated_ns=q.get("last_updated"),
            last_trade_price=lt.get("price"),
            open_interest=(int(item["open_interest"]) if item.get("open_interest") is not None else None),
            volume=int(day.get("volume") or 0),
            delta=g.get("delta"),
            gamma=g.get("gamma"),
            theta=g.get("theta"),
            vega=g.get("vega"),
            iv=item.get("implied_volatility"),
            underlying_price=ua.get("price"),
        )


def _underlying_from_occ(occ: str) -> str:
    """O:NVDA261120C00215000 -> NVDA"""
    body = occ.split(":", 1)[-1]
    i = 0
    while i < len(body) and not body[i].isdigit():
        i += 1
    return body[:i]


class SelectorParams(BaseModel):
    target_roi: float = 0.30
    hold_days: int = Field(default=5, ge=1, le=10)   # trading days the position is expected to be held
    dte_min: int = 7                        # hard floor
    dte_pref_min: int = 10                  # preferred floor (soft: used for scoring)
    dte_max: int = 30
    expiry_buffer_days: int = 5             # expiry must be >= hold + buffer (calendar days)
    delta_min: float = 0.35
    delta_max: float = 0.55
    spread_max_abs: float = 0.05            # $ — spread allowed if <= max(abs, pct*mid)
    spread_max_pct: float = 0.08
    oi_min: int = 500
    volume_min: int = 100
    bid_min: float = 0.10
    div_points: float = -2.0                # assumed IV change (points) over the hold
    stop_loss_pct: float = 0.40             # option stop: -40% of entry
    stop_atr_mult: float = 0.75             # underlying stop: entry -/+ 0.75 * ATR
    max_quote_age_sec: int = 60             # during regular hours
    strike_window_pct: float = 0.12         # fetch strikes within +/- 12% of spot
    theta_warn_pct: float = 0.12            # warn if theta cost over hold > 12% of premium
    min_target_prob: float = 0.30           # meets_target if P(touch target) >= this
    underlying_target: Optional[float] = None       # from the indicator; used for roi_at_target
    stop_underlying_override: Optional[float] = None  # from the indicator; replaces the ATR stop
    max_picks: int = 3


class Pick(BaseModel):
    contract: Contract
    entry: float
    target_price: float
    stop_price: float
    stop_underlying: float
    required_move: float
    required_move_pct: float
    expected_move: float
    expected_move_pct: float
    feasibility: float
    p_touch: float = 0.0
    target_underlying: Optional[float] = None
    roi_at_target: Optional[float] = None
    p_touch_target: Optional[float] = None
    expected_roi: float
    adverse_roi: float
    theta_cost: float
    theta_cost_pct: float
    dte: int
    score: float
    meets_target: bool = True
    target_roi: float = 0.30
    stop_loss_pct: float = 0.40
    warnings: list[str] = Field(default_factory=list)


class SelectionResult(BaseModel):
    ticker: str
    direction: Direction
    as_of: datetime
    underlying_price: float
    atr14: Optional[float]
    sigma_daily: Optional[float] = None
    iv_atm: Optional[float]
    expected_move: float          # one-sigma move over the hold, in $
    move_source: str = ""
    hold_days: int
    market_status: str
    indicative: bool
    picks: list[Pick]
    rejected: dict[str, int]
    scanned: int
    warnings: list[str] = Field(default_factory=list)
    source_price: Optional[float] = None     # bar close at which the signal fired
    signal: Optional[str] = None
