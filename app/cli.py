"""Command line entry points.

  python -m app.cli pick NVDA call [--days 5] [--fixture-dir tests/fixtures] [--send] [--json]
  python -m app.cli chain NVDA [put] [--fixture-dir ...]
  python -m app.cli dump NVDA call --out tests/fixtures      # save live responses as fixtures
  python -m app.cli track                                     # one tracker pass (prints events)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from . import selector
from .config import get_settings
from .massive_client import FixtureClient, MassiveClient
from .models import SelectorParams
from .notifier import TelegramNotifier, format_chain_ar, format_result_ar
from .tracker import Tracker


def _client(args):
    if getattr(args, "fixture_dir", None):
        return FixtureClient(args.fixture_dir)
    s = get_settings()
    return MassiveClient(s.massive_api_key, s.massive_base_url)


def _html_to_text(s: str) -> str:
    return re.sub(r"</?(b|i|pre|code)>", "", s)


async def cmd_pick(args) -> int:
    client = _client(args)
    params = SelectorParams(hold_days=args.days, target_roi=args.target)
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    result = await selector.select(client, args.ticker, args.direction, params, as_of=as_of)
    if args.json:
        print(result.model_dump_json(indent=1))
    else:
        print(_html_to_text(format_result_ar(result)))
    if args.send:
        s = get_settings()
        n = TelegramNotifier(s, None)  # type: ignore[arg-type]
        await n.send(format_result_ar(result))
        print("\n[sent to Telegram]")
    aclose = getattr(client, "aclose", None)
    if aclose:
        await aclose()
    return 0


async def cmd_chain(args) -> int:
    client = _client(args)
    snap = await client.get_stock_snapshot(args.ticker)
    p = SelectorParams()
    today = date.fromisoformat(args.as_of) if args.as_of else date.today()
    chain = await client.get_option_chain(
        args.ticker, args.direction, today + timedelta(days=p.dte_min), today + timedelta(days=p.dte_max),
        snap.price * 0.94, snap.price * 1.06,
    )
    print(_html_to_text(format_chain_ar(args.ticker, args.direction, snap.price, chain)))
    aclose = getattr(client, "aclose", None)
    if aclose:
        await aclose()
    return 0


async def cmd_dump(args) -> int:
    """Save raw Massive responses so the selector can be tested offline."""
    s = get_settings()
    client = MassiveClient(s.massive_api_key, s.massive_base_url)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    t = args.ticker.upper()
    today = date.today()
    snap_raw = await client._get(f"/v2/snapshot/locale/us/markets/stocks/tickers/{t}")
    spot = snap_raw["ticker"]["lastTrade"]["p"]
    p = SelectorParams()
    chain_items = []
    for ct in ("call", "put"):
        chain_items += await client._get_all_pages(
            f"/v3/snapshot/options/{t}",
            {
                "contract_type": ct,
                "expiration_date.gte": (today + timedelta(days=p.dte_min)).isoformat(),
                "expiration_date.lte": (today + timedelta(days=p.dte_max)).isoformat(),
                "strike_price.gte": round(spot * (1 - p.strike_window_pct), 2),
                "strike_price.lte": round(spot * (1 + p.strike_window_pct), 2),
                "limit": 250,
            },
        )
    bars_raw = await client._get(
        f"/v2/aggs/ticker/{t}/range/1/day/{(today - timedelta(days=70)).isoformat()}/{today.isoformat()}",
        {"adjusted": "true", "sort": "asc", "limit": 500},
    )
    status_raw = await client._get("/v1/marketstatus/now")
    (out / f"{t.lower()}_snapshot.json").write_text(json.dumps(snap_raw, indent=1))
    (out / f"{t.lower()}_chain.json").write_text(json.dumps({"status": "OK", "results": chain_items}, indent=1))
    (out / f"{t.lower()}_bars.json").write_text(json.dumps(bars_raw, indent=1))
    (out / "market_status.json").write_text(json.dumps(status_raw, indent=1))
    await client.aclose()
    print(f"saved {len(chain_items)} contracts, {len(bars_raw.get('results', []))} bars to {out}")
    return 0


async def cmd_track(args) -> int:
    s = get_settings()
    client = _client(args)
    tracker = Tracker(s.tracker_db_path)
    events = await tracker.check_open(client)
    for ev in events:
        print(ev)
    print(f"open: {tracker.count_open()} | stats: {tracker.stats()}")
    if args.send and events:
        n = TelegramNotifier(s, None)  # type: ignore[arg-type]
        for ev in events:
            await n.send(ev)
    aclose = getattr(client, "aclose", None)
    if aclose:
        await aclose()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="options-picker")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("pick", help="suggest a contract")
    sp.add_argument("ticker")
    sp.add_argument("direction", choices=["call", "put"])
    sp.add_argument("--days", type=int, default=5, choices=range(2, 11), metavar="2-10", help="expected holding period in trading days (2-10)")
    sp.add_argument("--target", type=float, default=0.30, help="target ROI, e.g. 0.30")
    sp.add_argument("--fixture-dir", help="use saved JSON instead of the live API")
    sp.add_argument("--as-of", help="YYYY-MM-DD (for fixtures)")
    sp.add_argument("--send", action="store_true", help="also send to Telegram")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_pick)

    sc = sub.add_parser("chain", help="compact chain around the money")
    sc.add_argument("ticker")
    sc.add_argument("direction", nargs="?", choices=["call", "put"], default="call")
    sc.add_argument("--fixture-dir")
    sc.add_argument("--as-of")
    sc.set_defaults(fn=cmd_chain)

    sd = sub.add_parser("dump", help="save live API responses as fixtures")
    sd.add_argument("ticker")
    sd.add_argument("--out", default="tests/fixtures")
    sd.set_defaults(fn=cmd_dump)

    st = sub.add_parser("track", help="check open picks once")
    st.add_argument("--fixture-dir")
    st.add_argument("--send", action="store_true")
    st.set_defaults(fn=cmd_track)

    args = ap.parse_args(argv)
    args.ticker = getattr(args, "ticker", "").upper().split(":")[-1] if hasattr(args, "ticker") else None
    return asyncio.run(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
