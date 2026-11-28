from app.massive_client import megacap_rows, session_from_status


def test_session_from_status():
    assert session_from_status({"market": "open", "earlyHours": False, "afterHours": False}) == "open"
    assert session_from_status({"market": "extended-hours"}) == "extended"
    assert session_from_status({"market": "closed", "afterHours": True, "exchanges": {"nasdaq": "extended-hours"}}) == "extended"
    assert session_from_status({"market": "closed", "earlyHours": True}) == "extended"
    assert session_from_status({"market": "closed", "earlyHours": False, "afterHours": False, "exchanges": {"nyse": "closed"}}) == "closed"
    assert session_from_status({}) == "unknown"


def test_megacap_rows_dedupes_filters_and_sorts():
    rows = [{"ticker": "aapl", "market_cap": 5e12}, {"ticker": "AAPL", "market_cap": 4.9e12}, {"ticker": "NVDA", "market_cap": 3.5e12},
            {"ticker": "X", "market_cap": None}, {"ticker": "", "market_cap": 1e12}, {"ticker": "SMALL", "market_cap": 9e10}, {"ticker": "NAN", "market_cap": float("nan")}]
    out = megacap_rows(rows, 1e11)
    assert [r["ticker"] for r in out] == ["AAPL", "NVDA"] and out[0]["market_cap"] == 5e12
