"""Thin async client for the Massive.com REST API (formerly Polygon.io).

Only the handful of endpoints the picker needs are wrapped. A FixtureClient with
the same interface serves saved JSON so the selector can be exercised offline.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional, Protocol

import random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from .models import Bar, Contract, Direction, StockSnap

log = logging.getLogger(__name__)


class MarketData(Protocol):
    async def get_stock_snapshot(self, ticker: str) -> StockSnap: ...
    async def get_option_chain(
        self,
        ticker: str,
        contract_type: Direction,
        exp_from: date,
        exp_to: date,
        strike_lo: float,
        strike_hi: float,
    ) -> list[Contract]: ...
    async def get_daily_bars(self, ticker: str, days: int = 40) -> list[Bar]: ...
    async def get_bars(self, ticker: str, multiplier: int, timespan: str, start_ms: int, end_ms: int) -> list[Bar]: ...
    async def market_status(self) -> str: ...
    async def get_contract_snapshot(self, underlying: str, contract: str) -> Optional[Contract]: ...
    async def get_full_snapshot(self, include_otc: bool = False) -> list[dict]: ...
    async def get_float(self, ticker: str) -> Optional[dict]: ...
    async def get_news(self, ticker: str, since_utc: str, limit: int = 5) -> list[dict]: ...
    async def get_ticker_details(self, ticker: str) -> Optional[dict]: ...
    async def get_ratios(self, ticker: str) -> Optional[dict]: ...
    async def list_megacaps(self, min_market_cap: float) -> list[dict]: ...
    async def market_session(self) -> str: ...


class MassiveError(RuntimeError):
    pass


def session_from_status(data: dict) -> str:
    """open | extended (pre-market / after-hours) | closed | unknown, from /v1/marketstatus/now.
    Massive reports market="closed" during after-hours while the exchanges say "extended-hours"."""
    market = str(data.get("market") or "unknown")
    if market == "open":
        return "open"
    exchanges = data.get("exchanges") or {}
    if market == "extended-hours" or data.get("earlyHours") or data.get("afterHours") \
            or any(str(v) == "extended-hours" for v in exchanges.values()):
        return "extended"
    return "closed" if market == "closed" else "unknown"


def megacap_rows(results: list[dict], min_market_cap: float) -> list[dict]:
    """Dedupe the ratios rows into [{ticker, market_cap}] sorted by market cap."""
    out: dict[str, dict] = {}
    for r in results:
        t = str(r.get("ticker") or "").upper().strip()
        mc = r.get("market_cap")
        if not t or not isinstance(mc, (int, float)) or not math.isfinite(mc) or mc < min_market_cap:
            continue
        if t not in out or mc > out[t]["market_cap"]:
            out[t] = {"ticker": t, "market_cap": float(mc), "name": r.get("name")}
    return sorted(out.values(), key=lambda r: -r["market_cap"])


class MassiveClient:
    def __init__(self, api_key: str, base_url: str = "https://api.massive.com", timeout: float = 15.0):
        if not api_key:
            raise MassiveError("MASSIVE_API_KEY is not set")
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self._base,
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": "options-picker/0.1"},
        )
        self._cache: dict[str, tuple[float, float, Any]] = {}  # key -> (stored_at, ttl, data)
        self.last_truncated = False

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ http
    _RETRYABLE = {429, 500, 502, 503, 504}

    @staticmethod
    def _retry_delay(r: Optional[httpx.Response], attempt: int) -> float:
        if r is not None:
            ra = r.headers.get("Retry-After")
            if ra:
                try:
                    v = float(ra)
                    if math.isfinite(v):
                        return max(0.0, min(v, 60.0))
                except ValueError:
                    try:
                        from email.utils import parsedate_to_datetime
                        return max(0.0, min((parsedate_to_datetime(ra) - datetime.now(timezone.utc)).total_seconds(), 60.0))
                    except Exception:  # noqa: BLE001
                        pass
        return min(0.5 * (2 ** attempt), 20.0) + random.uniform(0, 0.3)

    async def _get(self, path: str, params: Optional[dict] = None, ttl: float = 10.0, attempts: int = 4) -> dict:
        key = path + "?" + json.dumps(params or {}, sort_keys=True)
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < hit[1]:
            return hit[2]
        last = "no attempts"
        for attempt in range(attempts):
            try:
                r = await self._client.get(path, params=params)
            except httpx.TransportError as e:
                last = f"network error: {e}"
                if attempt == attempts - 1:
                    break
                await asyncio.sleep(self._retry_delay(None, attempt))
                continue
            if r.status_code in self._RETRYABLE and attempt < attempts - 1:
                last = f"HTTP {r.status_code}"
                await asyncio.sleep(self._retry_delay(r, attempt))
                continue
            if r.status_code >= 400:
                raise MassiveError(f"{path} -> HTTP {r.status_code}: {r.text[:200]}")
            try:
                data = r.json()
            except ValueError as e:
                raise MassiveError(f"{path} -> non-JSON response: {r.text[:120]}") from e
            now = time.monotonic()
            if len(self._cache) >= 256:
                self._cache = {k: v for k, v in self._cache.items() if now - v[0] < v[1]}
                if len(self._cache) >= 256:  # still full: evict the oldest half
                    for k in sorted(self._cache, key=lambda k: self._cache[k][0])[: len(self._cache) // 2]:
                        del self._cache[k]
            self._cache[key] = (now, ttl, data)
            return data
        raise MassiveError(f"giving up on {path} ({last})")

    async def _get_all_pages(self, path: str, params: dict, max_pages: int = 20) -> list[dict]:
        results: list[dict] = []
        data = await self._get(path, params)
        results.extend(data.get("results") or [])
        pages = 1
        while data.get("next_url") and pages < max_pages:
            nxt = data["next_url"]
            # next_url is absolute; strip the base so httpx keeps our auth header.
            rel = nxt[len(self._base):] if nxt.startswith(self._base) else nxt
            data = await self._get(rel, None)
            results.extend(data.get("results") or [])
            pages += 1
        self.last_truncated = bool(data.get("next_url"))
        if self.last_truncated:
            log.warning("%s: stopped after %d pages (%d rows) with more available", path, pages, len(results))
        return results

    # --------------------------------------------------------------- public
    async def get_stock_snapshot(self, ticker: str) -> StockSnap:
        data = await self._get(f"/v2/snapshot/locale/us/markets/stocks/tickers/{ticker}", ttl=5)
        return StockSnap.from_api(data)

    async def get_option_chain(
        self,
        ticker: str,
        contract_type: Direction,
        exp_from: date,
        exp_to: date,
        strike_lo: float,
        strike_hi: float,
    ) -> list[Contract]:
        params = {
            "contract_type": contract_type,
            "expiration_date.gte": exp_from.isoformat(),
            "expiration_date.lte": exp_to.isoformat(),
            "strike_price.gte": round(strike_lo, 2),
            "strike_price.lte": round(strike_hi, 2),
            "limit": 250,
            "sort": "expiration_date",
            "order": "asc",
        }
        items = await self._get_all_pages(f"/v3/snapshot/options/{ticker}", params)
        out: list[Contract] = []
        for it in items:
            try:
                out.append(Contract.from_api(it))
            except Exception as e:  # malformed row; skip but log
                log.warning("skipping contract row: %s (%s)", e, it.get("details", {}).get("ticker"))
        return out

    async def get_contract_snapshot(self, underlying: str, contract: str) -> Optional[Contract]:
        data = await self._get(f"/v3/snapshot/options/{underlying}/{contract}", ttl=5)
        res = data.get("results")
        return Contract.from_api(res) if res else None

    async def get_daily_bars(self, ticker: str, days: int = 40) -> list[Bar]:
        end = datetime.now(ZoneInfo("America/New_York")).date()
        start = end - timedelta(days=int(days * 1.6) + 5)
        data = await self._get(
            f"/v2/aggs/ticker/{ticker}/range/1/day/{start.isoformat()}/{end.isoformat()}",
            {"adjusted": "true", "sort": "asc", "limit": 500},
            ttl=60,
        )
        return [Bar(**b) for b in (data.get("results") or [])]

    async def get_bars(self, ticker: str, multiplier: int, timespan: str, start_ms: int, end_ms: int) -> list[Bar]:
        data = await self._get(
            f"/v2/aggs/ticker/{ticker}/range/{multiplier}/{timespan}/{start_ms}/{end_ms}",
            {"adjusted": "true", "sort": "asc", "limit": 50000},
            ttl=20,
        )
        return [Bar(**b) for b in (data.get("results") or [])]

    async def get_full_snapshot(self, include_otc: bool = False) -> list[dict]:
        data = await self._get("/v2/snapshot/locale/us/markets/stocks/tickers",
                               {"include_otc": "true" if include_otc else "false"}, ttl=30)
        return data.get("tickers") or []

    async def get_float(self, ticker: str) -> Optional[dict]:
        try:
            data = await self._get("/stocks/vX/float", {"ticker": ticker, "limit": 1}, ttl=3600)
        except MassiveError as e:
            log.info("float unavailable for %s: %s", ticker, e)
            return None
        res = data.get("results") or []
        return res[0] if res else None

    async def get_news(self, ticker: str, since_utc: str, limit: int = 5) -> list[dict]:
        try:
            data = await self._get("/v2/reference/news", {"ticker": ticker, "published_utc.gte": since_utc, "order": "desc",
                                                          "sort": "published_utc", "limit": limit}, ttl=300)
        except MassiveError as e:
            log.info("news unavailable for %s: %s", ticker, e)
            return []
        return data.get("results") or []

    async def get_ticker_details(self, ticker: str) -> Optional[dict]:
        try:
            data = await self._get(f"/v3/reference/tickers/{ticker}", ttl=86400)
        except MassiveError as e:
            log.info("details unavailable for %s: %s", ticker, e)
            return None
        return data.get("results")

    async def get_ratios(self, ticker: str) -> Optional[dict]:
        try:
            data = await self._get("/stocks/financials/v1/ratios", {"ticker": ticker, "limit": 1}, ttl=3600)
        except MassiveError as e:
            log.info("ratios unavailable for %s: %s", ticker, e)
            return None
        res = data.get("results") or []
        return res[0] if res else None

    async def list_megacaps(self, min_market_cap: float) -> list[dict]:
        """Every company whose market cap is at or above the threshold (financial ratios dataset, daily)."""
        rows = await self._get_all_pages(
            "/stocks/financials/v1/ratios",
            {"market_cap.gte": int(min_market_cap), "limit": 1000, "sort": "market_cap.desc"},
            max_pages=10,
        )
        return megacap_rows(rows, min_market_cap)

    async def _status_raw(self) -> dict:
        return await self._get("/v1/marketstatus/now", ttl=30)

    async def market_status(self) -> str:
        try:
            data = await self._status_raw()
        except MassiveError as e:
            log.warning("market status unavailable: %s", e)
            return "unknown"
        return str(data.get("market", "unknown"))

    async def market_session(self) -> str:
        try:
            data = await self._status_raw()
        except MassiveError as e:
            log.warning("market status unavailable: %s", e)
            return "unknown"
        return session_from_status(data)


class FixtureClient:
    """Serves saved JSON responses. Used by tests and `cli.py --fixture-dir`."""

    last_truncated = False

    def __init__(self, fixture_dir: str | Path, ticker: str = "NVDA"):
        self.dir = Path(fixture_dir)
        self.ticker = ticker.upper()

    def _load(self, name: str) -> dict:
        p = self.dir / name
        if not p.exists():
            raise MassiveError(f"fixture not found: {p}")
        return json.loads(p.read_text())

    async def get_stock_snapshot(self, ticker: str) -> StockSnap:
        return StockSnap.from_api(self._load(f"{ticker.lower()}_snapshot.json"))

    async def get_option_chain(self, ticker, contract_type, exp_from, exp_to, strike_lo, strike_hi) -> list[Contract]:
        items = self._load(f"{ticker.lower()}_chain.json").get("results") or []
        out = []
        for it in items:
            c = Contract.from_api(it)
            if c.contract_type != contract_type:
                continue
            if not (exp_from <= c.expiration <= exp_to):
                continue
            if not (strike_lo <= c.strike <= strike_hi):
                continue
            out.append(c)
        return out

    async def get_contract_snapshot(self, underlying: str, contract: str) -> Optional[Contract]:
        for it in self._load(f"{underlying.lower()}_chain.json").get("results") or []:
            if (it.get("details") or {}).get("ticker") == contract:
                return Contract.from_api(it)
        return None

    async def get_daily_bars(self, ticker: str, days: int = 40) -> list[Bar]:
        return [Bar(**b) for b in self._load(f"{ticker.lower()}_bars.json").get("results") or []]

    async def get_bars(self, ticker: str, multiplier: int, timespan: str, start_ms: int, end_ms: int) -> list[Bar]:
        name = f"{ticker.lower()}_bars_{multiplier}{timespan}.json"
        if not (self.dir / name).exists():
            return []
        bars = [Bar(**b) for b in self._load(name).get("results") or []]
        return [b for b in bars if start_ms <= b.t <= end_ms]

    async def market_status(self) -> str:
        try:
            return str(self._load("market_status.json").get("market", "unknown"))
        except MassiveError:
            return "unknown"

    async def market_session(self) -> str:
        try:
            return session_from_status(self._load("market_status.json"))
        except MassiveError:
            return "unknown"

    async def list_megacaps(self, min_market_cap: float) -> list[dict]:
        try:
            rows = self._load("megacaps.json").get("results") or []
        except MassiveError:
            return []
        return megacap_rows(rows, min_market_cap)

    async def get_full_snapshot(self, include_otc: bool = False) -> list[dict]:
        try:
            return self._load("full_snapshot.json").get("tickers") or []
        except MassiveError:
            return []

    async def get_float(self, ticker: str) -> Optional[dict]:
        try:
            rows = self._load("floats.json").get("results") or []
        except MassiveError:
            return None
        return next((r for r in rows if r.get("ticker") == ticker), None)

    async def get_news(self, ticker: str, since_utc: str, limit: int = 5) -> list[dict]:
        try:
            rows = self._load(f"{ticker.lower()}_news.json").get("results") or []
        except MassiveError:
            return []
        return rows[:limit]

    async def get_ticker_details(self, ticker: str) -> Optional[dict]:
        try:
            return self._load(f"{ticker.lower()}_details.json").get("results")
        except MassiveError:
            return None

    async def get_ratios(self, ticker: str) -> Optional[dict]:
        try:
            rows = self._load(f"{ticker.lower()}_ratios.json").get("results") or []
        except MassiveError:
            return None
        return rows[0] if rows else None
