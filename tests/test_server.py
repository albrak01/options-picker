import asyncio
import json
from datetime import date

import httpx
import pytest

from app.config import Settings
from app.massive_client import FixtureClient
from app.notifier import TelegramNotifier, format_result_ar
from app.server import create_app
from app.tracker import Tracker


class CapturingNotifier(TelegramNotifier):
    def __init__(self, settings):
        super().__init__(settings, None)
        self.sent: list[str] = []

    async def send(self, text, chat_id=None):
        self.sent.append(text)

    async def start(self):
        pass

    async def stop(self):
        pass


@pytest.fixture
def harness(tmp_path):
    settings = Settings(WEBHOOK_SECRET="s3cret", TRACKER_DB_PATH=str(tmp_path / "t.sqlite3"), MASSIVE_API_KEY="x")
    notifier = CapturingNotifier(settings)
    tracker = Tracker(settings.tracker_db_path)
    app = create_app(settings=settings, client=FixtureClient("tests/fixtures"), notifier=notifier, tracker=tracker, start_background=False)
    return app, notifier, tracker


def test_healthz(harness):
    app, _, _ = harness

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                return await c.get("/healthz")

    r = asyncio.run(go())
    assert r.status_code == 200 and r.json()["ok"] is True


def test_telegram_webhook_route_requires_header(harness):
    app, notifier, _ = harness

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                bad = await c.post("/telegram/webhook", json={"update_id": 1})
                good = await c.post("/telegram/webhook", json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
                return bad, good

    bad, good = asyncio.run(go())
    assert bad.status_code == 401 and good.status_code == 200


def test_process_update_rejects_garbage_when_bot_started():
    from app.notifier import TelegramNotifier
    from app.config import Settings

    n = TelegramNotifier(Settings(TELEGRAM_BOT_TOKEN="123:abc", TELEGRAM_CHAT_ID="1"), None)

    class FakeApp:
        bot = None

        class update_queue:  # noqa: N801
            @staticmethod
            async def put(u):
                pass

    n._app = FakeApp()
    for body in ({}, [1], "x", {"update_id": "x", "message": 5}):
        try:
            asyncio.run(n.process_update(body))
        except ValueError:
            continue
        except Exception as e:  # noqa: BLE001
            raise AssertionError(f"unexpected {type(e).__name__} for {body!r}")
        if body != {"update_id": "x", "message": 5}:
            raise AssertionError(f"accepted garbage {body!r}")


def test_format_result_is_html_safe_and_short(harness):
    app, _, _ = harness
    from app import selector
    from app.models import SelectorParams

    r = asyncio.run(selector.select(FixtureClient("tests/fixtures"), "NVDA", "put", SelectorParams(), as_of=date(2026, 10, 29), now_ns=1793312464594625015))
    txt = format_result_ar(r)
    assert len(txt) <= 4000
    assert "<b>" in txt and "PUT" in txt


def test_dashboard_requires_token_and_serves_state(harness):
    app, notifier, _ = harness

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                page = await c.get("/")
                no = await c.get("/api/state")
                bad = await c.post("/api/login", headers={"X-Dash-Token": "wrong"})
                hdr = {"X-Dash-Token": "s3cret"}
                st = await c.get("/api/state", headers=hdr)
                upd = await c.post("/api/scanner", json={"enabled": False, "timeframe_min": 5, "watchlist": ["nvda", "NASDAQ:AMD", ""]}, headers=hdr)
                pk = await c.post("/api/pick", json={"ticker": "NVDA", "direction": "put", "days": 3, "send": True}, headers=hdr)
                return page, no, bad, st, upd, pk

    page, no, bad, st, upd, pk = asyncio.run(go())
    assert page.status_code == 200 and 'dir="rtl"' in page.text and "لوحة التحكم" in page.text
    assert no.status_code == 401 and bad.status_code == 401
    assert st.status_code == 200 and st.json()["scanner"]["watchlist"] and st.json()["market"] == "closed"
    assert upd.json()["enabled"] is False and upd.json()["timeframe_min"] == 5 and upd.json()["watchlist"] == ["NVDA", "AMD"]
    assert pk.status_code == 200 and "PUT" in pk.json()["html"] and pk.json()["result"]["ticker"] == "NVDA"
    assert len(notifier.sent) == 1


def test_removed_tradingview_endpoint_and_docs(harness):
    app, _, _ = harness

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                return await c.post("/tv-alert", json={}), await c.get("/docs"), await c.get("/openapi.json")

    tv, docs, oa = asyncio.run(go())
    assert tv.status_code == 404 and docs.status_code == 404 and oa.status_code == 404


def test_dashboard_pick_is_tracked_and_errors_are_502(tmp_path):
    settings = Settings(WEBHOOK_SECRET="s3cret", TRACKER_DB_PATH=str(tmp_path / "t.sqlite3"), MASSIVE_API_KEY="x")
    notifier = CapturingNotifier(settings)
    tracker = Tracker(settings.tracker_db_path)
    app = create_app(settings=settings, client=FixtureClient("tests/fixtures"), notifier=notifier, tracker=tracker, start_background=False)

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                hdr = {"X-Dash-Token": "s3cret"}
                ok = await c.post("/api/pick", json={"ticker": "nasdaq:nvda", "direction": "call"}, headers=hdr)
                bad = await c.post("/api/pick", json={"ticker": "../x", "direction": "call"}, headers=hdr)
                missing = await c.post("/api/pick", json={"ticker": "ZZZZ", "direction": "call"}, headers=hdr)
                wl = await c.post("/api/scanner", json={"watchlist": ["NVDA", "../../v3"]}, headers=hdr)
                tf = await c.post("/api/scanner", json={"timeframe_min": 7}, headers=hdr)
                return ok, bad, missing, wl, tf

    ok, bad, missing, wl, tf = asyncio.run(go())
    assert ok.status_code == 200 and ok.json()["result"]["ticker"] == "NVDA"
    assert tracker.count_open() == 0          # fixture market is closed -> indicative -> not journaled
    assert bad.status_code == 422 and missing.status_code == 502
    assert wl.status_code == 422 and tf.status_code == 422


def test_flow_api(harness):
    app, _, _ = harness

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                hdr = {"X-Dash-Token": "s3cret"}
                st = await c.get("/api/state", headers=hdr)
                upd = await c.post("/api/flow", json={"min_premium": 750000, "universe": "watchlist", "min_agree": 3, "enabled": False}, headers=hdr)
                bad = await c.post("/api/flow", json={"universe": "everything"}, headers=hdr)
                return st, upd, bad

    st, upd, bad = asyncio.run(go())
    assert st.status_code == 200 and "flow" in st.json() and st.json()["flow_alerts"] == []
    assert st.json()["flow"]["universe"] == "megacap" and st.json()["flow_universe"]["mode"] == "megacap" and st.json()["session"] == "extended"
    assert upd.json()["min_premium"] == 750000 and upd.json()["universe"] == "watchlist" and upd.json()["enabled"] is False
    assert bad.status_code == 422


def test_megacap_universe_api_builds_from_fixtures(harness):
    app, _, _ = harness

    async def go():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                hdr = {"X-Dash-Token": "s3cret"}
                upd = await c.post("/api/flow", json={"universe": "megacap", "min_mcap_b": 100}, headers=hdr)
                for _ in range(50):                      # the save kicks a background rebuild
                    await asyncio.sleep(0.02)
                    if not app.state.flow.megacap_refreshing and app.state.flow.megacap_at:
                        break
                st = await c.get("/api/state", headers=hdr)
                again = await c.post("/api/flow/universe/refresh", json={}, headers=hdr)
                bad = await c.post("/api/flow", json={"min_mcap_b": 0.5}, headers=hdr)
                rn = await c.post("/api/runners", json={"extended_hours": False}, headers=hdr)
                return upd, st, again, bad, rn

    upd, st, again, bad, rn = asyncio.run(go())
    assert upd.status_code == 200 and upd.json()["universe"] == "megacap" and upd.json()["min_mcap"] == 100e9
    u = st.json()["flow_universe"]
    assert [r["ticker"] for r in u["included"]] == ["NVDA", "GOOG", "MAR"]            # insurer + bank excluded, 5B company below the cap
    assert {r["ticker"] for r in u["excluded"]} == {"BRK.B", "JPM"} and u["error"] is None and st.json()["flow"]["universe_size"] == 3
    assert again.status_code == 200 and again.json()["started"] is True
    assert bad.status_code == 422
    assert rn.status_code == 200 and rn.json()["extended_hours"] is False and rn.json()["session"] == "unknown"
