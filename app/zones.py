"""Pure-Python port of the Pine Script indicator "Khairan Zones Stack".

The indicator (Pine v5, by the user) does, per completed bar:
  * pivot highs/lows with `prd` bars on each side (ta.pivothigh / ta.pivotlow);
  * tracks the lowest low since the last pivot high ("origin_l") and the
    highest high since the last pivot low ("origin_h");
  * "strong" candles: body > 50% of range; two in a row = momentum;
  * demand zone: close breaks above the last pivot high and the momentum pair
    happened since the origin bar -> box from origin bar's high/low with a
    measured-move target  last_ph + (last_ph - origin_l_bot);
  * supply zone: mirror image on a close below the last pivot low;
  * the newest zone is removed when close crosses its far edge
    (close < demand bottom / close > supply top), re-exposing the previous one;
  * (added for the picker) one retest signal per active zone: price touches the
    zone and closes inside it without breaking it, not on the bar that created
    or removed a zone and not when an opposite break fired on the same bar.

`ta.barssince(two_strong_bulls)` is evaluated every bar (the shipped Pine file
does the same at global scope; the user's original evaluated it inside the
`if`, which TradingView flags as inconsistent).

Pivot ties: as in ta.pivothigh/ta.pivotlow, bars on the LEFT must be strictly
lower (higher) than the centre, while bars on the RIGHT may equal it, so the
earliest of equal extremes is the pivot.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

from .models import Bar

SignalKind = Literal["demand_break", "supply_break", "demand_retest", "supply_retest"]


@dataclass
class Zone:
    top: float
    bottom: float
    origin_bar: int
    created_bar: int
    target: float


@dataclass
class Signal:
    kind: SignalKind
    direction: Literal["call", "put"]
    bar_index: int
    bar_time_ms: int
    close: float
    target: float
    stop: float


@dataclass
class ZonesStack:
    prd: int = 5
    # pivots
    last_ph: Optional[float] = None
    last_pl: Optional[float] = None
    # origins
    origin_l: Optional[float] = None
    origin_l_top: Optional[float] = None
    origin_l_bot: Optional[float] = None
    origin_l_bar: Optional[int] = None
    origin_h: Optional[float] = None
    origin_h_top: Optional[float] = None
    origin_h_bot: Optional[float] = None
    origin_h_bar: Optional[int] = None
    # zones
    demand: list[Zone] = field(default_factory=list)
    supply: list[Zone] = field(default_factory=list)
    ph_broken: bool = False
    pl_broken: bool = False
    # retest state
    demand_retest_fired: bool = False
    supply_retest_fired: bool = False
    demand_active_bar: int = -1
    supply_active_bar: int = -1
    # series
    bars: list[Bar] = field(default_factory=list)
    last_bulls_bar: Optional[int] = None   # last bar index where two_strong_bulls was true
    last_bears_bar: Optional[int] = None

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _strong_bull(b: Bar) -> bool:
        return b.c > b.o and (b.c - b.o) > (b.h - b.l) * 0.5

    @staticmethod
    def _strong_bear(b: Bar) -> bool:
        return b.c < b.o and (b.o - b.c) > (b.h - b.l) * 0.5

    def _pivot_high(self, i: int) -> Optional[float]:
        """ta.pivothigh(high, prd, prd) evaluated at bar i -> pivot at i - prd."""
        c = i - self.prd
        if c - self.prd < 0:
            return None
        centre = self.bars[c].h
        for k in range(c - self.prd, c):            # left: a tie disqualifies
            if self.bars[k].h >= centre:
                return None
        for k in range(c + 1, i + 1):               # right: only strictly higher disqualifies
            if self.bars[k].h > centre:
                return None
        return centre

    def _pivot_low(self, i: int) -> Optional[float]:
        c = i - self.prd
        if c - self.prd < 0:
            return None
        centre = self.bars[c].l
        for k in range(c - self.prd, c):
            if self.bars[k].l <= centre:
                return None
        for k in range(c + 1, i + 1):
            if self.bars[k].l < centre:
                return None
        return centre

    # --------------------------------------------------------------- core
    last_signals: list[Signal] = field(default_factory=list)
    last_bar_ms: int = -1

    def update(self, bar: Bar) -> list[Signal]:
        """Feed one COMPLETED bar; returns the signals produced on this bar."""
        self.bars.append(bar)
        i = len(self.bars) - 1
        out: list[Signal] = []
        self.last_bar_ms = bar.t

        ph = self._pivot_high(i)
        pl = self._pivot_low(i)
        if ph is not None:
            self.last_ph = ph
        if pl is not None:
            self.last_pl = pl

        # origins (lowest low since last pivot high / highest high since last pivot low)
        if ph is not None:
            self.origin_l = None
        if self.last_ph is not None:
            if self.origin_l is None or bar.l < self.origin_l:
                self.origin_l = bar.l
                self.origin_l_top = bar.h
                self.origin_l_bot = bar.l
                self.origin_l_bar = i
        if pl is not None:
            self.origin_h = None
        if self.last_pl is not None:
            if self.origin_h is None or bar.h > self.origin_h:
                self.origin_h = bar.h
                self.origin_h_top = bar.h
                self.origin_h_bot = bar.l
                self.origin_h_bar = i

        # momentum pairs
        prev = self.bars[i - 1] if i >= 1 else None
        if prev is not None and self._strong_bull(bar) and self._strong_bull(prev):
            self.last_bulls_bar = i
        if prev is not None and self._strong_bear(bar) and self._strong_bear(prev):
            self.last_bears_bar = i

        if ph is not None:
            self.ph_broken = False
        if pl is not None:
            self.pl_broken = False

        demand_created = supply_created = False

        # demand zone creation
        if self.last_ph is not None and not self.ph_broken and bar.c > self.last_ph:
            since_bulls = (i - self.last_bulls_bar) if self.last_bulls_bar is not None else None
            if since_bulls is not None and self.origin_l_bar is not None and since_bulls <= (i - self.origin_l_bar):
                self.ph_broken = True
                dist_up = self.last_ph - self.origin_l_bot
                tgt_up = self.last_ph + dist_up
                self.demand.append(Zone(self.origin_l_top, self.origin_l_bot, self.origin_l_bar, i, tgt_up))
                self.demand_retest_fired = False
                self.demand_active_bar = i
                demand_created = True
                out.append(Signal("demand_break", "call", i, bar.t, bar.c, tgt_up, self.origin_l_bot))

        # supply zone creation
        if self.last_pl is not None and not self.pl_broken and bar.c < self.last_pl:
            since_bears = (i - self.last_bears_bar) if self.last_bears_bar is not None else None
            if since_bears is not None and self.origin_h_bar is not None and since_bears <= (i - self.origin_h_bar):
                self.pl_broken = True
                dist_down = self.origin_h_top - self.last_pl
                tgt_down = self.last_pl - dist_down
                self.supply.append(Zone(self.origin_h_top, self.origin_h_bot, self.origin_h_bar, i, tgt_down))
                self.supply_retest_fired = False
                self.supply_active_bar = i
                supply_created = True
                out.append(Signal("supply_break", "put", i, bar.t, bar.c, tgt_down, self.origin_h_top))

        # zone removal when the newest zone is broken
        if self.demand and bar.c < self.demand[-1].bottom:
            self.demand.pop()
            self.demand_retest_fired = False
            self.demand_active_bar = i
        if self.supply and bar.c > self.supply[-1].top:
            self.supply.pop()
            self.supply_retest_fired = False
            self.supply_active_bar = i

        # retests
        if self.demand and not self.demand_retest_fired and not supply_created and prev is not None:
            z = self.demand[-1]
            if i > z.created_bar and i > self.demand_active_bar and bar.l <= z.top and bar.c > z.bottom and prev.c > z.top:
                self.demand_retest_fired = True
                out.append(Signal("demand_retest", "call", i, bar.t, bar.c, z.target, z.bottom))
        if self.supply and not self.supply_retest_fired and not demand_created and prev is not None:
            z = self.supply[-1]
            if i > z.created_bar and i > self.supply_active_bar and bar.h >= z.bottom and bar.c < z.top and prev.c < z.bottom:
                self.supply_retest_fired = True
                out.append(Signal("supply_retest", "put", i, bar.t, bar.c, z.target, z.top))
        self.last_signals = out
        return out


def run_indicator(bars: list[Bar], prd: int = 5) -> list[Signal]:
    """Replay the indicator over a bar series; returns every signal in order."""
    st = ZonesStack(prd=prd)
    out: list[Signal] = []
    for b in bars:
        out.extend(st.update(b))
    return out
