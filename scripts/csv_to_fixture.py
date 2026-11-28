"""Convert the flattened CSV tables (as returned by the Massive MCP connector)
into JSON fixtures shaped like the real Massive REST responses.

Usage:
    python scripts/csv_to_fixture.py tests/fixtures/raw tests/fixtures
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path


def _num(v: str):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except ValueError:
        return v
    return int(f) if f.is_integer() and "." not in v else f


def chain_rows_to_api(rows: list[dict]) -> dict:
    results = []
    for r in rows:
        greeks = {
            k: _num(r.get(f"greeks_{k}")) for k in ("delta", "gamma", "theta", "vega")
        }
        item = {
            "break_even_price": _num(r.get("break_even_price")),
            "day": {
                "close": _num(r.get("day_close")),
                "volume": _num(r.get("day_volume")) or 0,
            },
            "details": {
                "contract_type": r["details_contract_type"],
                "exercise_style": "american",
                "expiration_date": r["details_expiration_date"],
                "shares_per_contract": 100,
                "strike_price": _num(r["details_strike_price"]),
                "ticker": r["details_ticker"],
            },
            "open_interest": _num(r.get("open_interest")) or 0,
            "last_quote": {
                "ask": _num(r.get("last_quote_ask")),
                "ask_size": _num(r.get("last_quote_ask_size")),
                "bid": _num(r.get("last_quote_bid")),
                "bid_size": _num(r.get("last_quote_bid_size")),
                "last_updated": _num(r.get("last_quote_last_updated")),
                "timeframe": "REAL-TIME",
            },
            "last_trade": {"price": _num(r.get("last_trade_price"))},
            "underlying_asset": {
                "price": _num(r.get("underlying_asset_price")),
                "ticker": r["details_ticker"].split(":", 1)[1][:4],
                "timeframe": "REAL-TIME",
            },
        }
        if all(v is not None for v in greeks.values()):
            item["greeks"] = greeks
            item["implied_volatility"] = _num(r.get("implied_volatility"))
        results.append(item)
    return {"status": "OK", "request_id": "fixture", "results": results}


def bars_rows_to_api(rows: list[dict], ticker: str) -> dict:
    results = [{k: _num(v) for k, v in r.items()} for r in rows]
    return {
        "ticker": ticker,
        "adjusted": True,
        "queryCount": len(results),
        "resultsCount": len(results),
        "status": "OK",
        "results": results,
    }


def main(raw_dir: str, out_dir: str) -> None:
    raw = Path(raw_dir)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    with (raw / "nvda_chain_2026-11-20.csv").open(newline="") as f:
        chain = chain_rows_to_api(list(csv.DictReader(f)))
    (out / "nvda_chain.json").write_text(json.dumps(chain, indent=1))

    with (raw / "nvda_bars_daily.csv").open(newline="") as f:
        bars = bars_rows_to_api(list(csv.DictReader(f)), "NVDA")
    (out / "nvda_bars.json").write_text(json.dumps(bars, indent=1))

    # Stock snapshot captured 2026-10-29 after hours (last trade 210.36, RTH close 213.66).
    snapshot = {
        "status": "OK",
        "ticker": {
            "ticker": "NVDA",
            "todaysChangePerc": -2.3307642306620773,
            "todaysChange": -5.02,
            "updated": 1793312464594625015,
            "day": {"o": 214.36, "h": 215.33, "l": 212.08, "c": 213.66, "v": 76307923, "vw": 213.4113},
            "lastQuote": {"P": 210.41, "S": 200, "p": 210.33, "s": 100, "t": 1793312467090292102},
            "lastTrade": {"c": [12], "i": "170901", "p": 210.36, "s": 100, "t": 1793312464594625015, "x": 12},
            "min": {"av": 76307923, "t": 1793312400000, "n": 281, "o": 210.45, "h": 210.45, "l": 210.33, "c": 210.33, "v": 14479, "vw": 210.4338},
            "prevDay": {"o": 219.915, "h": 219.99, "l": 214.47, "c": 215.38, "v": 93030154, "vw": 216.558},
        },
    }
    (out / "nvda_snapshot.json").write_text(json.dumps(snapshot, indent=1))

    market_status = {
        "market": "closed",
        "earlyHours": False,
        "afterHours": True,
        "serverTime": "2026-10-29T18:21:04-04:00",
        "exchanges": {"nasdaq": "extended-hours", "nyse": "extended-hours", "otc": "closed"},
    }
    (out / "market_status.json").write_text(json.dumps(market_status, indent=1))
    print(f"wrote fixtures to {out}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
