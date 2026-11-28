"""Built-in signal scanner: runs the Khairan Zones Stack port on Massive bars
for a watchlist and hands every new signal to the contract selector.

Design
------
* One live ZonesStack per (ticker, timeframe) is bootstrapped from a long
  history on first use and then fed only the bars that closed since the last
  scan, so the indicator state (zones, retest flags) is continuous across
  scans exactly like the `var` state on a TradingView chart.
* A signal is dispatched once: the SQLite insert is the atomic claim.
* Signals whose bar closed too long ago (bootstrap replay, a scan that ran
  late, the 15:45 bar seen the next morning) are swallowed, never sent.
* State (watchlist, timeframe, enabled, sent signals) lives in SQLite.
"""
from __future__ import annotations

import asyncio
import html
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from .config import Settings
from .massive_client import MarketData
from .models import Bar, SelectionResult
from .zones import Signal, ZonesStack

log = logging.getLogger(__name__)
MARKET_TZ = ZoneInfo("America/New_York")

SCHEMA = """
CREATE TABLE IF NOT EXISTS scanner_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sent_signals (
    ticker TEXT NOT NULL, timeframe_min INTEGER NOT NULL, kind TEXT NOT NULL, bar_time_ms INTEGER NOT NULL,
    sent_at TEXT NOT NULL, PRIMARY KEY (ticker, timeframe_min, kind, bar_time_ms)
);
"""

SelectFn = Callable[..., Awaitable[SelectionResult]]
TIMEFRAMES = (1, 2, 3, 5, 10, 15, 30, 60, 120, 240)


def _rth(bar: Bar) -> bool:
    t = datetime.fromtimestamp(bar.t / 1000, tz=timezone.utc).astimezone(MARKET_TZ)
    m = t.hour * 60 + t.minute
    return 9 * 60 + 30 <= m < 16 * 60


def aligned_start_ms(start_ms: int) -> int:
    """Massive builds custom aggregate windows forward from the request's `from`
    timestamp, so the range must start exactly at a session open (09:30 ET) to
    get TradingView-style bars (09:30, 09:45, ... for 15m; 09:30, 10:30 for 60m).
    Returns 09:30 ET on the day of start_ms (or the day before if already past)."""
    d = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).astimezone(MARKET_TZ)
    open_ = d.replace(hour=9, minute=30, second=0, microsecond=0)
    if open_ > d:
        open_ -= timedelta(days=1)
    return int(open_.timestamp() * 1000)


def completed_bars(bars: list[Bar], timeframe_min: int, now_ms: int, rth_only: bool, grace_ms: int = 0) -> list[Bar]:
    """Drop the bar still in progress (plus bars closed less than grace_ms ago so
    the provider's aggregate has settled) and extended-hours bars if requested."""
    span = timeframe_min * 60_000
    out = [b for b in bars if b.t + span + grace_ms <= now_ms]
    if rth_only:
        out = [b for b in out if _rth(b)]
    return out


class Scanner:
    def __init__(
        self,
        settings: Settings,
        client: MarketData,
        select_fn: SelectFn,
        send_fn: Callable[[str], Awaitable[None]],
        db_path: Optional[str] = None,
        tracker=None,
    ):
        self.settings = settings
        self.client = client
        self.select_fn = select_fn
        self.send_fn = send_fn
        self.tracker = tracker
        self.db_path = db_path or settings.tracker_db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as con:
            con.executescript(SCHEMA)
        self.last_scan: Optional[datetime] = None
        self.last_error: Optional[str] = None
        self._stacks: dict[tuple[str, int, int], ZonesStack] = {}

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        return con

    # ------------------------------------------------------------- settings
    def _get(self, key: str, default: str) -> str:
        with self._conn() as con:
            row = con.execute("SELECT value FROM scanner_settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _set(self, key: str, value: str) -> None:
        with self._conn() as con:
            con.execute(
                "INSERT INTO scanner_settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    @property
    def watchlist(self) -> list[str]:
        raw = self._get("watchlist", self.settings.watchlist)
        return [t.strip().upper() for t in raw.split(",") if t.strip()]

    def set_watchlist(self, tickers: list[str]) -> None:
        self._set("watchlist", ",".join(dict.fromkeys(t.strip().upper() for t in tickers if t.strip())))

    @property
    def timeframe_min(self) -> int:
        return int(self._get("timeframe_min", str(self.settings.scan_timeframe_min)))

    def set_timeframe(self, minutes: int) -> None:
        if minutes not in TIMEFRAMES:
            raise ValueError(f"timeframe must be one of {TIMEFRAMES}")
        self._set("timeframe_min", str(minutes))

    @property
    def enabled(self) -> bool:
        return self._get("enabled", "1" if self.settings.scan_enabled else "0") == "1"

    def set_enabled(self, on: bool) -> None:
        self._set("enabled", "1" if on else "0")

    def recent_signals(self, limit: int = 30) -> list[dict]:
        with self._conn() as con:
            rows = con.execute("SELECT * FROM sent_signals ORDER BY sent_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def state(self) -> dict:
        return {
            "enabled": self.enabled,
            "watchlist": self.watchlist,
            "timeframe_min": self.timeframe_min,
            "timeframes": list(TIMEFRAMES),
            "pivot_period": self.settings.pivot_period,
            "rth_only": self.settings.scan_rth_only,
            "interval_sec": self.settings.scan_interval_sec,
            "last_scan": self.last_scan.isoformat(timespec="seconds") if self.last_scan else None,
            "last_error": self.last_error,
        }

    # -------------------------------------------------------------- dedupe
    def _claim(self, ticker: str, tf: int, sig: Signal) -> bool:
        """Atomically record the signal; True only for the caller that inserted it."""
        with self._conn() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO sent_signals(ticker, timeframe_min, kind, bar_time_ms, sent_at) VALUES(?,?,?,?,?)",
                (ticker, tf, sig.kind, sig.bar_time_ms, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
            return cur.rowcount == 1

    # ---------------------------------------------------------------- bars
    async def fetch_bars(self, ticker: str, tf: int, now_ms: int, since_ms: Optional[int] = None) -> list[Bar]:
        if since_ms is None:
            per_day = max(1, int(390 / tf))
            days = int(self.settings.scan_lookback_bars / per_day * 1.6) + 3
            start_ms = aligned_start_ms(now_ms - days * 86_400_000)
        else:
            # fetch from the session open before the last fed bar so windows stay aligned
            start_ms = aligned_start_ms(since_ms)
        bars = await self.client.get_bars(ticker, tf, "minute", start_ms, now_ms)
        bars = completed_bars(bars, tf, now_ms, self.settings.scan_rth_only, self.settings.scan_close_grace_sec * 1000)
        if since_ms is None:
            bars = bars[-self.settings.scan_lookback_bars:]
        return bars

    async def bars_for(self, ticker: str, tf: int, now_ms: Optional[int] = None) -> list[Bar]:
        """Completed bars for any timeframe (used by the flow engine for confirmation)."""
        return await self.fetch_bars(ticker, tf, now_ms or int(time.time() * 1000))

    def _max_age_ms(self, tf: int) -> int:
        return max(2 * tf * 60_000, 3 * self.settings.scan_interval_sec * 1000)

    async def scan_ticker(self, ticker: str, now_ms: Optional[int] = None, force_last: bool = False) -> list[Signal]:
        """Feed newly completed bars into the live indicator state.

        Returns the signals produced on bars that closed recently (candidates
        for dispatch, dedupe happens there). With force_last, returns the
        signals of the very last bar regardless of age or dedupe."""
        now_ms = now_ms or int(time.time() * 1000)
        tf = self.timeframe_min
        key = (ticker, tf, self.settings.pivot_period)
        st = self._stacks.get(key)
        if st is None:
            bars = await self.fetch_bars(ticker, tf, now_ms)
            st = ZonesStack(prd=self.settings.pivot_period)
        else:
            bars = await self.fetch_bars(ticker, tf, now_ms, since_ms=st.last_bar_ms)
        produced: list[Signal] = []
        for b in bars:
            if b.t <= st.last_bar_ms:
                continue
            produced.extend(st.update(b))
        if len(st.bars) < 2 * self.settings.pivot_period + 3:
            return []
        self._stacks[key] = st
        if force_last:
            return list(st.last_signals)
        span = tf * 60_000
        fresh, stale = [], 0
        for s in produced:
            if now_ms - (s.bar_time_ms + span) > self._max_age_ms(tf):
                stale += 1
            else:
                fresh.append(s)
        if stale:
            log.info("%s: %d signal(s) from older bars not sent (bootstrap/late scan)", ticker, stale)
        return fresh

    async def scan_once(self, now_ms: Optional[int] = None) -> int:
        sent = 0
        errors = 0
        for ticker in self.watchlist:
            try:
                for sig in await self.scan_ticker(ticker, now_ms):
                    if await self.dispatch(ticker, sig):
                        sent += 1
            except Exception as e:  # noqa: BLE001
                errors += 1
                self.last_error = f"{ticker}: {e}"
                log.exception("scan failed for %s", ticker)
        if not errors:
            self.last_error = None
        self.last_scan = datetime.now(timezone.utc)
        return sent

    async def dispatch(self, ticker: str, sig: Signal, force: bool = False) -> bool:
        """Select a contract for the signal and send it. Returns False if the
        signal was already sent (dedupe) and force is False."""
        from .notifier import format_result_ar

        tf = self.timeframe_min
        if not self._claim(ticker, tf, sig) and not force:
            return False
        bar_t = datetime.fromtimestamp(sig.bar_time_ms / 1000, tz=timezone.utc).astimezone(MARKET_TZ)
        head = (
            f"🔎 <b>الماسح الداخلي</b> | {html.escape(ticker)} | فريم {tf} دقيقة | "
            f"شمعة {bar_t.strftime('%Y-%m-%d %H:%M')} ET | إغلاق {sig.close:.2f}\n"
        )
        hold = 5 if tf >= 15 else 3
        try:
            result = await self.select_fn(
                ticker, sig.direction, hold, source_price=sig.close,
                target_price=sig.target, stop_underlying=sig.stop, signal=sig.kind,
            )
        except Exception as e:  # noqa: BLE001
            log.exception("selection failed for %s %s", ticker, sig.kind)
            await self.send_fn(
                head + f"⚠️ إشارة <b>{sig.kind}</b> ({'Call' if sig.direction == 'call' else 'Put'}) "
                f"هدف {sig.target:.2f} وقف {sig.stop:.2f}، لكن فشل اختيار العقد: {html.escape(str(e)[:200])}"
            )
            raise
        if self.tracker and result.picks and not result.indicative:
            try:
                self.tracker.record(result)
            except Exception:  # noqa: BLE001
                log.exception("tracker record failed")
        await self.send_fn(head + format_result_ar(result))
        return True

    async def loop(self) -> None:
        while True:
            try:
                if self.enabled:
                    status = await self.client.market_status()
                    # keep scanning a few minutes after the close so the last bar of the session is processed
                    if status == "open" or not self.settings.scan_rth_only or self._just_closed():
                        n = await self.scan_once()
                        if n:
                            log.info("scanner sent %d signal(s)", n)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("scanner loop error")
            await asyncio.sleep(self.settings.scan_interval_sec)

    @staticmethod
    def _just_closed() -> bool:
        t = datetime.now(MARKET_TZ)
        m = t.hour * 60 + t.minute
        return t.weekday() < 5 and 16 * 60 <= m < 16 * 60 + 5
