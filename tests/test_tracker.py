import asyncio
from datetime import date

from app.massive_client import FixtureClient
from app.models import SelectorParams
from app import selector
from app.tracker import Tracker


def test_tracker_records_and_checks(tmp_path):
    client = FixtureClient("tests/fixtures")
    r = asyncio.run(selector.select(client, "NVDA", "call", SelectorParams(), as_of=date(2026, 10, 29), now_ns=1793312464594625015))
    assert r.indicative  # recording is the caller's decision; the tracker itself accepts any result
    t = Tracker(str(tmp_path / "db.sqlite3"))
    ids = t.record(r)
    assert len(ids) == 1 and t.count_open() == 1
    # recording the same contract again does not duplicate
    assert t.record(r) == ids and t.count_open() == 1
    # fixture prices are unchanged so nothing closes
    events = asyncio.run(t.check_open(client, today=date(2026, 10, 30)))
    assert events == [] and t.count_open() == 1
    # after expiry it closes as expired
    events = asyncio.run(t.check_open(client, today=date(2026, 11, 23)))
    assert len(events) == 1 and t.count_open() == 0 and t.stats() == {"expired": 1}
