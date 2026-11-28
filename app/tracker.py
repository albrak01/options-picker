"""SQLite journal of suggested contracts + polling for target/stop hits.

Purpose: measure the engine's real hit-rate over time and alert when a tracked
contract reaches its target or stop.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .massive_client import MarketData
from .models import SelectionResult

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS picks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    ticker TEXT NOT NULL,
    direction TEXT NOT NULL,
    contract TEXT NOT NULL,
    expiration TEXT NOT NULL,
    underlying_price REAL NOT NULL,
    entry REAL NOT NULL,
    target REAL NOT NULL,
    stop REAL NOT NULL,
    stop_underlying REAL NOT NULL,
    feasibility REAL,
    meets_target INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    last_price REAL,
    last_checked TEXT,
    closed_at TEXT,
    note TEXT
);
"""


class Tracker:
    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.path = db_path
        with self._conn() as con:
            con.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        return con

    # ---------------------------------------------------------------- write
    def record(self, result: SelectionResult, top_only: bool = True) -> list[int]:
        ids: list[int] = []
        picks = result.picks[:1] if top_only else result.picks
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as con:
            for p in picks:
                dup = con.execute(
                    "SELECT id FROM picks WHERE contract=? AND status='open'", (p.contract.ticker,)
                ).fetchone()
                if dup:
                    ids.append(dup["id"])
                    continue
                cur = con.execute(
                    """INSERT INTO picks (created_at, ticker, direction, contract, expiration, underlying_price,
                       entry, target, stop, stop_underlying, feasibility, meets_target)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        now, result.ticker, result.direction, p.contract.ticker, p.contract.expiration.isoformat(),
                        result.underlying_price, p.entry, p.target_price, p.stop_price, p.stop_underlying,
                        p.feasibility, int(p.meets_target),
                    ),
                )
                ids.append(cur.lastrowid)
        return ids

    # ----------------------------------------------------------------- read
    def list_open(self) -> list[dict[str, Any]]:
        with self._conn() as con:
            return [dict(r) for r in con.execute("SELECT * FROM picks WHERE status='open' ORDER BY id")]

    def list_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as con:
            return [dict(r) for r in con.execute("SELECT * FROM picks ORDER BY id DESC LIMIT ?", (limit,))]

    def count_open(self) -> int:
        with self._conn() as con:
            return con.execute("SELECT COUNT(*) FROM picks WHERE status='open'").fetchone()[0]

    def stats(self) -> dict[str, int]:
        with self._conn() as con:
            rows = con.execute("SELECT status, COUNT(*) n FROM picks GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # --------------------------------------------------------------- update
    async def check_open(self, client: MarketData, today: Optional[date] = None) -> list[str]:
        """Poll open picks; close those that hit target/stop/expiry. Returns alert texts."""
        today = today or date.today()
        events: list[str] = []
        for row in self.list_open():
            try:
                snap = await client.get_contract_snapshot(row["ticker"], row["contract"])
            except Exception as e:  # noqa: BLE001
                log.warning("tracker: snapshot failed for %s: %s", row["contract"], e)
                continue
            if snap is None:
                continue
            bid, mid = snap.bid, snap.mid
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            new_status: Optional[str] = None
            note = None
            if bid and bid >= row["target"]:
                new_status, note = "target", f"Bid {bid:.2f} ≥ هدف {row['target']:.2f}"
            elif mid and mid <= row["stop"]:
                new_status, note = "stop", f"Mid {mid:.2f} ≤ وقف {row['stop']:.2f}"
            elif date.fromisoformat(row["expiration"]) < today:
                new_status, note = "expired", "انتهى العقد دون بلوغ الهدف أو الوقف"
            with self._conn() as con:
                if new_status:
                    con.execute(
                        "UPDATE picks SET status=?, last_price=?, last_checked=?, closed_at=?, note=? WHERE id=?",
                        (new_status, mid, now, now, note, row["id"]),
                    )
                    icon = {"target": "🎯✅", "stop": "🛑", "expired": "⌛"}[new_status]
                    events.append(f"{icon} {row['contract']}: {note} (دخول {row['entry']:.2f})")
                else:
                    con.execute("UPDATE picks SET last_price=?, last_checked=? WHERE id=?", (mid, now, row["id"]))
        return events
