"""Options-flow engine: detect large NEW buying in option contracts from the
real-time trade stream, confirm the direction with the Khairan Zones Stack
state of the underlying on 15/30/60-minute bars, and monitor alerted
contracts tick by tick for money leaving.

Classification heuristics (the tape does not say whether a trade opens or
closes, so these are the conventions used by unusual-options-activity desks):
  * side     : price >= ask -> buy at the ask; price <= bid -> sell at the bid;
               otherwise above/below mid. Judged per leg against the quote in
               force just before that leg (live Q stream when available).
  * opening  : size > open interest        -> "confirmed" (cannot be a close);
               today's volume > open interest -> "likely"; OI missing/0 -> unknown.
  * sweep    : trades of the same contract within a short window are merged
               into one cluster and judged on the cluster premium.
  * spreads  : legs carrying multi-leg / stock-tied condition codes are not
               directional buying and are rejected.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Literal, Optional
from zoneinfo import ZoneInfo

from .config import Settings
from .massive_client import MarketData
from . import sharia
from .models import Bar, Contract
from .plan import build_plan, format_plan_ar
from .scanner import aligned_start_ms, completed_bars
from .zones import ZonesStack

log = logging.getLogger(__name__)
MARKET_TZ = ZoneInfo("America/New_York")

Side = Literal["buy_ask", "sell_bid", "above_mid", "below_mid", "unknown"]
Opening = Literal["confirmed", "likely", "unknown"]
Bias = Literal["bullish", "bearish", "neutral"]

# Polygon/Massive options trade conditions 232-247: multi-leg (spread/combo)
# and stock-option (buy-write/collar/conversion) executions.
MULTI_LEG_CONDITIONS = frozenset(range(232, 248))

SCHEMA = """
CREATE TABLE IF NOT EXISTS flow_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flow_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    contract TEXT NOT NULL,
    underlying TEXT NOT NULL,
    direction TEXT NOT NULL,
    strike REAL NOT NULL,
    expiration TEXT NOT NULL,
    dte INTEGER NOT NULL,
    premium REAL NOT NULL,
    size INTEGER NOT NULL,
    trades INTEGER NOT NULL,
    price REAL NOT NULL,
    bid REAL, ask REAL,
    side TEXT NOT NULL,
    opening TEXT NOT NULL,
    open_interest INTEGER,
    day_volume INTEGER,
    underlying_price REAL,
    delta REAL, iv REAL,
    bias_json TEXT NOT NULL,
    agree INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    reasons TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'monitoring',
    last_price REAL,
    bought_premium REAL NOT NULL DEFAULT 0,
    sold_premium REAL NOT NULL DEFAULT 0,
    exit_alerted INTEGER NOT NULL DEFAULT 0,
    drop_alerted INTEGER NOT NULL DEFAULT 0,
    target_alerted INTEGER NOT NULL DEFAULT 0,
    oi_at_alert INTEGER,
    oi_confirmed INTEGER,
    plan_json TEXT NOT NULL DEFAULT '',
    tp_price REAL,
    stop_price REAL,
    sharia_status TEXT NOT NULL DEFAULT 'unknown',
    sharia_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS flow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL
);
"""


def migrate_schema(con: sqlite3.Connection, schema: str) -> None:
    """CREATE TABLE IF NOT EXISTS never adds columns; parse the schema and ALTER the rest in."""
    import re
    for stmt in schema.split(";"):
        m = re.search(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*)\)", stmt, flags=re.S)
        if not m:
            continue
        table, body = m.group(1), m.group(2)
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if not have:
            continue
        for part in body.split(","):
            part = " ".join(part.split())
            if not part or part.upper().startswith(("PRIMARY KEY", "UNIQUE", "FOREIGN")):
                continue
            name = part.split()[0]
            if name in have:
                continue
            ddl = part[len(name):].strip()
            if "PRIMARY KEY" in ddl.upper():
                continue
            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            have.add(name)
            log.info("migrated %s: added column %s", table, name)


# ----------------------------------------------------------------- parsing
@dataclass
class Trade:
    sym: str            # O:NVDA261120C00215000
    price: float
    size: int
    ts_ms: int
    exchange: int = 0
    conditions: list[int] = field(default_factory=list)
    seq: Optional[int] = None
    quote: Optional[tuple[float, float]] = None     # (bid, ask) in force when the trade arrived

    @property
    def premium(self) -> float:
        return self.price * self.size * 100.0

    @property
    def is_multi_leg(self) -> bool:
        return any(c in MULTI_LEG_CONDITIONS for c in self.conditions)

    @classmethod
    def from_ws(cls, m: dict) -> Optional["Trade"]:
        if m.get("ev") != "T" or not str(m.get("sym", "")).startswith("O:"):
            return None
        try:
            return cls(
                sym=m["sym"], price=float(m["p"]), size=int(m["s"]), ts_ms=int(m["t"]),
                exchange=int(m.get("x") or 0), conditions=[int(c) for c in (m.get("c") or [])], seq=m.get("q"),
            )
        except (KeyError, TypeError, ValueError):
            return None


def parse_occ(sym: str) -> Optional[tuple[str, date, str, float]]:
    """O:NVDA261120C00215000 -> ("NVDA", 2026-11-20, "call", 215.0)"""
    body = sym.split(":", 1)[-1]
    if len(body) < 16:
        return None
    tail, root = body[-15:], body[:-15]
    try:
        exp = date(2000 + int(tail[0:2]), int(tail[2:4]), int(tail[4:6]))
        cp = "call" if tail[6] == "C" else "put" if tail[6] == "P" else None
        strike = int(tail[7:]) / 1000.0
    except ValueError:
        return None
    if cp is None or not root:
        return None
    return root, exp, cp, strike


def occ_root(ticker: str) -> str:
    """Share-class tickers (BRK.B, BF.B) appear in OCC option symbols without the separator (BRKB, BFB)."""
    return re.sub(r"[^A-Z0-9]", "", ticker.upper())


def classify_side(price: float, bid: Optional[float], ask: Optional[float]) -> Side:
    if not bid or not ask or ask <= 0 or bid < 0 or ask < bid:
        return "unknown"
    if price >= ask:
        return "buy_ask"
    if price <= bid:
        return "sell_bid"
    mid = (bid + ask) / 2
    return "above_mid" if price > mid else "below_mid"


def classify_opening(size: int, open_interest: Optional[int], day_volume: Optional[int]) -> Opening:
    """OI missing or zero cannot prove anything (new listing / stale OI feed)."""
    if not open_interest or open_interest <= 0:
        return "unknown"
    if size > open_interest:
        return "confirmed"
    if day_volume is not None and day_volume > open_interest:
        return "likely"
    return "unknown"


# --------------------------------------------------------------- zone bias
def zone_bias(st: ZonesStack) -> tuple[Bias, str]:
    """Direction implied by the indicator state at the last bar: the most recent
    intact zone decides (demand -> bullish, supply -> bearish)."""
    if not st.bars:
        return "neutral", "لا بيانات"
    d = st.demand[-1] if st.demand else None
    s = st.supply[-1] if st.supply else None
    if d is None and s is None:
        return "neutral", "لا مناطق"
    if d is not None and (s is None or d.created_bar >= s.created_bar):
        return "bullish", f"منطقة طلب {d.bottom:.2f}–{d.top:.2f} هدف {d.target:.2f}"
    return "bearish", f"منطقة عرض {s.bottom:.2f}–{s.top:.2f} هدف {s.target:.2f}"


# ------------------------------------------------------------------ engine
@dataclass
class Cluster:
    trades: list[Trade]
    first_ts: float
    task: Optional[asyncio.Task] = None


SendFn = Callable[[str], Awaitable[None]]
SubFn = Callable[[str], Awaitable[None]]


class FlowEngine:
    def __init__(
        self,
        settings: Settings,
        client: MarketData,
        send_fn: SendFn,
        bars_fn: Callable[[str, int, int], Awaitable[list[Bar]]],
        db_path: Optional[str] = None,
        watchlist_fn: Optional[Callable[[], list[str]]] = None,
        subscribe_fn: Optional[SubFn] = None,
        unsubscribe_fn: Optional[SubFn] = None,
    ):
        self.settings = settings
        self.client = client
        self.send_fn = send_fn
        self.bars_fn = bars_fn
        self.watchlist_fn = watchlist_fn
        self.subscribe_fn = subscribe_fn
        self.unsubscribe_fn = unsubscribe_fn
        self.db_path = db_path or settings.tracker_db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as con:
            con.executescript(SCHEMA)
            self._migrate(con)
        self._cfg: dict[str, str] = {}
        self._load_cfg()
        self.today_fn: Callable[[], date] = lambda: datetime.now(MARKET_TZ).date()
        # universe "megacap": every company at/above min_mcap that passes the Sharia activity screen
        self.megacap: list[dict] = []
        self.megacap_excluded: list[dict] = []
        self.megacap_roots: set[str] = set()
        self.megacap_at: Optional[str] = None
        self.megacap_error: Optional[str] = None
        self.megacap_refreshing = False
        self._megacap_key: Optional[tuple[float, str]] = None
        self._load_megacap()
        self._clusters: dict[str, Cluster] = {}
        self._seen: dict[tuple, float] = {}
        self._seen_n = 0
        self._quotes: dict[str, tuple[float, float, int]] = {}                 # sym -> (bid, ask, ts_ms)
        self._quote_hist: dict[str, list[tuple[int, float, float]]] = {}       # sym -> [(ts_ms, bid, ask)]
        self._bias_cache: dict[tuple[str, int], tuple[float, Bias, str]] = {}
        self._bg: set[asyncio.Task] = set()
        self._sym_locks: dict[str, asyncio.Lock] = {}
        self.monitored: dict[str, int] = {}
        self.stats = {"trades": 0, "big": 0, "alerts": 0, "rejected": 0, "added": 0}
        self.last_error: Optional[str] = None
        self.connected = False
        self._load_monitored()

    # ------------------------------------------------------------ storage
    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=5)
        con.row_factory = sqlite3.Row
        return con

    def _migrate(self, con: sqlite3.Connection) -> None:
        """Add any column present in SCHEMA but missing from an older database."""
        migrate_schema(con, SCHEMA)

    def _load_cfg(self) -> None:
        with self._conn() as con:
            self._cfg = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM flow_settings")}
        if "universe_v2" not in self._cfg:
            # Older dashboards persisted universe="all" on every save. The product default is now the
            # Sharia-screened mega-cap list; applied once so that a later explicit choice sticks.
            if self._cfg.get("universe") == "all" and self.settings.flow_universe == "megacap":
                self._set("universe", "megacap")
            self._set("universe_v2", "1")

    def _get(self, key: str, default: str) -> str:
        return self._cfg.get(key, default)

    def _set(self, key: str, value: str) -> None:
        self._cfg[key] = value
        with self._conn() as con:
            con.execute("INSERT INTO flow_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    @property
    def enabled(self) -> bool:
        return self._get("enabled", "1" if self.settings.flow_enabled else "0") == "1"

    def set_enabled(self, on: bool) -> None:
        self._set("enabled", "1" if on else "0")

    @property
    def min_premium(self) -> float:
        return float(self._get("min_premium", str(self.settings.flow_min_premium)))

    def set_min_premium(self, v: float) -> None:
        v = float(v)
        if not math.isfinite(v) or v < 10_000 or v > 1e9:
            raise ValueError("min premium must be between 10,000 and 1,000,000,000")
        self._set("min_premium", str(v))

    @property
    def universe(self) -> str:
        return self._get("universe", self.settings.flow_universe)

    def set_universe(self, v: str) -> None:
        if v not in ("megacap", "all", "watchlist"):
            raise ValueError("universe must be megacap|all|watchlist")
        self._set("universe", v)

    @property
    def min_mcap(self) -> float:
        try:
            v = float(self._get("min_mcap", str(self.settings.flow_min_mcap)))
        except ValueError:
            return self.settings.flow_min_mcap
        return v if math.isfinite(v) and v > 0 else self.settings.flow_min_mcap

    def set_min_mcap(self, v: float) -> None:
        v = float(v)
        if not math.isfinite(v) or v < 1e9 or v > 1e14:
            raise ValueError("min market cap must be between 1 billion and 100 trillion dollars")
        self._set("min_mcap", str(v))

    @property
    def universe_sharia_mode(self) -> str:
        """The mega-cap list always drops prohibited activities; strict also drops doubtful/unknown."""
        return "strict" if self.sharia_mode == "strict" else "lenient"

    def in_universe(self, root: str) -> bool:
        u = self.universe
        if u == "watchlist":
            return not self.watchlist_fn or root in self.watchlist_fn()
        if u == "megacap":
            return root in self.megacap_roots
        return True

    # ------------------------------------------------------------ universe
    def _load_megacap(self) -> None:
        raw = self._get("megacap_json", "")
        if not raw:
            return
        try:
            data = json.loads(raw)
            self.megacap = list(data.get("included") or [])
            self.megacap_excluded = list(data.get("excluded") or [])
            self.megacap_at = data.get("at")
            key = data.get("key")
            self._megacap_key = (float(key[0]), str(key[1])) if key else None
        except (ValueError, TypeError, IndexError, AttributeError) as e:
            log.warning("stored megacap list unreadable: %s", e)
            self.megacap, self.megacap_excluded, self.megacap_at, self._megacap_key = [], [], None, None
        self.megacap_roots = {r["root"] for r in self.megacap if isinstance(r, dict) and r.get("root")}

    def _save_megacap(self) -> None:
        self._set("megacap_json", json.dumps({"at": self.megacap_at, "key": list(self._megacap_key or ()),
                                              "included": self.megacap, "excluded": self.megacap_excluded}, ensure_ascii=False))

    def megacap_stale(self) -> bool:
        if not self.megacap_at or self._megacap_key != (self.min_mcap, self.universe_sharia_mode):
            return True
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(self.megacap_at)
        except ValueError:
            return True
        return age.total_seconds() > self.settings.flow_universe_refresh_hours * 3600

    def kick_refresh(self, force: bool = False) -> bool:
        """Rebuild the mega-cap list in the background (needs a running event loop). Returns True when started."""
        if self.megacap_refreshing or (not force and (self.universe != "megacap" or not self.megacap_stale())):
            return False
        self.megacap_refreshing = True          # claimed synchronously so two kicks never run two rebuilds
        self._spawn(self._refresh_megacap(), "universe refresh")
        return True

    async def refresh_megacap(self) -> bool:
        """Every company with market cap >= min_mcap (Massive ratios dataset) screened for Sharia activity.
        The previous list is kept when the rebuild fails."""
        if self.megacap_refreshing:
            return False
        self.megacap_refreshing = True
        return await self._refresh_megacap()

    async def _refresh_megacap(self) -> bool:
        try:
            min_mcap, mode = self.min_mcap, self.universe_sharia_mode
            rows = await self.client.list_megacaps(min_mcap)
            if not rows:
                raise RuntimeError("Massive returned no companies above the market-cap threshold")
            sem = asyncio.Semaphore(8)

            async def one(r: dict) -> dict:
                async with sem:
                    try:
                        details = await self.client.get_ticker_details(r["ticker"])
                    except Exception as e:  # noqa: BLE001
                        log.info("details failed for %s: %s", r["ticker"], e)
                        details = None
                sh = sharia.screen(details)
                return {"ticker": r["ticker"], "root": occ_root(r["ticker"]),
                        "name": (details or {}).get("name") or r.get("name") or "", "market_cap": float(r["market_cap"]),
                        "sharia": sh["status"], "label": sh["label"], "reason": "; ".join(sh["reasons"]),
                        "sector": sh.get("sic_description")}

            items = sorted(await asyncio.gather(*(one(r) for r in rows)), key=lambda i: -i["market_cap"])
            self.megacap = [i for i in items if sharia.passes(i["sharia"], mode)]
            self.megacap_excluded = [i for i in items if not sharia.passes(i["sharia"], mode)]
            self.megacap_roots = {i["root"] for i in self.megacap}
            self.megacap_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.megacap_error = None
            self._megacap_key = (min_mcap, mode)
            self._save_megacap()
            log.info("megacap universe: %d kept, %d excluded (cap >= %.0fB, %s)",
                     len(self.megacap), len(self.megacap_excluded), min_mcap / 1e9, mode)
            return True
        except Exception as e:  # noqa: BLE001
            self.megacap_error = str(e)[:300]
            log.exception("megacap refresh failed")
            return False
        finally:
            self.megacap_refreshing = False

    async def universe_loop(self) -> None:
        """Keep the mega-cap list fresh: at startup, when the threshold or mode changes, and every refresh interval."""
        while True:
            delay = 60
            try:
                if self.universe == "megacap" and self.megacap_stale() and not self.megacap_refreshing:
                    if not await self.refresh_megacap():
                        delay = 300
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("universe loop error")
                delay = 300
            await asyncio.sleep(delay)

    def universe_info(self) -> dict:
        return {"mode": self.universe, "min_mcap": self.min_mcap, "sharia": self.universe_sharia_mode, "at": self.megacap_at,
                "error": self.megacap_error, "refreshing": self.megacap_refreshing, "stale": self.megacap_stale(),
                "included": self.megacap, "excluded": self.megacap_excluded}

    @property
    def sharia_mode(self) -> str:
        return self._get("sharia", self.settings.flow_sharia)

    def set_sharia_mode(self, v: str) -> None:
        if v not in ("off", "lenient", "strict"):
            raise ValueError("sharia mode must be off|lenient|strict")
        self._set("sharia", v)

    @property
    def min_agree(self) -> int:
        n = len(self.settings.flow_timeframes_list)
        return max(1, min(n, int(self._get("min_agree", str(self.settings.flow_min_agree)))))

    def set_min_agree(self, v: int) -> None:
        n = len(self.settings.flow_timeframes_list)
        if not 1 <= int(v) <= n:
            raise ValueError(f"min_agree must be 1..{n}")
        self._set("min_agree", str(int(v)))

    def _load_monitored(self) -> None:
        with self._conn() as con:
            rows = con.execute("SELECT id, contract FROM flow_alerts WHERE status='monitoring'").fetchall()
        self.monitored = {r["contract"]: r["id"] for r in rows}

    def list_alerts(self, limit: int = 50) -> list[dict]:
        """Monitored contracts first (always all of them), then the most recent others."""
        with self._conn() as con:
            mon = [dict(r) for r in con.execute("SELECT * FROM flow_alerts WHERE status='monitoring' ORDER BY id DESC")]
            rest = [dict(r) for r in con.execute("SELECT * FROM flow_alerts WHERE status<>'monitoring' ORDER BY id DESC LIMIT ?", (limit,))]
        return mon + rest[: max(0, limit - len(mon))]

    def list_events(self, alert_id: Optional[int] = None, limit: int = 50) -> list[dict]:
        with self._conn() as con:
            if alert_id:
                rows = con.execute("SELECT * FROM flow_events WHERE alert_id=? ORDER BY id DESC LIMIT ?", (alert_id, limit))
            else:
                rows = con.execute("SELECT * FROM flow_events ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    def _event(self, alert_id: int, kind: str, text: str) -> None:
        with self._conn() as con:
            con.execute("INSERT INTO flow_events(alert_id, created_at, kind, text) VALUES(?,?,?,?)",
                        (alert_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), kind, text))

    def stop_monitoring(self, alert_id: int, status: str = "closed") -> bool:
        """Stop following a contract. Returns False if it was not being monitored."""
        with self._conn() as con:
            row = con.execute("SELECT contract FROM flow_alerts WHERE id=? AND status='monitoring'", (alert_id,)).fetchone()
            if not row:
                return False
            con.execute("UPDATE flow_alerts SET status=?, updated_at=? WHERE id=?",
                        (status, datetime.now(timezone.utc).isoformat(timespec="seconds"), alert_id))
        sym = row["contract"]
        self.monitored.pop(sym, None)
        if sym not in self._clusters:
            self._quotes.pop(sym, None)
            self._quote_hist.pop(sym, None)
            if self.unsubscribe_fn:
                self._spawn(self.unsubscribe_fn(f"Q.{sym}"), "unsubscribe")
        return True

    def state(self) -> dict:
        return {
            "enabled": self.enabled, "connected": self.connected, "min_premium": self.min_premium,
            "universe": self.universe, "min_agree": self.min_agree, "timeframes": list(self.settings.flow_timeframes_list),
            "monitored": len(self.monitored), "stats": dict(self.stats), "last_error": self.last_error, "sharia": self.sharia_mode,
            "min_mcap": self.min_mcap, "universe_size": len(self.megacap), "universe_excluded": len(self.megacap_excluded),
            "universe_at": self.megacap_at, "universe_error": self.megacap_error, "universe_refreshing": self.megacap_refreshing,
            "exit_pct": self.settings.flow_exit_pct, "drop_pct": self.settings.flow_drop_pct,
            "exit_single_min": self.settings.flow_exit_single_min, "monitor_min_trade": self.settings.flow_monitor_min_trade,
        }

    # ------------------------------------------------------------- helpers
    def _spawn(self, coro, what: str) -> None:
        """Run a coroutine in the background without blocking the stream reader."""
        async def _go():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{what}: {e}"
                log.warning("flow %s failed: %s", what, e)
        t = asyncio.create_task(_go())
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    def _send_bg(self, text: str) -> None:
        self._spawn(self.send_fn(text), "send")

    def _quote_before(self, sym: str, ts_ms: int) -> Optional[tuple[float, float]]:
        """Quote in force just before ts_ms (history is kept sorted by ts).
        Falls back to the earliest later quote when none precedes the trade."""
        hist = self._quote_hist.get(sym)
        if not hist:
            return None
        best = None
        for ts, bid, ask in hist:
            if ts <= ts_ms:
                best = (bid, ask)
            else:
                break
        return best or (hist[0][1], hist[0][2])

    def _has_pre_trade_quote(self, sym: str, ts_ms: int) -> bool:
        hist = self._quote_hist.get(sym)
        return bool(hist) and hist[0][0] <= ts_ms

    def _leg_quote(self, sym: str, t: Trade, fallback: Optional[tuple[float, float]]) -> Optional[tuple[float, float]]:
        if t.quote:
            return t.quote
        if self._has_pre_trade_quote(sym, t.ts_ms):
            return self._quote_before(sym, t.ts_ms)
        hist = self._quote_hist.get(sym)
        if hist and 0 <= hist[0][0] - t.ts_ms <= 1000:      # first live quote within 1s after the leg
            return (hist[0][1], hist[0][2])
        return fallback

    def _leg_side(self, sym: str, t: Trade, fallback: Optional[tuple[float, float]]) -> Side:
        q = self._leg_quote(sym, t, fallback)
        return classify_side(t.price, q[0], q[1]) if q else "unknown"

    def cluster_side(self, sym: str, trades: list[Trade], fallback: Optional[tuple[float, float]]) -> Side:
        """Per-leg verdict is authoritative: >= 60% of premium on the buy side -> buy,
        >= 60% on the sell side -> sell; otherwise the VWAP against the pre-trade quote."""
        total = sum(t.premium for t in trades) or 1.0
        buy = sum(t.premium for t in trades if self._leg_side(sym, t, fallback) in ("buy_ask", "above_mid"))
        sell = sum(t.premium for t in trades if self._leg_side(sym, t, fallback) == "sell_bid")
        if buy >= 0.6 * total:
            return "buy_ask" if any(self._leg_side(sym, t, fallback) == "buy_ask" for t in trades) else "above_mid"
        if sell >= 0.6 * total:
            return "sell_bid"
        q = self._leg_quote(sym, trades[0], fallback)
        vwap = total / (sum(t.size for t in trades) * 100.0)
        return classify_side(vwap, q[0], q[1]) if q else "unknown"

    async def aclose(self) -> None:
        pending = [cl.task for cl in self._clusters.values() if cl.task and not cl.task.done()] + list(self._bg)
        self._clusters.clear()
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------- intake
    async def on_message(self, m: dict) -> None:
        ev = m.get("ev")
        if ev == "Q":
            sym = m.get("sym")
            try:
                bid, ask, ts = float(m.get("bp") or 0), float(m.get("ap") or 0), int(m.get("t") or 0)
            except (TypeError, ValueError):
                return
            if sym not in self.monitored and sym not in self._clusters:
                return   # late Q for a contract we no longer follow
            self._quotes[sym] = (bid, ask, ts)
            h = self._quote_hist.setdefault(sym, [])
            if h and ts < h[-1][0]:
                import bisect
                bisect.insort(h, (ts, bid, ask))
            else:
                h.append((ts, bid, ask))
            if len(h) > 200:
                del h[:-200]
            return
        if ev != "T":
            return
        tr = Trade.from_ws(m)
        if tr is None:
            return
        self.stats["trades"] += 1
        monitored = tr.sym in self.monitored
        big = self.enabled and tr.premium >= self.min_premium
        if not monitored and not big:
            return
        key = (tr.sym, tr.ts_ms, tr.seq, tr.price, tr.size)
        now = time.monotonic()
        if key in self._seen:
            return
        self._seen[key] = now
        self._seen_n += 1
        if self._seen_n >= 2000:
            self._seen_n = 0
            self._seen = {k: v for k, v in self._seen.items() if now - v < 120}
        if self._has_pre_trade_quote(tr.sym, tr.ts_ms):
            tr.quote = self._quote_before(tr.sym, tr.ts_ms)
        if monitored:
            await self._on_monitored_trade(tr)
        if not big:
            return
        parsed = parse_occ(tr.sym)
        if not parsed or not self.in_universe(parsed[0]):
            return
        self.stats["big"] += 1
        cl = self._clusters.get(tr.sym)
        if cl is None:
            cl = Cluster(trades=[tr], first_ts=now)
            self._clusters[tr.sym] = cl
            cl.task = asyncio.create_task(self._flush_later(tr.sym))
            self._bg.add(cl.task)
            cl.task.add_done_callback(self._bg.discard)
            if self.subscribe_fn and not monitored:
                self._spawn(self.subscribe_fn(f"Q.{tr.sym}"), "subscribe")
        else:
            cl.trades.append(tr)

    async def _flush_later(self, sym: str) -> None:
        await asyncio.sleep(self.settings.flow_cluster_sec)
        cl = self._clusters.pop(sym, None)
        if not cl:
            return
        lock = self._sym_locks.setdefault(sym, asyncio.Lock())
        async with lock:                      # one evaluation per contract at a time
            try:
                await self.evaluate(sym, cl.trades)
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{sym}: {e}"
                log.exception("flow evaluate failed for %s", sym)
        # keep the quote stream only for contracts we still follow or that have a pending cluster
        if self.unsubscribe_fn and sym not in self.monitored and sym not in self._clusters:
            self._spawn(self.unsubscribe_fn(f"Q.{sym}"), "unsubscribe")
            self._quotes.pop(sym, None)
            self._quote_hist.pop(sym, None)
        if not lock.locked() and sym not in self.monitored and sym not in self._clusters:
            self._sym_locks.pop(sym, None)

    # ----------------------------------------------------------- evaluate
    async def bias_for(self, ticker: str, tf: int, now_ms: Optional[int] = None) -> tuple[Bias, str]:
        now_ms = now_ms or int(time.time() * 1000)
        key = (ticker, tf)
        hit = self._bias_cache.get(key)
        if hit and time.monotonic() - hit[0] < 60:
            return hit[1], hit[2]
        bars = await self.bars_fn(ticker, tf, now_ms)
        st = ZonesStack(prd=self.settings.pivot_period)
        for b in bars:
            st.update(b)
        b, why = zone_bias(st)
        self._bias_cache[key] = (time.monotonic(), b, why)
        if len(self._bias_cache) > 2000:
            self._bias_cache = {k: v for k, v in self._bias_cache.items() if time.monotonic() - v[0] < 60}
        return b, why

    async def contract_bars(self, sym: str, tf: int, now_ms: int, days: int = 12) -> list[Bar]:
        """Completed intraday bars of the option contract itself (no RTH filter: options only print in RTH)."""
        start_ms = aligned_start_ms(now_ms - days * 86_400_000)
        bars = await self.client.get_bars(sym, tf, "minute", start_ms, now_ms)
        return completed_bars(bars, tf, now_ms, rth_only=False, grace_ms=0)

    async def contract_plan(self, sym: str, price: float, now_ms: Optional[int] = None) -> dict:
        """Entry / take-profit / stop from the indicator run on the CONTRACT's own bars (see app/plan.py)."""
        now_ms = now_ms or int(time.time() * 1000)

        async def bars_fn(symbol: str, tf: int) -> list[Bar]:
            return await self.contract_bars(symbol, tf, now_ms)

        return await build_plan(bars_fn, sym, price, self.settings.flow_entry_tfs_list, self.settings.flow_tp_tfs_list,
                                self.settings.pivot_period, self.settings.flow_target_pct, self.settings.flow_drop_pct)

    async def _snapshot(self, underlying: str, sym: str) -> tuple[Optional[Contract], Optional[str]]:
        err = None
        for attempt in range(2):
            try:
                snap = await self.client.get_contract_snapshot(underlying, sym)
                if snap:
                    return snap, None
                err = "لا توجد نتائج"
            except Exception as e:  # noqa: BLE001
                err = str(e)
                log.warning("snapshot failed for %s (attempt %d): %s", sym, attempt + 1, e)
            if attempt == 0:
                await asyncio.sleep(1.0)
        return None, err

    async def evaluate(self, sym: str, trades: list[Trade], now_ms: Optional[int] = None) -> Optional[dict]:
        """Judge a cluster of large trades. Returns the stored row (accepted or rejected)."""
        parsed = parse_occ(sym)
        if not parsed:
            return None
        underlying, exp, direction, strike = parsed
        total_premium = sum(t.premium for t in trades)
        total_size = sum(t.size for t in trades)
        if total_premium < self.min_premium or total_size <= 0:
            return None
        vwap = total_premium / (total_size * 100.0)

        today = self.today_fn()
        dte = (exp - today).days
        reasons: list[str] = []
        multi = sum(t.premium for t in trades if t.is_multi_leg)
        is_multi = multi >= 0.5 * total_premium

        # follow-on activity in a contract we already follow: merge only directional buying
        existing = self.monitored.get(sym)
        if existing is not None:
            q = self._quotes.get(sym)
            fb = (q[0], q[1]) if q and q[1] > 0 else None
            side0 = self.cluster_side(sym, trades, fb)
            if is_multi or side0 not in ("buy_ask", "above_mid"):
                return None            # sells/spreads were already netted by _on_monitored_trade
            buys = [t for t in trades if not t.is_multi_leg and self._leg_side(sym, t, fb) in ("buy_ask", "above_mid")]
            if not buys:
                return None
            return self._merge_into(existing, sym, buys, sum(t.premium for t in buys), sum(t.size for t in buys), fb)

        if not (self.settings.flow_dte_min <= dte <= self.settings.flow_dte_max):
            reasons.append(f"الانتهاء خارج النطاق ({dte} يوماً)")
        if is_multi:
            reasons.append("صفقة متعددة الأرجل أو مرتبطة بأسهم (سبريد/تغطية)، ليست شراءً اتجاهياً")

        snap, snap_err = await self._snapshot(underlying, sym)
        bid = ask = None
        oi = vol = None
        delta = iv = upx = None
        if snap:
            oi, vol = snap.open_interest, snap.volume
            delta, iv, upx = snap.delta, snap.iv, snap.underlying_price
            if snap.ask and snap.bid is not None:
                bid, ask = snap.bid, snap.ask
        fallback = (bid, ask) if ask else None
        side: Side = self.cluster_side(sym, trades, fallback)
        pre = self._quote_before(sym, trades[0].ts_ms) if self._has_pre_trade_quote(sym, trades[0].ts_ms) else None
        if pre:
            bid, ask = pre          # store the quote actually used for the verdict
        opening = classify_opening(total_size, oi, vol)

        if snap is None:
            reasons.append(f"تعذّر جلب بيانات العقد ({snap_err}); لا يمكن الحكم")
        else:
            if side not in ("buy_ask", "above_mid"):
                reasons.append("ليس شراءً عند الطلب (قد يكون بيعاً أو إغلاقاً)" if side != "unknown" else "لا عرض/طلب صالح لتحديد الجهة")
            if opening == "unknown":
                reasons.append("لا يمكن تأكيد أنه فتح مراكز جديدة (الحجم أقل من OI أو OI غير متاح)")
            if delta is not None and abs(delta) > self.settings.flow_max_abs_delta:
                reasons.append(f"عقد عميق داخل المال (Δ {abs(delta):.2f})")

        biases: dict[str, dict] = {}
        agree = 0
        want: Bias = "bullish" if direction == "call" else "bearish"
        for tf in self.settings.flow_timeframes_list:
            try:
                b, why = await self.bias_for(underlying, tf, now_ms)
            except Exception as e:  # noqa: BLE001
                b, why = "neutral", f"خطأ: {e}"
            biases[str(tf)] = {"bias": b, "why": why, "ok": b == want}
            agree += int(b == want)
        if agree < self.min_agree:
            reasons.append(f"المؤشر يوافق على {agree}/{len(self.settings.flow_timeframes_list)} فريمات فقط")

        sh = {"status": "unknown", "reasons": [], "label": sharia.LABEL_AR["unknown"], "sic_description": None}
        try:
            sh = sharia.screen(await self.client.get_ticker_details(underlying))
        except Exception as e:  # noqa: BLE001
            log.info("sharia screen failed for %s: %s", underlying, e)
        if not sharia.passes(sh["status"], self.sharia_mode):
            reasons.append(f"الفحص الشرعي لنشاط الشركة: {sh['label']}")

        verdict = "accepted" if not reasons else "rejected"
        plan: dict = {}
        if verdict == "accepted":
            try:
                plan = await self.contract_plan(sym, vwap, now_ms)
            except Exception as e:  # noqa: BLE001
                log.warning("contract plan failed for %s: %s", sym, e)
                plan = {}
        row = dict(
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), contract=sym, underlying=underlying,
            direction=direction, strike=strike, expiration=exp.isoformat(), dte=dte, premium=total_premium,
            size=total_size, trades=len(trades), price=vwap, bid=bid, ask=ask, side=side, opening=opening,
            open_interest=oi, day_volume=vol, underlying_price=upx, delta=delta, iv=iv,
            bias_json=json.dumps(biases, ensure_ascii=False), agree=agree, verdict=verdict,
            reasons="; ".join(reasons), status="monitoring" if verdict == "accepted" else "rejected",
            last_price=vwap, oi_at_alert=oi, plan_json=json.dumps(plan, ensure_ascii=False) if plan else "",
            tp_price=plan.get("tp"), stop_price=plan.get("stop"), sharia_status=sh["status"], sharia_reason="; ".join(sh["reasons"]),
        )
        if verdict == "rejected":
            self.stats["rejected"] += 1
            log.info("flow rejected %s %.0f$: %s", sym, total_premium, "; ".join(reasons))
            if not self.settings.flow_store_rejected:
                return None
        if verdict == "accepted" and sym in self.monitored:
            # another cluster was accepted while this one was being evaluated: merge instead of duplicating
            fb = (bid, ask) if ask else None
            return self._merge_into(self.monitored[sym], sym, trades, total_premium, total_size, fb)
        with self._conn() as con:
            cols = ", ".join(row.keys()); qs = ", ".join("?" * len(row))
            cur = con.execute(f"INSERT INTO flow_alerts ({cols}) VALUES ({qs})", list(row.values()))
            row["id"] = cur.lastrowid
        if verdict == "rejected":
            return row
        self.stats["alerts"] += 1
        self.monitored[sym] = row["id"]
        self._event(row["id"], "alert", f"تنبيه تدفق {total_premium:,.0f}$ عند {vwap:.2f}")
        if self.subscribe_fn:
            self._spawn(self.subscribe_fn(f"Q.{sym}"), "subscribe")
        await self.send_fn(self.format_alert(row, biases, reasons, plan, sh))
        return row

    def _merge_into(self, alert_id: int, sym: str, trades: list[Trade], premium: float, size: int,
                    fallback: Optional[tuple[float, float]] = None) -> Optional[dict]:
        with self._conn() as con:
            row = con.execute("SELECT * FROM flow_alerts WHERE id=?", (alert_id,)).fetchone()
            if not row or row["status"] != "monitoring":
                return None
            new_size = row["size"] + size
            new_prem = row["premium"] + premium
            new_price = new_prem / (new_size * 100.0)
            # reverse exactly what _on_monitored_trade booked for these legs (big buys only): they are entry now
            counted = sum(t.premium for t in trades
                          if t.premium >= self.settings.flow_monitor_min_trade and self._leg_side(sym, t, fallback) in ("buy_ask", "above_mid"))
            bought = max(0.0, row["bought_premium"] - counted)
            con.execute(
                "UPDATE flow_alerts SET size=?, premium=?, price=?, trades=trades+?, bought_premium=?, updated_at=? WHERE id=?",
                (new_size, new_prem, new_price, len(trades), bought, datetime.now(timezone.utc).isoformat(timespec="seconds"), alert_id),
            )
        self.stats["added"] += 1
        text = (f"➕ <b>إضافة شراء</b> | <code>{html.escape(sym)}</code> | {premium / 1e6:.2f} مليون $ ({size:,} عقد) | "
                f"إجمالي الدخول الآن {new_prem / 1e6:.2f} مليون $ بمتوسط {new_price:.2f}")
        self._event(alert_id, "add", text)
        self._send_bg(text)
        return {**dict(row), "size": new_size, "premium": new_prem, "price": new_price, "merged": True}

    # ------------------------------------------------------------ monitor
    async def _on_monitored_trade(self, tr: Trade) -> None:
        alert_id = self.monitored.get(tr.sym)
        if alert_id is None:
            return
        q = self._quotes.get(tr.sym)
        side = self._leg_side(tr.sym, tr, (q[0], q[1]) if q and q[1] > 0 else None)
        big = tr.premium >= self.settings.flow_monitor_min_trade and not tr.is_multi_leg
        with self._conn() as con:
            row = con.execute("SELECT * FROM flow_alerts WHERE id=?", (alert_id,)).fetchone()
            if not row or row["status"] != "monitoring":
                return
            bought = row["bought_premium"] + (tr.premium if big and side in ("buy_ask", "above_mid") else 0.0)
            sold = row["sold_premium"] + (tr.premium if big and side == "sell_bid" else 0.0)
            con.execute("UPDATE flow_alerts SET last_price=?, bought_premium=?, sold_premium=?, updated_at=? WHERE id=?",
                        (tr.price, bought, sold, datetime.now(timezone.utc).isoformat(timespec="seconds"), alert_id))
        entry_premium = row["premium"]
        entry_price = row["price"]
        chg = (tr.price - entry_price) / entry_price if entry_price else 0.0
        tp_price = row["tp_price"] or entry_price * (1 + self.settings.flow_target_pct)
        stop_price = row["stop_price"] or entry_price * (1 - self.settings.flow_drop_pct)
        net_out = sold - bought
        big_sell = side == "sell_bid" and not tr.is_multi_leg and tr.premium >= self.settings.flow_exit_single_min
        if not row["exit_alerted"] and (net_out >= self.settings.flow_exit_pct * entry_premium or big_sell):
            self._flag(alert_id, "exit_alerted")
            text = (
                f"🚨 <b>خروج سيولة</b> | {html.escape(row['underlying'])} {row['direction'].upper()} | <code>{html.escape(tr.sym)}</code>\n"
                f"بيع عند العرض الآن: {tr.premium:,.0f}$ | صافي الخروج (مبيعات − مشتريات كبيرة): {net_out:,.0f}$ "
                f"({net_out / entry_premium:.0%} من الدخول {entry_premium:,.0f}$)\n"
                f"السعر {tr.price:.2f} ({chg:+.0%} من {entry_price:.2f})"
            )
            self._event(alert_id, "exit", text)
            self._send_bg(text)
        if not row["drop_alerted"] and tr.price <= stop_price:
            self._flag(alert_id, "drop_alerted")
            text = (f"⚠️ <b>كسر وقف الخسارة</b> | <code>{html.escape(tr.sym)}</code> | {tr.price:.2f} ≤ {stop_price:.2f} "
                    f"({chg:+.0%} من سعر الكميات {entry_price:.2f})")
            self._event(alert_id, "drop", text)
            self._send_bg(text)
        if not row["target_alerted"] and tr.price >= tp_price:
            self._flag(alert_id, "target_alerted")
            text = (f"🎯 <b>بلغ جني الربح</b> | <code>{html.escape(tr.sym)}</code> | {tr.price:.2f} ≥ {tp_price:.2f} "
                    f"({chg:+.0%} من سعر الكميات {entry_price:.2f})")
            self._event(alert_id, "target", text)
            self._send_bg(text)

    def _flag(self, alert_id: int, col: str) -> None:
        assert col in ("exit_alerted", "drop_alerted", "target_alerted")
        with self._conn() as con:
            con.execute(f"UPDATE flow_alerts SET {col}=1 WHERE id=?", (alert_id,))

    async def daily_oi_check(self) -> list[str]:
        """Next session: confirm opening via the OI change. Returns notes."""
        notes = []
        today_et = self.today_fn()
        with self._conn() as con:
            rows = con.execute("SELECT * FROM flow_alerts WHERE status='monitoring' AND oi_confirmed IS NULL").fetchall()
        for r in rows:
            created_et = datetime.fromisoformat(r["created_at"]).astimezone(MARKET_TZ).date()
            if created_et >= today_et or r["oi_at_alert"] is None:
                continue
            snap, _ = await self._snapshot(r["underlying"], r["contract"])
            if not snap or snap.open_interest is None:
                continue
            confirmed = int(snap.open_interest >= r["oi_at_alert"] + 0.8 * r["size"])
            with self._conn() as con:
                con.execute("UPDATE flow_alerts SET oi_confirmed=? WHERE id=?", (confirmed, r["id"]))
            txt = (f"📊 تأكيد OI لـ <code>{html.escape(r['contract'])}</code>: OI {r['oi_at_alert']:,} → {snap.open_interest:,} "
                   + ("✅ فتح مراكز مؤكد" if confirmed else "❌ لم يرتفع OI بما يكفي؛ غالباً كان إغلاقاً أو مغطّى، أُوقفت المراقبة"))
            self._event(r["id"], "oi", txt)
            notes.append(txt)
            if not confirmed:
                self.stop_monitoring(r["id"], "oi_failed")
        return notes

    async def expire_old(self) -> None:
        today = self.today_fn().isoformat()
        with self._conn() as con:
            rows = con.execute("SELECT id FROM flow_alerts WHERE status='monitoring' AND expiration < ?", (today,)).fetchall()
        for r in rows:
            self.stop_monitoring(r["id"], "expired")

    # ------------------------------------------------------------- format
    def format_plan(self, plan: dict) -> list[str]:
        return format_plan_ar(plan, self.settings.flow_target_pct, self.settings.flow_drop_pct,
                              self.settings.flow_entry_tfs_list, self.settings.flow_tp_tfs_list, "سعر الكميات")

    def format_alert(self, row: dict, biases: dict, reasons: list[str], plan: Optional[dict] = None, sh: Optional[dict] = None) -> str:
        d = row["direction"]
        arrow = "▲" if d == "call" else "▼"
        side_ar = {"buy_ask": "شراء عند الطلب", "above_mid": "شراء فوق المنتصف", "sell_bid": "بيع عند العرض", "below_mid": "تحت المنتصف", "unknown": "غير معروف"}[row["side"]]
        open_ar = {"confirmed": f"فتح مؤكد: الحجم {row['size']:,} > OI {row['open_interest'] or 0:,}",
                   "likely": f"فتح مرجّح: حجم اليوم {row['day_volume'] or 0:,} > OI {row['open_interest'] or 0:,}",
                   "unknown": "فتح غير مؤكد"}[row["opening"]]
        lines = [
            f"💰 <b>تدفق سيولة كبير | {html.escape(row['underlying'])} {d.upper()} {arrow}</b>",
            f"<code>{html.escape(row['contract'])}</code> | ضربة {row['strike']:g} | انتهاء {row['expiration']} ({row['dte']} يوماً)",
            f"القيمة: <b>{row['premium'] / 1e6:.2f} مليون $</b> | {row['size']:,} عقد × {row['price']:.2f}$ | {row['trades']} صفقة",
            f"{side_ar} (Bid {row['bid'] or 0:.2f} / Ask {row['ask'] or 0:.2f}) | {open_ar}",
        ]
        if row.get("underlying_price"):
            lines.append(
                f"السهم {row['underlying_price']:.2f}$"
                + (f" | Δ {row['delta']:.2f}" if row.get("delta") is not None else "")
                + (f" | IV {row['iv']:.0%}" if row.get("iv") else "")
            )
        tfs = " | ".join(
            f"{tf}د {'✅' if v['ok'] else '❌'} {'طلب' if v['bias'] == 'bullish' else 'عرض' if v['bias'] == 'bearish' else 'محايد'}"
            for tf, v in biases.items()
        )
        lines.append(f"توافق المؤشر: {tfs} → <b>{'متوافق' if not reasons else 'غير متوافق'} ({row['agree']}/{len(biases)})</b>")
        if sh:
            lines.append(sharia.format_line({**sh, "reasons": [html.escape(r) for r in sh["reasons"]],
                                             "sic_description": html.escape(sh.get("sic_description") or "") or None}))
        lines.extend(self.format_plan(plan or {}))
        lines.append(
            f"👁 المراقبة اللحظية مفعّلة: تنبيه فوري عندما يتجاوز صافي البيع عند العرض (صفقات ≥ {self.settings.flow_monitor_min_trade / 1e3:.0f} ألف $) "
            f"{self.settings.flow_exit_pct:.0%} من قيمة الدخول، أو صفقة بيع واحدة ≥ {self.settings.flow_exit_single_min / 1e3:.0f} ألف $."
        )
        for r in reasons:
            lines.append(f"⚠️ {html.escape(r)}")
        lines.append("⚠️ الفتح/الإغلاق والجهة مستنتجان من الحجم مقابل OI وسعر التنفيذ مقابل العرض والطلب؛ يُؤكَّد بتغير OI في الجلسة التالية.")
        return "\n".join(lines)
