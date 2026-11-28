"""Stock runner scanner: finds low-float stocks exploding on volume (the
pattern behind "+50% / +100% in a day" alert groups) and plans an entry
with the Khairan Zones Stack on the stock's own intraday bars.

What the study of 15 advertised winners showed (Sep-Oct 2026, Massive data):
price $0.7-$27 (mostly < $10), free float 0.7M-18M shares, a single day
with 10x-1800x the 10-day average volume, usually a gap-up and a news
catalyst, the high +60%..+300% over the previous close, and in most cases
-20%..-40% within the next two sessions. The scanner therefore looks for
the same ingredients WHILE the move is in progress and attaches a plan
plus a blunt risk note.

Pipeline (every `runner_interval_sec` while the market is open, and in pre-market /
after-hours when RUNNER_EXTENDED_HOURS is on; one scan at a time, fully automatic):
  1. full-market snapshot (one request) -> cheap filter: price band, change
     vs previous close, day volume vs yesterday, dollar volume, near the high;
  2. per candidate (new today, not rejected earlier today): security type,
     Sharia activity screen, 10-day average volume, float, headlines;
  3. entry / take-profit / stop from the 5/15-minute and 2/3-minute bars;
  4. Telegram first, then SQLite (a failed send is retried next scan); the
     stock then stays on today's hot list and a demand-zone retest on the
     5-minute bars is sent once as a re-entry.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from . import sharia
from .config import Settings
from .flow import migrate_schema
from .massive_client import MarketData
from .models import Bar
from .plan import build_plan, format_plan_ar
from .scanner import aligned_start_ms, completed_bars
from .zones import ZonesStack

log = logging.getLogger(__name__)
MARKET_TZ = ZoneInfo("America/New_York")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runner_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runner_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    market_day TEXT NOT NULL,
    ticker TEXT NOT NULL,
    name TEXT,
    price REAL NOT NULL,
    prev_close REAL NOT NULL,
    change_pct REAL NOT NULL,
    day_high REAL,
    day_volume REAL,
    prev_volume REAL,
    avg_volume10 REAL,
    rvol10 REAL,
    dollar_volume REAL,
    free_float REAL,
    news TEXT NOT NULL DEFAULT '',
    plan_json TEXT NOT NULL DEFAULT '',
    entry REAL, tp REAL, stop REAL,
    kind TEXT NOT NULL DEFAULT 'breakout',
    sharia_status TEXT NOT NULL DEFAULT 'unknown',
    sharia_reason TEXT NOT NULL DEFAULT '',
    sector TEXT,
    net_debt_pct REAL,
    status TEXT NOT NULL DEFAULT 'open',
    last_price REAL,
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_runner_breakout ON runner_alerts(market_day, ticker) WHERE kind='breakout';
"""

# instruments that are never "a stock": warrants, rights, units, preferreds, funds, notes...
DENIED_TYPES = {"WARRANT", "RIGHT", "UNIT", "PFD", "ETF", "ETN", "ETV", "ETS", "FUND", "SP", "BOND", "ADRW", "ADRR", "LT", "INDEX", "BASKET", "OTHER"}


def _num(x) -> float:
    try:
        v = float(x or 0)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _finite(v: float, lo: float, hi: float, what: str) -> float:
    v = float(v)
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"{what} must be between {lo} and {hi}")
    return v


def prefilter(row: dict, s: Settings) -> Optional[dict]:
    """Cheap filter on one full-snapshot row. Returns a candidate dict or None."""
    t = row.get("ticker") or ""
    if not t or not t.isalpha() or len(t) > 5:
        return None  # dotted/odd symbols (ABC.U, ABC.WS); real warrants are caught by the type gate
    day = row.get("day") or {}
    prev = row.get("prevDay") or {}
    last = row.get("lastTrade") or {}
    minute = row.get("min") or {}
    price = _num(last.get("p")) or _num(minute.get("c")) or _num(day.get("c"))
    pc = _num(prev.get("c"))
    vol = _num(day.get("v"))
    pvol = _num(prev.get("v"))
    if price <= 0 or pc <= 0 or vol <= 0 or pvol <= 0:
        return None  # no session volume yet (pre-market / stale print) or no yesterday
    if not (s.runner_price_min <= price <= s.runner_price_max):
        return None
    chg = (price - pc) / pc * 100.0
    if chg < s.runner_min_change_pct:
        return None
    if vol < s.runner_min_rvol_prev * pvol:
        return None
    vwap = _num(day.get("vw")) or price
    if vol * vwap < s.runner_min_dollar_vol:
        return None
    high = max(_num(day.get("h")), price)
    if price < s.runner_near_high_pct * high:
        return None
    return {"ticker": t, "price": price, "prev_close": pc, "change_pct": chg, "day_volume": vol, "prev_volume": pvol,
            "day_high": high, "dollar_volume": vol * vwap}


class RunnerScanner:
    def __init__(self, settings: Settings, client: MarketData, send_fn: Callable[[str], Awaitable[None]], db_path: Optional[str] = None):
        self.settings = settings
        self.client = client
        self.send_fn = send_fn
        self.db_path = db_path or settings.tracker_db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as con:
            con.executescript(SCHEMA)
            migrate_schema(con, SCHEMA)
            self._cfg = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM runner_settings")}
        self._hot: dict[str, ZonesStack] = {}          # today's runners -> live 5m zone state (re-entry signals)
        self._hot_day: Optional[str] = None
        self._rejected: dict[str, str] = {}             # ticker -> reason, rejected today (not re-evaluated)
        self._lock = asyncio.Lock()
        self.running = False
        self.last_scan: Optional[datetime] = None
        self.last_error: Optional[str] = None
        self.stats = {"scanned": 0, "candidates": 0, "alerts": 0, "rejected": 0}
        self.candidates: list[dict] = []                # pre-filter matches of the last scan, with their verdict
        self.candidates_at: Optional[str] = None
        self.session = "unknown"                         # open | extended | closed | unknown (last loop check)
        self.active = False                              # the loop is scanning in the current session state
        self.next_scan_at: Optional[float] = None

    # ------------------------------------------------------------- storage
    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=5)
        con.row_factory = sqlite3.Row
        return con

    def _get(self, key: str, default: str) -> str:
        return self._cfg.get(key, default)

    def _set(self, key: str, value: str) -> None:
        self._cfg[key] = value
        with self._conn() as con:
            con.execute("INSERT INTO runner_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def _getf(self, key: str, default: float) -> float:
        try:
            v = float(self._get(key, str(default)))
        except ValueError:
            return default
        return v if math.isfinite(v) else default

    @property
    def enabled(self) -> bool:
        return self._get("enabled", "1" if self.settings.runner_enabled else "0") == "1"

    def set_enabled(self, on: bool) -> None:
        self._set("enabled", "1" if on else "0")

    @property
    def max_float(self) -> float:
        return self._getf("max_float", self.settings.runner_max_float)

    def set_max_float(self, v: float) -> None:
        self._set("max_float", str(_finite(v, 0, 5e9, "max_float")))

    @property
    def min_change_pct(self) -> float:
        return self._getf("min_change_pct", self.settings.runner_min_change_pct)

    def set_min_change_pct(self, v: float) -> None:
        self._set("min_change_pct", str(_finite(v, 1, 500, "min_change_pct")))

    @property
    def price_max(self) -> float:
        return self._getf("price_max", self.settings.runner_price_max)

    @property
    def price_min(self) -> float:
        return self._getf("price_min", self.settings.runner_price_min)

    def set_price_range(self, lo: float, hi: float) -> None:
        lo = _finite(lo, 0.01, 1_000, "price_min")
        hi = _finite(hi, 0.1, 10_000, "price_max")
        if lo >= hi:
            raise ValueError("price_min must be lower than price_max")
        self._set("price_min", str(lo))
        self._set("price_max", str(hi))

    def set_price_max(self, v: float) -> None:
        self.set_price_range(self.price_min, v)

    def set_price_min(self, v: float) -> None:
        self.set_price_range(v, self.price_max)

    @property
    def extended_hours(self) -> bool:
        return self._get("extended_hours", "1" if self.settings.runner_extended_hours else "0") == "1"

    def set_extended_hours(self, on: bool) -> None:
        self._set("extended_hours", "1" if on else "0")

    @property
    def sharia_mode(self) -> str:
        return self._get("sharia", self.settings.runner_sharia)

    def set_sharia_mode(self, v: str) -> None:
        if v not in ("off", "lenient", "strict"):
            raise ValueError("sharia mode must be off|lenient|strict")
        self._set("sharia", v)

    def list_alerts(self, limit: int = 50) -> list[dict]:
        with self._conn() as con:
            return [dict(r) for r in con.execute("SELECT * FROM runner_alerts ORDER BY id DESC LIMIT ?", (limit,))]

    def _alerted_today(self, day: str) -> set[str]:
        with self._conn() as con:
            return {r["ticker"] for r in con.execute("SELECT ticker FROM runner_alerts WHERE market_day=? AND kind='breakout'", (day,))}

    def _count_today(self, day: str) -> int:
        with self._conn() as con:
            return con.execute("SELECT COUNT(*) FROM runner_alerts WHERE market_day=? AND kind='breakout'", (day,)).fetchone()[0]

    def state(self) -> dict:
        return {
            "enabled": self.enabled, "running": self.running, "price_min": self.price_min, "price_max": self.price_max,
            "sharia": self.sharia_mode, "min_change_pct": self.min_change_pct, "min_rvol10": self.settings.runner_min_rvol10,
            "max_float": self.max_float, "near_high_pct": self.settings.runner_near_high_pct, "interval_sec": self.settings.runner_interval_sec,
            "hot": sorted(self._hot), "stats": dict(self.stats), "last_error": self.last_error,
            "last_scan": self.last_scan.isoformat(timespec="seconds") if self.last_scan else None,
            "extended_hours": self.extended_hours, "session": self.session, "active": self.active,
            "next_scan_in": max(0, int(self.next_scan_at - time.time())) if self.next_scan_at else None,
            "max_alerts_per_day": self.settings.runner_max_alerts_per_day,
            "candidates": self.candidates, "candidates_at": self.candidates_at,
        }

    # ---------------------------------------------------------------- bars
    async def stock_bars(self, ticker: str, tf: int, now_ms: int, days: int = 10) -> list[Bar]:
        start_ms = aligned_start_ms(now_ms - days * 86_400_000)
        bars = await self.client.get_bars(ticker, tf, "minute", start_ms, now_ms)
        return completed_bars(bars, tf, now_ms, rth_only=False, grace_ms=0)

    async def avg_volume10(self, ticker: str) -> tuple[Optional[float], Optional[float]]:
        """(10-day average volume excluding today, 10-day high) from daily bars."""
        bars = await self.client.get_daily_bars(ticker, days=15)
        today = datetime.now(MARKET_TZ).date()
        hist = [b for b in bars if b.day < today][-10:]
        if not hist:
            return None, None
        return sum(b.v for b in hist) / len(hist), max(b.h for b in hist)

    async def _seed_hot(self, ticker: str, now_ms: int) -> None:
        st = ZonesStack(prd=self.settings.pivot_period)
        try:
            for b in await self.stock_bars(ticker, 5, now_ms):
                st.update(b)
        except Exception as e:  # noqa: BLE001
            log.warning("hot seed failed for %s: %s", ticker, e)
        self._hot[ticker] = st

    async def _roll_day(self, day: str, now_ms: int) -> None:
        """New market day: reset memory; on a restart rebuild today's hot list from the journal."""
        if self._hot_day == day:
            return
        self._hot.clear()
        self._rejected.clear()
        self._hot_day = day
        for t in self._alerted_today(day):
            await self._seed_hot(t, now_ms)

    # ---------------------------------------------------------------- scan
    async def scan_once(self, now_ms: Optional[int] = None) -> int:
        if self._lock.locked():
            return 0
        async with self._lock:
            self.running = True
            try:
                return await self._scan(now_ms or int(time.time() * 1000))
            finally:
                self.running = False

    async def _scan(self, now_ms: int) -> int:
        day = datetime.now(MARKET_TZ).date().isoformat()
        await self._roll_day(day, now_ms)
        s = self.settings
        errors = 0
        sent = 0
        try:
            rows = await self.client.get_full_snapshot(include_otc=s.runner_include_otc)
        except Exception as e:  # noqa: BLE001
            self.last_error = f"snapshot: {e}"
            log.exception("runner snapshot failed")
            self.last_scan = datetime.now(timezone.utc)
            return 0
        self.stats["scanned"] = len(rows)
        cfg = s.model_copy(update={"runner_price_max": self.price_max, "runner_price_min": self.price_min,
                                   "runner_min_change_pct": self.min_change_pct})
        cands = [c for c in (prefilter(r, cfg) for r in rows) if c]
        cands.sort(key=lambda c: c["dollar_volume"], reverse=True)
        self.stats["candidates"] = len(cands)
        already = self._alerted_today(day)
        failed: dict[str, str] = {}
        capped = False
        for c in cands:
            t = c["ticker"]
            if t in already or t in self._rejected:
                continue
            if self._count_today(day) >= s.runner_max_alerts_per_day:
                capped = True
                break
            try:
                if await self.evaluate(c, day, now_ms):
                    sent += 1
                    already.add(t)
            except Exception as e:  # noqa: BLE001
                errors += 1
                failed[t] = str(e)[:160]
                self.last_error = f"{t}: {e}"
                log.exception("runner evaluate failed for %s", t)
        # what the dashboard shows between alerts: every pre-filter match and why it was (not) sent
        view = []
        for c in cands[:40]:
            t = c["ticker"]
            if t in already:
                status, why = "alerted", "أُرسل تنبيه اليوم"
            elif t in self._rejected:
                status, why = "rejected", self._rejected[t]
            elif t in failed:
                status, why = "error", failed[t]
            elif capped:
                status, why = "pending", f"بلغ الحد اليومي ({s.runner_max_alerts_per_day} تنبيهاً)"
            else:
                status, why = "pending", "لم يُقيَّم بعد (فشل الإرسال؟ يُعاد في الفحص التالي)"
            view.append({**c, "status": status, "why": why})
        self.candidates = view
        self.candidates_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            sent += await self.check_reentries(now_ms, day)
        except Exception as e:  # noqa: BLE001
            errors += 1
            self.last_error = f"reentry: {e}"
            log.exception("runner re-entry check failed")
        if not errors:
            self.last_error = None
        self.last_scan = datetime.now(timezone.utc)
        return sent

    async def evaluate(self, c: dict, day: str, now_ms: int) -> bool:
        s = self.settings
        t = c["ticker"]
        reasons: list[str] = []
        details = await self.client.get_ticker_details(t)
        name = (details or {}).get("name") or ""
        typ = (details or {}).get("type")
        if typ and typ.upper() in DENIED_TYPES:
            reasons.append(f"ليس سهماً ({typ})")
        sh = sharia.screen(details)
        if not sharia.passes(sh["status"], self.sharia_mode):
            reasons.append(f"الفحص الشرعي للنشاط: {sh['label']}" + (f" ({sh['reasons'][0]})" if sh["reasons"] else ""))
        avg10, hi10 = await self.avg_volume10(t)
        rvol10 = (c["day_volume"] / avg10) if avg10 else None
        if rvol10 is not None and rvol10 < s.runner_min_rvol10:
            reasons.append(f"الحجم النسبي {rvol10:.1f}× أقل من {s.runner_min_rvol10:.0f}×")
        fl = await self.client.get_float(t)
        free_float = _num((fl or {}).get("free_float")) or None
        if self.max_float and free_float and free_float > self.max_float:
            reasons.append(f"التعويم {free_float / 1e6:.1f}M أكبر من الحد {self.max_float / 1e6:.0f}M")
        if reasons:
            self.stats["rejected"] += 1
            self._rejected[t] = "; ".join(reasons)
            log.info("runner rejected %s: %s", t, "; ".join(reasons))
            return False
        net_debt_pct = None
        ratios = await self.client.get_ratios(t)
        if ratios:
            mcap, ev = _num(ratios.get("market_cap")), _num(ratios.get("enterprise_value"))
            if mcap > 0 and ev > 0:
                net_debt_pct = max(0.0, (ev - mcap) / mcap * 100.0)
        since = (datetime.now(timezone.utc) - timedelta(hours=36)).isoformat(timespec="seconds").replace("+00:00", "Z")
        news = await self.client.get_news(t, since, limit=3)
        heads = [f"{(n.get('publisher') or {}).get('name', '')}: {n.get('title', '')}" for n in news]

        async def bars_fn(sym: str, tf: int) -> list[Bar]:
            return await self.stock_bars(sym, tf, now_ms)

        plan = await build_plan(bars_fn, t, c["price"], s.runner_entry_tfs_list, s.runner_tp_tfs_list, s.pivot_period,
                                s.flow_target_pct, s.flow_drop_pct)
        row = dict(
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), market_day=day, ticker=t, name=name,
            price=c["price"], prev_close=c["prev_close"], change_pct=c["change_pct"], day_high=c["day_high"],
            day_volume=c["day_volume"], prev_volume=c["prev_volume"], avg_volume10=avg10, rvol10=rvol10,
            dollar_volume=c["dollar_volume"], free_float=free_float, news=json.dumps(heads, ensure_ascii=False),
            plan_json=json.dumps(plan, ensure_ascii=False), entry=plan.get("entry"), tp=plan.get("tp"), stop=plan.get("stop"),
            kind="breakout", last_price=c["price"], sharia_status=sh["status"], sharia_reason="; ".join(sh["reasons"]),
            sector=sh.get("sic_description"), net_debt_pct=net_debt_pct,
        )
        # deliver first; journal only a delivered alert (a failed send is retried next scan)
        await self.send_fn(self.format_alert(row, plan, heads, hi10, sh, net_debt_pct))
        with self._conn() as con:
            cols = ", ".join(row); qs = ", ".join("?" * len(row))
            cur = con.execute(f"INSERT OR IGNORE INTO runner_alerts ({cols}) VALUES ({qs})", list(row.values()))
            inserted = cur.rowcount == 1
        if inserted:
            self.stats["alerts"] += 1
            await self._seed_hot(t, now_ms)
        return inserted

    async def check_reentries(self, now_ms: int, day: str) -> int:
        sent = 0
        for t, st in list(self._hot.items()):
            bars = await self.stock_bars(t, 5, now_ms, days=3)
            sigs = []
            for b in bars:
                if b.t > st.last_bar_ms:
                    sigs.extend(st.update(b))
            for sig in sigs:
                if sig.kind != "demand_retest":
                    continue
                await self.send_fn(
                    f"🔁 <b>دخول ثانٍ محتمل | {html.escape(t)}</b> | إعادة اختبار منطقة طلب على فريم 5د\n"
                    f"السعر {sig.close:.2f}$ | 🎯 الخط الأخضر {sig.target:.2f}$ | 🛑 قاع المنطقة {sig.stop:.2f}$"
                )
                row = dict(created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), market_day=day, ticker=t,
                           price=sig.close, prev_close=0.0, change_pct=0.0, entry=sig.close, tp=sig.target, stop=sig.stop,
                           kind="reentry", last_price=sig.close)
                with self._conn() as con:
                    cols = ", ".join(row); qs = ", ".join("?" * len(row))
                    con.execute(f"INSERT INTO runner_alerts ({cols}) VALUES ({qs})", list(row.values()))
                sent += 1
        return sent

    def _should_scan(self, session: str) -> bool:
        return self.enabled and (session == "open" or (session == "extended" and self.extended_hours))

    async def loop(self) -> None:
        """Fully automatic: a market-wide scan every interval during the session (and extended hours when enabled)."""
        while True:
            try:
                self.session = await self.client.market_session()
                self.active = self._should_scan(self.session)
                if self.active:
                    n = await self.scan_once()
                    if n:
                        log.info("runner scanner sent %d alert(s)", n)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("runner loop error")
            self.next_scan_at = time.time() + self.settings.runner_interval_sec
            await asyncio.sleep(self.settings.runner_interval_sec)

    # -------------------------------------------------------------- format
    def format_alert(self, row: dict, plan: dict, heads: list[str], hi10: Optional[float],
                     sh: Optional[dict] = None, net_debt_pct: Optional[float] = None) -> str:
        s = self.settings
        fl = row.get("free_float")
        lines = [
            f"🚀 <b>سهم متفجر | {html.escape(row['ticker'])}</b>" + (f" — {html.escape(row['name'][:40])}" if row.get("name") else ""),
            f"السعر <b>{row['price']:.2f}$</b> ({row['change_pct']:+.0f}% من إغلاق أمس {row['prev_close']:.2f}) | أعلى اليوم {row['day_high']:.2f}"
            + (f" | كسر أعلى 10 أيام ({hi10:.2f})" if hi10 and row["price"] > hi10 else ""),
            f"الحجم {row['day_volume'] / 1e6:.1f}M" + (f" = {row['rvol10']:.0f}× متوسط 10 أيام" if row.get("rvol10") else "")
            + f" | سيولة {row['dollar_volume'] / 1e6:.1f}M$" + (f" | التعويم {fl / 1e6:.1f}M سهم" if fl else " | التعويم غير متاح"),
        ]
        if sh:
            lines.append(sharia.format_line({**sh, "reasons": [html.escape(r) for r in sh["reasons"]],
                                             "sic_description": html.escape(sh["sic_description"] or "") or None}, net_debt_pct))
        if heads:
            lines.append("📰 " + " | ".join(html.escape(h)[:120] for h in heads[:2]))
        else:
            lines.append("📰 لا خبر مسجل خلال 36 ساعة (حركة بلا محفّز معلن = أعلى خطورة)")
        lines.extend(format_plan_ar(plan, s.flow_target_pct, s.flow_drop_pct, s.runner_entry_tfs_list, s.runner_tp_tfs_list, "السعر الحالي"))
        lines.append("⚠️ أسهم التعويم المنخفض تهبط 20–40% في اليوم التالي في أغلب الحالات المدروسة؛ لا تطارد السعر بعيداً عن منطقة الدخول.")
        return "\n".join(lines)
