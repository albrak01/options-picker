"""Entry / take-profit / stop plan from the Khairan Zones Stack run on the
instrument's own bars (used for option contracts and for stocks).

entry : top of the nearest demand zone at or below the current price on the
        entry timeframes (nearest wins); current price if inside a zone;
        market price if none.
tp    : nearest green line (demand-zone measured-move target) above the price
        on the tp timeframes; +target_pct if none.
stop  : bottom of the entry zone, else -drop_pct.
"""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

from .models import Bar
from .zones import ZonesStack

log = logging.getLogger(__name__)

BarsFn = Callable[[str, int], Awaitable[list[Bar]]]   # (symbol, timeframe_min) -> completed bars


async def build_plan(
    bars_fn: BarsFn,
    sym: str,
    price: float,
    entry_tfs: list[int],
    tp_tfs: list[int],
    prd: int,
    target_pct: float,
    drop_pct: float,
) -> dict:
    plan: dict = {"price": price, "entry": None, "entry_tf": None, "zone_top": None, "zone_bottom": None,
                  "entry_in_zone": False, "tp": None, "tp_tf": None, "stop": None, "bars": {}, "alt": []}
    best = None
    for tf in entry_tfs:
        try:
            bars = await bars_fn(sym, tf)
        except Exception as e:  # noqa: BLE001
            log.warning("bars %s %dm failed: %s", sym, tf, e)
            bars = []
        plan["bars"][str(tf)] = len(bars)
        if len(bars) < 2 * prd + 3:
            continue
        st = ZonesStack(prd=prd)
        for b in bars:
            st.update(b)
        for z in st.demand:
            if z.top <= price or z.bottom <= price <= z.top:
                cand = {"tf": tf, "top": z.top, "bottom": z.bottom, "target": z.target, "inside": z.bottom <= price <= z.top}
                plan["alt"].append(cand)
                if best is None or cand["top"] > best["top"] or (cand["top"] == best["top"] and cand["inside"]):
                    best = cand
    if best:
        plan.update(entry=price if best["inside"] else best["top"], entry_tf=best["tf"], zone_top=best["top"],
                    zone_bottom=best["bottom"], entry_in_zone=best["inside"], stop=best["bottom"])
        plan["alt"] = [a for a in plan["alt"] if a is not best]
    else:
        plan.update(entry=price, stop=price * (1 - drop_pct))
    tp_best = None
    for tf in tp_tfs:
        try:
            bars = await bars_fn(sym, tf)
        except Exception as e:  # noqa: BLE001
            log.warning("bars %s %dm failed: %s", sym, tf, e)
            bars = []
        plan["bars"][str(tf)] = len(bars)
        if len(bars) < 2 * prd + 3:
            continue
        st = ZonesStack(prd=prd)
        for b in bars:
            st.update(b)
        for z in st.demand:
            if z.target > price and (tp_best is None or z.target < tp_best[0]):
                tp_best = (z.target, tf)
    if tp_best:
        plan.update(tp=tp_best[0], tp_tf=tp_best[1])
    else:
        plan.update(tp=price * (1 + target_pct))
    return plan


def format_plan_ar(plan: dict, target_pct: float, drop_pct: float, entry_tfs: list[int], tp_tfs: list[int], price_label: str) -> list[str]:
    if not plan:
        return ["📍 خطة الدخول: تعذّر جلب الشموع"]
    price = plan["price"]
    bars_txt = " ".join(f"{tf}د:{n}" for tf, n in plan.get("bars", {}).items())
    if plan.get("zone_top") is not None:
        if plan.get("entry_in_zone"):
            entry_txt = (f"السعر الآن داخل منطقة طلب على فريم {plan['entry_tf']}د ({plan['zone_bottom']:.2f}–{plan['zone_top']:.2f}) "
                         f"→ الدخول المقترح <b>{plan['entry']:.2f}$</b>")
        else:
            entry_txt = (f"الدخول المقترح <b>{plan['entry']:.2f}$</b> عند أقرب منطقة طلب على فريم {plan['entry_tf']}د "
                         f"({plan['zone_bottom']:.2f}–{plan['zone_top']:.2f}، {(plan['entry'] / price - 1):+.0%} من {price_label})")
    else:
        tfs = " و".join(str(t) for t in entry_tfs)
        entry_txt = f"لا منطقة طلب قريبة تحت السعر على {tfs} دقيقة → الدخول بسعر السوق <b>{price:.2f}$</b>"
    lines = [f"📍 {price_label}: {price:.2f}$ | {entry_txt}"]
    if plan.get("tp_tf"):
        lines.append(f"🎯 جني الربح المقترح: <b>{plan['tp']:.2f}$</b> (أقرب خط أخضر على فريم {plan['tp_tf']}د، {(plan['tp'] / (plan['entry'] or price) - 1):+.0%} من الدخول)")
    else:
        tfs = " و".join(str(t) for t in tp_tfs)
        lines.append(f"🎯 لا خط أخضر فوق السعر على {tfs} دقائق → جني ربح افتراضي <b>{plan['tp']:.2f}$</b> (+{target_pct:.0%})")
    stop_src = "قاع منطقة الدخول" if plan.get("zone_bottom") is not None else f"−{drop_pct:.0%}"
    lines.append(f"🛑 وقف الخسارة: <b>{plan['stop']:.2f}$</b> ({stop_src}) | الشموع المتاحة: {bars_txt}")
    for a in plan.get("alt", [])[:2]:
        lines.append(f"   • منطقة بديلة {a['tf']}د: {a['bottom']:.2f}–{a['top']:.2f}")
    return lines
