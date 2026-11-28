"""Web dashboard: a single RTL page plus a small JSON API, protected by a token.

The token is DASHBOARD_PASSWORD (or WEBHOOK_SECRET when unset). The page keeps
it in localStorage and sends it as the X-Dash-Token header.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
from pathlib import Path
from urllib.parse import unquote
from typing import Literal, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from .massive_client import MassiveError
from .notifier import format_result_ar
from .scanner import TIMEFRAMES

log = logging.getLogger(__name__)
TICKER_RE = re.compile(r"^[A-Za-z0-9._\-]{1,24}$")


def norm_ticker(t: str) -> str:
    t = (t or "").strip().upper().split(":")[-1]
    if not TICKER_RE.fullmatch(t):
        raise ValueError(f"invalid ticker: {t[:24]!r}")
    return t

STATIC = Path(__file__).parent / "static"


class ScannerUpdate(BaseModel):
    enabled: Optional[bool] = None
    timeframe_min: Optional[int] = None
    watchlist: Optional[list[str]] = Field(default=None, max_length=100)

    @field_validator("timeframe_min")
    @classmethod
    def _tf(cls, v):
        if v is not None and v not in TIMEFRAMES:
            raise ValueError(f"timeframe must be one of {list(TIMEFRAMES)}")
        return v

    @field_validator("watchlist")
    @classmethod
    def _wl(cls, v):
        return None if v is None else [norm_ticker(t) for t in v if t and t.strip()]


class PickReq(BaseModel):
    ticker: str
    direction: Literal["call", "put"]
    days: int = Field(default=5, ge=2, le=10)
    send: bool = False

    @field_validator("ticker")
    @classmethod
    def _t(cls, v):
        return norm_ticker(v)


class FlowUpdate(BaseModel):
    enabled: Optional[bool] = None
    min_premium: Optional[float] = Field(default=None, ge=10_000, le=1e9)
    universe: Optional[Literal["megacap", "all", "watchlist"]] = None
    min_mcap_b: Optional[float] = Field(default=None, ge=1, le=100_000)     # billions of dollars
    min_agree: Optional[int] = Field(default=None, ge=1, le=3)
    sharia: Optional[Literal["off", "lenient", "strict"]] = None


class RunnerUpdate(BaseModel):
    enabled: Optional[bool] = None
    extended_hours: Optional[bool] = None
    max_float_m: Optional[float] = Field(default=None, ge=0, le=5000)
    min_change_pct: Optional[float] = Field(default=None, ge=1, le=500)
    price_min: Optional[float] = Field(default=None, ge=0.01, le=1000)
    price_max: Optional[float] = Field(default=None, ge=0.1, le=10000)
    sharia: Optional[Literal["off", "lenient", "strict"]] = None


class ScanReq(BaseModel):
    ticker: Optional[str] = None

    @field_validator("ticker")
    @classmethod
    def _t(cls, v):
        return norm_ticker(v) if v else None


def make_router(app: FastAPI) -> APIRouter:
    router = APIRouter()

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # NaN/Infinity in the echoed input would make json.dumps fail (500 instead of 422)
        errors = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})

    def auth(request: Request) -> None:
        token = app.state.settings.dashboard_token
        given = unquote(request.headers.get("X-Dash-Token", ""))   # page sends encodeURIComponent(token)
        if not token or not hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
            raise HTTPException(status_code=401, detail="unauthorized")

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "dashboard.html", media_type="text/html; charset=utf-8")

    @router.post("/api/login")
    async def login(request: Request):
        auth(request)
        return {"ok": True}

    @router.get("/api/state", dependencies=[Depends(auth)])
    async def state():
        status = await app.state.client.market_status()
        session = await app.state.client.market_session()
        tracker = app.state.tracker
        flow = app.state.flow
        return {
            "market": status,
            "session": session,
            "telegram": getattr(app.state.notifier, "mode", "off"),
            "flow": flow.state(),
            "flow_universe": flow.universe_info(),
            "flow_alerts": flow.list_alerts(30),
            "flow_events": flow.list_events(limit=30),
            "runners": app.state.runners.state(),
            "runner_alerts": app.state.runners.list_alerts(30),
            "scanner": app.state.scanner.state(),
            "signals": app.state.scanner.recent_signals(20),
            "open_picks": tracker.list_open(),
            "recent_picks": tracker.list_recent(20),
            "stats": tracker.stats(),
        }

    @router.post("/api/scanner", dependencies=[Depends(auth)])
    async def update_scanner(body: ScannerUpdate):
        sc = app.state.scanner
        if body.enabled is not None:
            sc.set_enabled(body.enabled)
        if body.timeframe_min:
            sc.set_timeframe(body.timeframe_min)
        if body.watchlist is not None:
            sc.set_watchlist(body.watchlist)
        return sc.state()

    @router.post("/api/pick", dependencies=[Depends(auth)])
    async def pick(body: PickReq):
        try:
            result = await app.state.do_select(body.ticker, body.direction, body.days)
        except (MassiveError, ValueError) as e:
            log.warning("pick failed for %s: %s", body.ticker, e)
            raise HTTPException(status_code=502, detail=str(e)[:300])
        if result.picks and not result.indicative:
            try:
                app.state.tracker.record(result)
            except Exception:  # noqa: BLE001
                log.exception("tracker record failed")
        text = format_result_ar(result)
        if body.send:
            await app.state.notifier.send(text)
        return {"html": text, "result": result.model_dump(mode="json")}

    @router.post("/api/flow", dependencies=[Depends(auth)])
    async def update_flow(body: FlowUpdate):
        f = app.state.flow
        if body.enabled is not None:
            f.set_enabled(body.enabled)
        if body.min_premium is not None:
            f.set_min_premium(body.min_premium)
        if body.universe is not None:
            f.set_universe(body.universe)
        if body.min_mcap_b is not None:
            f.set_min_mcap(body.min_mcap_b * 1e9)
        if body.min_agree is not None:
            f.set_min_agree(body.min_agree)
        if body.sharia is not None:
            f.set_sharia_mode(body.sharia)
        f.kick_refresh()
        return f.state()

    @router.post("/api/flow/universe/refresh", dependencies=[Depends(auth)])
    async def refresh_universe():
        f = app.state.flow
        started = f.kick_refresh(force=True)
        return {"started": started, "refreshing": f.megacap_refreshing, "universe": f.universe_info()}

    @router.post("/api/runners", dependencies=[Depends(auth)])
    async def update_runners(body: RunnerUpdate):
        r = app.state.runners
        # validate everything first, persist only when the whole payload is consistent
        lo = body.price_min if body.price_min is not None else r.price_min
        hi = body.price_max if body.price_max is not None else r.price_max
        if lo >= hi:
            raise HTTPException(status_code=422, detail="أقل سعر يجب أن يكون أصغر من أقصى سعر")
        try:
            if body.price_min is not None or body.price_max is not None:
                r.set_price_range(lo, hi)
            if body.max_float_m is not None:
                r.set_max_float(body.max_float_m * 1e6)
            if body.min_change_pct is not None:
                r.set_min_change_pct(body.min_change_pct)
            if body.sharia is not None:
                r.set_sharia_mode(body.sharia)
            if body.extended_hours is not None:
                r.set_extended_hours(body.extended_hours)
            if body.enabled is not None:
                r.set_enabled(body.enabled)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        return r.state()

    @router.post("/api/runners/scan", dependencies=[Depends(auth)])
    async def scan_runners():
        r = app.state.runners
        if r.running:
            return {"started": False, "running": True, "state": r.state()}

        async def _run():
            try:
                await r.scan_once()
            except Exception as e:  # noqa: BLE001
                r.last_error = str(e)
                log.exception("manual runner scan failed")

        asyncio.create_task(_run())
        return {"started": True, "running": True, "state": r.state()}

    @router.post("/api/flow/{alert_id}/stop", dependencies=[Depends(auth)])
    async def stop_flow(alert_id: int):
        if not app.state.flow.stop_monitoring(alert_id):
            raise HTTPException(status_code=404, detail="لا يوجد عقد تحت المراقبة بهذا الرقم")
        return {"ok": True}

    @router.post("/api/scan", dependencies=[Depends(auth)])
    async def scan(body: ScanReq):
        sc = app.state.scanner
        out = []
        tickers = [body.ticker] if body.ticker else sc.watchlist
        for t in tickers:
            try:
                for sig in await sc.scan_ticker(t, force_last=bool(body.ticker)):
                    sent = await sc.dispatch(t, sig, force=bool(body.ticker))
                    out.append({"ticker": t, "kind": sig.kind, "close": sig.close, "target": sig.target, "stop": sig.stop, "sent": sent})
            except Exception as e:  # noqa: BLE001
                out.append({"ticker": t, "error": str(e)[:200]})
        return {"signals": out}

    return router
