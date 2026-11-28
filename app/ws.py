"""Massive options WebSocket client: trades firehose (T.*) plus per-contract
quotes (Q.<sym>) for monitored contracts. Reconnects with backoff and
re-subscribes. Every parsed message is handed to FlowEngine.on_message; an
exception there is logged and never tears the connection down.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Awaitable, Callable, Optional

log = logging.getLogger(__name__)
AUTH_FAIL_BACKOFF = 300.0


class MassiveOptionsStream:
    def __init__(self, url: str, api_key: str, on_message: Callable[[dict], Awaitable[None]],
                 status_cb: Optional[Callable[[bool, Optional[str]], None]] = None):
        self.url = url
        self.api_key = api_key
        self.on_message = on_message
        self.status_cb = status_cb
        self.subs: set[str] = {"T.*"}
        self._ws = None
        self._stop = False
        self.last_error: Optional[str] = None

    def _status(self, ok: bool, reason: Optional[str] = None) -> None:
        if self.status_cb:
            try:
                self.status_cb(ok, reason)
            except Exception:  # noqa: BLE001
                log.exception("status_cb failed")

    async def _send(self, payload: dict) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps(payload))
        except Exception as e:  # noqa: BLE001
            log.debug("ws send failed (%s); will resubscribe on reconnect", e)

    async def subscribe(self, channel: str) -> None:
        self.subs.add(channel)
        await self._send({"action": "subscribe", "params": channel})

    async def unsubscribe(self, channel: str) -> None:
        if channel == "T.*":
            return
        self.subs.discard(channel)
        await self._send({"action": "unsubscribe", "params": channel})

    def stop(self) -> None:
        self._stop = True

    async def run(self) -> None:
        import websockets

        backoff = 1.0
        while not self._stop:
            auth_failed = False
            try:
                async with websockets.connect(self.url, ping_interval=20, ping_timeout=20, max_size=2**22, max_queue=4096) as ws:
                    self._ws = ws
                    await ws.send(json.dumps({"action": "auth", "params": self.api_key}))
                    authed = False
                    async for raw in ws:
                        try:
                            msgs = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(msgs, list):
                            msgs = [msgs]
                        for m in msgs:
                            if not isinstance(m, dict):
                                continue
                            if m.get("ev") == "status":
                                st = m.get("status")
                                if st == "auth_success" and not authed:
                                    authed = True
                                    await ws.send(json.dumps({"action": "subscribe", "params": ",".join(sorted(self.subs))}))
                                    self.last_error = None
                                    self._status(True, None)
                                    backoff = 1.0
                                    log.info("massive ws authenticated; %d subscriptions", len(self.subs))
                                elif st == "auth_failed":
                                    auth_failed = True
                                    self.last_error = f"auth failed: {m.get('message')}"
                                    log.error("massive ws %s", self.last_error)
                                continue
                            try:
                                await self.on_message(m)
                            except asyncio.CancelledError:
                                raise
                            except Exception:  # noqa: BLE001
                                log.exception("flow on_message failed for %s", m.get("sym"))
                        if auth_failed:
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = f"disconnected: {e}"
                log.warning("massive ws disconnected: %s", e)
            finally:
                self._ws = None
                self._status(False, self.last_error)
            if self._stop:
                break
            delay = AUTH_FAIL_BACKOFF if auth_failed else backoff
            await asyncio.sleep(delay + random.uniform(0, 0.5))
            backoff = min(backoff * 2, 60.0)
