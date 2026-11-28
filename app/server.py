"""FastAPI app: built-in scanner + Telegram bot + web dashboard + tracker loop."""
from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from . import selector
from .config import Settings, get_settings
from .massive_client import MarketData, MassiveClient
from .models import Direction, SelectionResult, SelectorParams
from .notifier import TelegramNotifier, format_result_ar
from .flow import FlowEngine
from .runners import RunnerScanner
from .scanner import Scanner
from .ws import MassiveOptionsStream
from .web import make_router
from .tracker import Tracker

log = logging.getLogger(__name__)


def create_app(
    settings: Optional[Settings] = None,
    client: Optional[MarketData] = None,
    notifier: Optional[TelegramNotifier] = None,
    tracker: Optional[Tracker] = None,
    start_background: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    async def do_select(
        ticker: str,
        direction: Direction,
        hold_days: int,
        source_price: Optional[float] = None,
        target_price: Optional[float] = None,
        stop_underlying: Optional[float] = None,
        signal: Optional[str] = None,
    ) -> SelectionResult:
        params = SelectorParams(hold_days=hold_days, underlying_target=target_price, stop_underlying_override=stop_underlying)
        return await selector.select(app.state.client, ticker, direction, params, source_price=source_price, signal=signal)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.client = client or MassiveClient(settings.massive_api_key, settings.massive_base_url)
        app.state.tracker = tracker or Tracker(settings.tracker_db_path)
        app.state.notifier = notifier or TelegramNotifier(settings, lambda t, d, h: do_select(t, d, h), app.state.client, app.state.tracker)
        app.state.scanner = Scanner(settings, app.state.client, do_select, app.state.notifier.send, tracker=app.state.tracker)
        app.state.notifier.scanner = app.state.scanner
        app.state.stream = None
        def _ws_status(ok: bool, reason: Optional[str]) -> None:
            app.state.flow.connected = ok
            if reason:
                app.state.flow.last_error = reason

        if settings.massive_api_key and start_background:
            app.state.stream = MassiveOptionsStream(settings.massive_ws_url, settings.massive_api_key,
                                                    lambda m: app.state.flow.on_message(m), status_cb=_ws_status)
        app.state.flow = FlowEngine(
            settings, app.state.client, app.state.notifier.send, app.state.scanner.bars_for,
            watchlist_fn=lambda: app.state.scanner.watchlist,
            subscribe_fn=(app.state.stream.subscribe if app.state.stream else None),
            unsubscribe_fn=(app.state.stream.unsubscribe if app.state.stream else None),
        )
        app.state.notifier.flow = app.state.flow
        app.state.runners = RunnerScanner(settings, app.state.client, app.state.notifier.send)
        app.state.notifier.runners = app.state.runners
        tasks: list[asyncio.Task] = []
        if start_background:
            await app.state.notifier.start()
            tasks.append(asyncio.create_task(_tracker_loop(app)))
            tasks.append(asyncio.create_task(app.state.scanner.loop()))
            tasks.append(asyncio.create_task(app.state.runners.loop()))
            tasks.append(asyncio.create_task(app.state.flow.universe_loop()))
            if app.state.stream:
                tasks.append(asyncio.create_task(app.state.stream.run()))
                for sym in list(app.state.flow.monitored):
                    app.state.stream.subs.add(f"Q.{sym}")
        try:
            yield
        finally:
            if app.state.stream:
                app.state.stream.stop()
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await app.state.flow.aclose()
            if start_background:
                await app.state.notifier.stop()
            aclose = getattr(app.state.client, "aclose", None)
            if aclose:
                await aclose()

    app = FastAPI(title="options-picker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.do_select = do_select
    app.include_router(make_router(app))

    @app.post("/telegram/webhook")
    async def telegram_webhook(request: Request):
        secret = app.state.settings.webhook_secret
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secret or not hmac.compare_digest(header.encode("utf-8"), secret.encode("utf-8")):
            raise HTTPException(status_code=401, detail="bad secret")
        try:
            data = json.loads(await request.body())
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="body must be JSON")
        try:
            await app.state.notifier.process_update(data)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"ok": True}

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "telegram": getattr(app.state.notifier, "mode", "off")}

    return app


async def _tracker_loop(app: FastAPI) -> None:
    settings: Settings = app.state.settings
    last_oi: Optional[float] = None
    while True:
        try:
            status = await app.state.client.market_status()
            if status == "open" and app.state.tracker.count_open():
                events = await app.state.tracker.check_open(app.state.client)
                for ev in events:
                    await app.state.notifier.send(ev)
            if status == "open" and (last_oi is None or time.monotonic() - last_oi > 3600):
                last_oi = time.monotonic()
                await app.state.flow.expire_old()
                for note in await app.state.flow.daily_oi_check():
                    await app.state.notifier.send(note)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("tracker loop error")
        await asyncio.sleep(settings.tracker_poll_seconds)


app = create_app()
