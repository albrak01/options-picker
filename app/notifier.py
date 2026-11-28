"""Telegram delivery and bot commands.

Message formatting lives here too so the CLI can print exactly what Telegram
would show (`--dry-run`).
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import date
from typing import Awaitable, Callable, Optional

from .config import Settings
from .massive_client import MarketData
from .models import Direction, Pick, SelectionResult, SelectorParams

log = logging.getLogger(__name__)

DISCLAIMER = "⚠️ هذا اقتراح آلي مبني على نموذج Greeks ولا يضمن أي ربح. القرار والمخاطرة عليك."
UNIVERSE_AR = {"megacap": "الشركات الشرعية الكبرى", "all": "كل السوق", "watchlist": "قائمة المتابعة"}
SESSION_AR = {"open": "جلسة مفتوحة", "extended": "خارج الجلسة (قبل الافتتاح/بعد الإغلاق)", "closed": "مغلق", "unknown": "غير معروف"}


def _money(x: float) -> str:
    return f"{x:,.2f}$"


def _pct(x: float, digits: int = 1) -> str:
    return f"{x * 100:.{digits}f}%"


def _dir_ar(d: Direction) -> str:
    return "CALL ▲" if d == "call" else "PUT ▼"


_SIGNALS_AR = {
    "demand_break": "تكوّن منطقة طلب (اختراق قمة)",
    "supply_break": "تكوّن منطقة عرض (اختراق قاع)",
    "demand_retest": "إعادة اختبار منطقة طلب",
    "supply_retest": "إعادة اختبار منطقة عرض",
}


def _signal_ar(sig: Optional[str]) -> str:
    return _SIGNALS_AR.get(sig or "", sig or "")


def format_pick_ar(p: Pick, spot: float, rank: int) -> str:
    c = p.contract
    sign = "+" if c.contract_type == "call" else "−"
    stop_rel = "تحت" if c.contract_type == "call" else "فوق"
    status = "✅ يتجاوز حد الاحتمال المطلوب" if p.meets_target else "⚠️ تحت حد الاحتمال المطلوب"
    lines = [
        f"<b>#{rank}  {html.escape(c.ticker)}</b>",
        f"{c.contract_type.upper()} {c.strike:g} | انتهاء {c.expiration.isoformat()} ({p.dte} يوماً)",
        f"الدخول: <b>{_money(p.entry)}</b>  (Bid {c.bid:.2f} / Ask {c.ask:.2f})",
        f"🎯 الهدف +{_pct(p.target_roi, 0)}: <b>{_money(p.target_price)}</b>",
        f"🛑 الوقف −{_pct(p.stop_loss_pct, 0)}: {_money(p.stop_price)}  أو السهم {stop_rel} {_money(p.stop_underlying)}",
        f"الحركة المطلوبة للهدف: {sign}{p.required_move:.2f}$ ({_pct(p.required_move_pct)}) = {1 / p.feasibility if p.feasibility else 0:.2f}σ | "
        f"حركة 1σ للفترة: {p.expected_move:.2f}$ ({_pct(p.expected_move_pct)})",
        f"📈 احتمال لمس الهدف خلال الفترة (نموذج بلا اتجاه): <b>{_pct(p.p_touch, 0)}</b>",
        *(
            [
                f"🎯 هدف المؤشر للسهم: {_money(p.target_underlying)} ({_pct((p.target_underlying - spot) / spot)}) → "
                f"العقد عند الهدف: <b>{_pct(p.roi_at_target, 0)}</b> | احتمال الوصول: {_pct(p.p_touch_target, 0)}"
            ]
            if p.target_underlying and p.roi_at_target is not None
            else []
        ),
        f"عند حركة 1σ معك: {_pct(p.expected_roi, 0)} | عند 1σ ضدك: {_pct(p.adverse_roi, 0)}",
        f"Δ {c.delta:.2f} | Γ {c.gamma:.3f} | Θ {c.theta:.2f}/يوم | ν {c.vega:.2f} | IV {_pct(c.iv or 0, 0)}",
        f"OI {c.open_interest or 0:,} | حجم اليوم {c.volume:,} | تكلفة الوقت للفترة: {p.theta_cost:.2f}$ ({_pct(p.theta_cost_pct, 0)})",
        status,
    ]
    for w in p.warnings:
        lines.append(f"  • {html.escape(w)}")
    return "\n".join(lines)


def format_result_ar(r: SelectionResult) -> str:
    head = [
        f"🎯 <b>عقد مقترح | {html.escape(r.ticker)} {_dir_ar(r.direction)}</b>"
        + (f" | إشارة: {html.escape(_signal_ar(r.signal))}" if r.signal else ""),
        f"السهم: <b>{_money(r.underlying_price)}</b>"
        + (f" | ATR14: {r.atr14:.2f}$" if r.atr14 else "")
        + (f" | IV قريب السعر: {_pct(r.iv_atm, 0)}" if r.iv_atm else ""),
        f"أفق الاحتفاظ: {r.hold_days} أيام تداول | حركة 1σ: ±{r.expected_move:.2f}$ ({_pct(r.expected_move / r.underlying_price)})"
        + (f" من {'التقلب التاريخي' if r.move_source == 'realized' else 'التقلب الضمني' if r.move_source == 'iv' else 'تقدير افتراضي'}"),
        f"حالة السوق: {html.escape(r.market_status)}" + (" (أسعار استرشادية)" if r.indicative else ""),
        "━━━━━━━━━━━━━━",
    ]
    body: list[str] = []
    if not r.picks:
        body.append("❌ لا يوجد عقد مناسب الآن.")
    for i, p in enumerate(r.picks, 1):
        body.append(format_pick_ar(p, r.underlying_price, i))
        body.append("━━━━━━━━━━━━━━")
    tail = []
    if r.rejected:
        rej = ", ".join(f"{k}:{v}" for k, v in sorted(r.rejected.items(), key=lambda kv: -kv[1]))
        tail.append(f"فُحص {r.scanned} عقداً | مرفوض: {html.escape(rej)}")
    for w in r.warnings:
        tail.append(f"⚠️ {html.escape(w)}")
    tail.append(DISCLAIMER)
    text = "\n".join(head + body + tail)
    return text[:4000]


def format_chain_ar(ticker: str, direction: Direction, spot: float, contracts, limit: int = 12) -> str:
    rows = sorted(contracts, key=lambda c: (c.expiration, abs(c.strike - spot)))
    if not rows:
        return f"لا توجد عقود {direction} لـ {ticker} في النطاق."
    exp = rows[0].expiration
    rows = [c for c in rows if c.expiration == exp]
    rows = sorted(rows, key=lambda c: abs(c.strike - spot))[:limit]
    rows.sort(key=lambda c: c.strike)
    out = [f"<b>{html.escape(ticker)} {direction.upper()} | انتهاء {exp.isoformat()} | السهم {_money(spot)}</b>", "<pre>"]
    out.append(f"{'Strike':>7} {'Bid':>7} {'Ask':>7} {'Δ':>6} {'IV%':>5} {'OI':>8}")
    for c in rows:
        d = f"{c.delta:.2f}" if c.delta is not None else "  —  "
        iv = f"{(c.iv or 0) * 100:.0f}" if c.iv else "—"
        out.append(f"{c.strike:>7g} {c.bid:>7.2f} {c.ask:>7.2f} {d:>6} {iv:>5} {c.open_interest or 0:>8,}")
    out.append("</pre>")
    return "\n".join(out)


SelectFn = Callable[[str, Direction, int], Awaitable[SelectionResult]]


class TelegramNotifier:
    """Sends messages and (optionally) runs the command bot via long polling."""

    def __init__(self, settings: Settings, select_fn: SelectFn, client: Optional[MarketData] = None, tracker=None):
        self.settings = settings
        self.select_fn = select_fn
        self.client = client
        self.tracker = tracker
        self.scanner = None
        self.flow = None
        self.runners = None
        self._app = None

    # --------------------------------------------------------------- send
    async def send(self, text: str, chat_id: Optional[str] = None) -> None:
        if not self.settings.telegram_enabled:
            log.warning("telegram not configured; message dropped:\n%s", text)
            return
        from telegram import Bot, LinkPreviewOptions
        from telegram.constants import ParseMode

        bot = self._app.bot if self._app else Bot(self.settings.telegram_bot_token)
        await bot.send_message(
            chat_id=chat_id or self.settings.telegram_chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # ---------------------------------------------------------------- bot
    def _authorized(self, update) -> bool:
        chat = update.effective_chat
        return chat is not None and str(chat.id) == str(self.settings.telegram_chat_id)

    async def start(self) -> None:
        if not self.settings.telegram_enabled:
            log.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing; bot disabled")
            return
        from telegram.ext import Application, CommandHandler, filters

        self._app = Application.builder().token(self.settings.telegram_bot_token).build()
        for name, fn in (
            ("start", self.cmd_help), ("help", self.cmd_help), ("pick", self.cmd_pick),
            ("chain", self.cmd_chain), ("status", self.cmd_status), ("picks", self.cmd_picks),
            ("watch", self.cmd_watch), ("tf", self.cmd_tf), ("scan", self.cmd_scan), ("scanner", self.cmd_scanner),
            ("flow", self.cmd_flow), ("runners", self.cmd_runners),
        ):
            self._app.add_handler(CommandHandler(name, fn, filters=filters.UpdateType.MESSAGE))
        await self._app.initialize()
        await self._app.start()
        base = self.settings.base_public_url
        secret_ok = bool(re.fullmatch(r"[A-Za-z0-9_-]{1,256}", self.settings.webhook_secret or ""))
        if base and self.settings.webhook_secret and not secret_ok:
            log.error("WEBHOOK_SECRET must be 1-256 chars of A-Z a-z 0-9 _ - to be used as Telegram secret_token; falling back to polling")
        if base and secret_ok:
            # Webhook mode: the newest deployment's setWebhook wins, so overlapping
            # Railway deploys never fight over getUpdates.
            await self._app.bot.set_webhook(
                url=base + self.webhook_path,
                secret_token=self.settings.webhook_secret,
                allowed_updates=["message"],
                drop_pending_updates=True,
            )
            self.mode = "webhook"
            log.info("telegram webhook set to %s%s", base, self.webhook_path)
        else:
            await self._app.updater.start_polling(drop_pending_updates=True)
            self.mode = "polling"
            log.info("telegram bot polling started")

    webhook_path = "/telegram/webhook"
    mode = "off"

    async def process_update(self, data: dict) -> None:
        """Feed a raw Telegram update (from the FastAPI webhook route) to the bot."""
        if not self._app:
            return
        from telegram import Update

        if not isinstance(data, dict) or "update_id" not in data:
            raise ValueError("not a Telegram update")
        try:
            update = Update.de_json(data, self._app.bot)
        except (TypeError, AttributeError, KeyError, ValueError) as e:
            raise ValueError(f"malformed Telegram update: {e}") from e
        if update:
            await self._app.update_queue.put(update)

    async def stop(self) -> None:
        if not self._app:
            return
        try:
            if self.mode == "polling" and self._app.updater and self._app.updater.running:
                await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()
        finally:
            self._app = None
            self.mode = "off"

    async def cmd_help(self, update, context) -> None:
        if not self._authorized(update):
            return
        await update.effective_message.reply_text(
            "الأوامر:\n"
            "/pick TICKER call|put [أيام]  — اقتراح عقد (مثال: /pick NVDA call 5)\n"
            "/chain TICKER [call|put]  — سلسلة مختصرة حول السعر\n"
            "/picks  — الصفقات المقترحة قيد المتابعة\n"
            "/status  — حالة السوق والنظام\n"
            "— الماسح الداخلي —\n"
            "/watch  — عرض قائمة المتابعة | /watch add NVDA AMD | /watch remove TSLA\n"
            "/tf 15  — فريم الماسح بالدقائق (5، 15، 30، 60)\n"
            "/scan [TICKER]  — فحص فوري الآن (يعيد إرسال إشارة آخر شمعة إن وُجدت)\n"
            "/scanner on|off  — تشغيل أو إيقاف الماسح\n"
            "— تدفق السيولة على العقود —\n"
            "/flow  — الحالة وآخر التنبيهات\n"
            "/flow min 500000  — الحد الأدنى لقيمة الصفقة بالدولار\n"
            "/flow universe megacap|all|watchlist  — الشركات الشرعية الكبرى (تلقائياً) أو كل السوق أو قائمة المتابعة\n"
            "/flow mcap 100  — الحد الأدنى للقيمة السوقية بالمليار $ | /flow refresh  — إعادة بناء القائمة الآن\n"
            "/flow agree 2  — عدد الفريمات (من 3) التي يجب أن توافق\n"
            "/flow stop <رقم>  — إيقاف مراقبة عقد | /flow on|off | /flow sharia off|lenient|strict\n"
            "— الأسهم المتفجرة —\n"
            "/runners  — الحالة وآخر الأسهم | /runners on|off | /runners extended on|off  — الفحص خارج الجلسة\n"
            "/runners float 20  — أقصى تعويم بالمليون | /runners change 15  — أقل ارتفاع %\n"
            "/runners price 0.7 30  — نطاق السعر | /runners sharia off|lenient|strict  — الفحص الشرعي للنشاط"
        )

    async def cmd_pick(self, update, context) -> None:
        if not self._authorized(update):
            return
        args = context.args or []
        if len(args) < 2 or args[1].lower() not in ("call", "put"):
            await update.effective_message.reply_text("الاستخدام: /pick NVDA call [أيام الاحتفاظ 2-10]")
            return
        ticker = args[0].upper().split(":")[-1]
        direction: Direction = args[1].lower()  # type: ignore[assignment]
        days = 5
        if len(args) >= 3 and args[2].isdigit():
            days = min(max(int(args[2]), 2), 10)
        await update.effective_message.reply_text(f"⏳ أفحص سلسلة {ticker} {direction.upper()}…")
        try:
            result = await self.select_fn(ticker, direction, days)
        except Exception as e:  # noqa: BLE001
            log.exception("pick failed")
            await update.effective_message.reply_text(f"❌ فشل الاستعلام: {html.escape(str(e))[:300]}")
            return
        if self.tracker and result.picks and not result.indicative:
            try:
                self.tracker.record(result)
            except Exception:  # noqa: BLE001
                log.exception("tracker record failed")
        await self.send(format_result_ar(result), chat_id=str(update.effective_chat.id))

    async def cmd_chain(self, update, context) -> None:
        if not self._authorized(update) or not self.client:
            return
        args = context.args or []
        if not args:
            await update.effective_message.reply_text("الاستخدام: /chain NVDA [call|put]")
            return
        ticker = args[0].upper().split(":")[-1]
        direction: Direction = args[1].lower() if len(args) > 1 and args[1].lower() in ("call", "put") else "call"  # type: ignore[assignment]
        try:
            snap = await self.client.get_stock_snapshot(ticker)
            params = SelectorParams()
            from datetime import timedelta
            today = date.today()
            chain = await self.client.get_option_chain(
                ticker, direction, today + timedelta(days=params.dte_min), today + timedelta(days=params.dte_max),
                snap.price * 0.94, snap.price * 1.06,
            )
        except Exception as e:  # noqa: BLE001
            await update.effective_message.reply_text(f"❌ {html.escape(str(e))[:300]}")
            return
        await self.send(format_chain_ar(ticker, direction, snap.price, chain), chat_id=str(update.effective_chat.id))

    async def cmd_status(self, update, context) -> None:
        if not self._authorized(update):
            return
        status = "غير معروف"
        if self.client:
            try:
                status = await self.client.market_status()
            except Exception as e:  # noqa: BLE001
                status = f"خطأ: {e}"
        open_n = self.tracker.count_open() if self.tracker else 0
        sc = ""
        if self.scanner:
            last = self.scanner.last_scan.strftime("%H:%M:%S UTC") if self.scanner.last_scan else "لم يبدأ"
            sc = (
                f"\nالماسح: {'يعمل' if self.scanner.enabled else 'متوقف'} | فريم {self.scanner.timeframe_min} دقيقة | "
                f"{len(self.scanner.watchlist)} رموز | آخر فحص: {last}"
                + (f"\nآخر خطأ: {html.escape(self.scanner.last_error)[:150]}" if self.scanner.last_error else "")
            )
        await update.effective_message.reply_text(f"السوق: {status}\nصفقات قيد المتابعة: {open_n}{sc}\nالنظام يعمل ✅")

    async def cmd_watch(self, update, context) -> None:
        if not self._authorized(update) or not self.scanner:
            return
        from .web import norm_ticker

        try:
            args = [a.upper() if i == 0 and a.upper() in ("ADD", "REMOVE", "SET") else norm_ticker(a) for i, a in enumerate(context.args or [])]
        except ValueError as e:
            await update.effective_message.reply_text(f"❌ {html.escape(str(e))}")
            return
        if args and args[0] == "ADD" and len(args) > 1:
            self.scanner.set_watchlist(self.scanner.watchlist + args[1:])
        elif args and args[0] == "REMOVE" and len(args) > 1:
            self.scanner.set_watchlist([t for t in self.scanner.watchlist if t not in args[1:]])
        elif args and args[0] == "SET" and len(args) > 1:
            self.scanner.set_watchlist(args[1:])
        await update.effective_message.reply_text(
            "قائمة المتابعة (" + str(len(self.scanner.watchlist)) + "): " + ", ".join(self.scanner.watchlist)
        )

    async def cmd_tf(self, update, context) -> None:
        if not self._authorized(update) or not self.scanner:
            return
        from .scanner import TIMEFRAMES

        args = context.args or []
        if args and args[0].isdigit() and int(args[0]) in TIMEFRAMES:
            self.scanner.set_timeframe(int(args[0]))
        elif args:
            await update.effective_message.reply_text("القيم المسموحة: " + ", ".join(map(str, TIMEFRAMES)))
        await update.effective_message.reply_text(f"فريم الماسح: {self.scanner.timeframe_min} دقيقة")

    async def cmd_scanner(self, update, context) -> None:
        if not self._authorized(update) or not self.scanner:
            return
        args = [a.lower() for a in (context.args or [])]
        if args and args[0] in ("on", "off"):
            self.scanner.set_enabled(args[0] == "on")
        await update.effective_message.reply_text("الماسح: " + ("يعمل ✅" if self.scanner.enabled else "متوقف ⏸"))

    async def cmd_scan(self, update, context) -> None:
        if not self._authorized(update) or not self.scanner:
            return
        from .web import norm_ticker

        try:
            args = [norm_ticker(a) for a in (context.args or [])]
        except ValueError as e:
            await update.effective_message.reply_text(f"❌ {html.escape(str(e))}")
            return
        tickers = args or self.scanner.watchlist
        await update.effective_message.reply_text(f"⏳ أفحص {len(tickers)} رمزاً على فريم {self.scanner.timeframe_min} دقيقة…")
        found = 0
        for t in tickers:
            try:
                for sig in await self.scanner.scan_ticker(t, force_last=bool(args)):
                    if await self.scanner.dispatch(t, sig, force=bool(args)):
                        found += 1
            except Exception as e:  # noqa: BLE001
                await update.effective_message.reply_text(f"❌ {t}: {html.escape(str(e))[:200]}")
        if not found:
            await update.effective_message.reply_text("لا توجد إشارة على آخر شمعة مكتملة.")

    async def cmd_flow(self, update, context) -> None:
        if not self._authorized(update) or not self.flow:
            return
        args = [a.lower() for a in (context.args or [])]
        f = self.flow
        try:
            if args[:1] == ["on"]:
                f.set_enabled(True)
            elif args[:1] == ["off"]:
                f.set_enabled(False)
            elif args[:1] == ["min"] and len(args) > 1:
                import re as _re
                m = _re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", args[1].replace(",", ""))
                if not m:
                    raise ValueError("الاستخدام: /flow min 500000 أو 500k أو 1.5m")
                f.set_min_premium(float(m.group(1)) * {"": 1.0, "k": 1e3, "m": 1e6}[m.group(2)])
            elif args[:1] == ["universe"] and len(args) > 1:
                f.set_universe(args[1])
                f.kick_refresh()
            elif args[:1] == ["mcap"] and len(args) > 1:
                f.set_min_mcap(float(args[1].replace(",", "")) * 1e9)
                f.kick_refresh()
            elif args[:1] == ["refresh"]:
                if f.kick_refresh(force=True):
                    await update.effective_message.reply_text("⏳ تُعاد الآن بناء قائمة الشركات الشرعية الكبرى…")
            elif args[:1] == ["agree"] and len(args) > 1:
                f.set_min_agree(int(args[1]))
            elif args[:1] == ["sharia"] and len(args) > 1:
                f.set_sharia_mode(args[1])
            elif args[:1] == ["stop"] and len(args) > 1:
                if not f.stop_monitoring(int(args[1])):
                    raise ValueError(f"لا يوجد عقد تحت المراقبة برقم {int(args[1])}")
        except (ValueError, IndexError) as e:
            await update.effective_message.reply_text(f"❌ {html.escape(str(e))}")
            return
        st = f.state()
        scope = UNIVERSE_AR.get(st["universe"], st["universe"])
        if st["universe"] == "megacap":
            scope += f" ({st['universe_size']} شركة بقيمة ≥ {st['min_mcap'] / 1e9:.0f} مليار $" + (
                f"، آخر تحديث {html.escape(st['universe_at'][:16].replace('T', ' '))} UTC)" if st.get("universe_at") else "، لم تُبنَ بعد)")
            if st.get("universe_error"):
                scope += f" ⚠️ {html.escape(st['universe_error'])[:120]}"
        lines = [
            f"<b>تدفق السيولة</b>: {'يعمل' if st['enabled'] else 'متوقف'} | البث: {'متصل' if st['connected'] else 'غير متصل'}",
            f"الحد الأدنى: {st['min_premium']:,.0f}$ | النطاق: {scope} | توافق {st['min_agree']}/{len(st['timeframes'])} فريمات",
            f"صفقات اليوم: {st['stats']['trades']:,} | كبيرة: {st['stats']['big']} | تنبيهات: {st['stats']['alerts']} | مرفوضة: {st['stats']['rejected']} | تحت المراقبة: {st['monitored']}",
        ]
        for a in f.list_alerts(5):
            lines.append(
                f"• #{a['id']} {html.escape(a['contract'])} {a['premium'] / 1e6:.2f}M$ {a['side']} {a['opening']} "
                f"[{a['verdict']}/{a['status']}] آخر {a['last_price'] or 0:.2f}"
            )
        await self.send("\n".join(lines), chat_id=str(update.effective_chat.id))

    async def cmd_runners(self, update, context) -> None:
        if not self._authorized(update) or not self.runners:
            return
        args = [a.lower() for a in (context.args or [])]
        r = self.runners
        try:
            if args[:1] == ["on"]:
                r.set_enabled(True)
            elif args[:1] == ["off"]:
                r.set_enabled(False)
            elif args[:1] == ["float"] and len(args) > 1:
                r.set_max_float(float(args[1]) * 1e6)
            elif args[:1] == ["change"] and len(args) > 1:
                r.set_min_change_pct(float(args[1]))
            elif args[:1] == ["price"] and len(args) > 2:
                r.set_price_range(float(args[1]), float(args[2]))
            elif args[:1] == ["price"] and len(args) > 1:
                r.set_price_max(float(args[1]))
            elif args[:1] == ["sharia"] and len(args) > 1:
                r.set_sharia_mode(args[1])
            elif args[:1] == ["extended"] and len(args) > 1 and args[1] in ("on", "off"):
                r.set_extended_hours(args[1] == "on")
        except (ValueError, IndexError) as e:
            await update.effective_message.reply_text(f"❌ {html.escape(str(e))}")
            return
        st = r.state()
        lines = [
            f"<b>الأسهم المتفجرة</b>: {'يعمل' if st['enabled'] else 'متوقف'} | سعر {st['price_min']:.2f}–{st['price_max']:.0f}$ | ارتفاع ≥ {st['min_change_pct']:.0f}% | "
            f"حجم ≥ {st['min_rvol10']:.0f}× | {'تعويم: بلا حد' if not st['max_float'] else f"تعويم ≤ {st['max_float'] / 1e6:.0f}M"} | الفحص الشرعي: {st['sharia']}"
            + (" | فحص جارٍ الآن" if st.get("running") else ""),
            f"تلقائي كل {st['interval_sec']} ث | {SESSION_AR.get(st['session'], st['session'])} | خارج الجلسة: {'نعم' if st['extended_hours'] else 'لا'} | "
            + ("يفحص الآن ✅" if st.get("active") else "بانتظار الجلسة ⏸"),
            f"آخر فحص: {st['last_scan'] or 'لم يبدأ'} | مفحوص {st['stats']['scanned']:,} | مرشحون {st['stats']['candidates']} | تنبيهات {st['stats']['alerts']}",
        ]
        for c in (st.get("candidates") or [])[:5]:
            lines.append(f"• مرشح {html.escape(c['ticker'])} {c['price']:.2f}$ ({c['change_pct']:+.0f}%) — {html.escape(c.get('why') or {'alerted': 'أُرسل', 'pending': 'بانتظار التقييم'}.get(c['status'], c['status']))}")
        for a in r.list_alerts(6):
            lines.append(f"• {html.escape(a['ticker'])} {a['price']:.2f}$ ({a['change_pct']:+.0f}%) {a['kind']} دخول {a['entry'] or 0:.2f} جني {a['tp'] or 0:.2f} وقف {a['stop'] or 0:.2f}")
        await self.send("\n".join(lines), chat_id=str(update.effective_chat.id))

    async def cmd_picks(self, update, context) -> None:
        if not self._authorized(update):
            return
        if not self.tracker:
            await update.effective_message.reply_text("المتابعة غير مفعلة.")
            return
        rows = self.tracker.list_open()
        if not rows:
            await update.effective_message.reply_text("لا توجد صفقات قيد المتابعة.")
            return
        lines = ["<b>الصفقات قيد المتابعة</b>"]
        for r in rows:
            lines.append(
                f"• {html.escape(r['contract'])} دخول {r['entry']:.2f} هدف {r['target']:.2f} وقف {r['stop']:.2f}"
                + (f" | آخر {r['last_price']:.2f}" if r["last_price"] else "")
            )
        await self.send("\n".join(lines), chat_id=str(update.effective_chat.id))
