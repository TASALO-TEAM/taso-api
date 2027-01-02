"""The quote list is one calendar from 2026: positions must not restart or skip a year."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from src.services import year_service


def _freeze(monkeypatch, *date):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(*date, tzinfo=tz)

    monkeypatch.setattr(year_service, "datetime", Frozen)


@pytest.mark.parametrize("quote_id, year, day", [
    (2, 2026, 2), (365, 2026, 365), (366, 2027, 2), (667, 2027, 303),
    (729, 2027, 365), (730, 2028, 2), (1094, 2028, 366),
])
def test_position_to_date(monkeypatch, quote_id, year, day):
    _freeze(monkeypatch, 2027, 1, 1)
    ctx = year_service._get_quote_seq(quote_id - 2)
    assert (ctx.year, ctx.current, ctx.is_extra) == (year, day, year > 2027)


async def test_january_2_2027_continues_the_list(monkeypatch):
    rows = [SimpleNamespace(id=i, quote_text=f"q{i}") for i in range(2, 668)]

    async def fake_list(db):
        return rows

    monkeypatch.setattr(year_service, "_list_quotes_ordered", fake_list)
    _freeze(monkeypatch, 2027, 1, 2)
    resp = await year_service.get_daily_quote(None)
    assert (resp.index, resp.context.year, resp.context.current) == (366, 2027, 2)
