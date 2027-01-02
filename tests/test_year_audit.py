"""Delete keeps dates and is atomic, reading a flag writes nothing, fallback quote is stable."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.database import Base
from src.models.year_extra_flag import YearExtraFlag
from src.models.year_quote import YearQuote
from src.services import year_service


@pytest.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/y.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def _rows(db):
    q = select(YearQuote.id, YearQuote.quote_text, YearQuote.created_at).order_by(YearQuote.id)
    return [tuple(r) for r in (await db.execute(q)).all()]


async def _seed(db):
    for i in range(2, 6):
        db.add(YearQuote(id=i, quote_text=f"frase {i}", created_at=datetime(2026, 1, i)))
    await db.commit()


async def test_delete_shifts_ids_and_keeps_dates(db):
    await _seed(db)
    assert await year_service.delete_quote(db, 3) is True
    assert [(i, t, c.day) for i, t, c in await _rows(db)] == [
        (2, "frase 2", 2), (3, "frase 4", 4), (4, "frase 5", 5)]


async def test_delete_is_atomic(db, monkeypatch):
    await _seed(db)

    async def boom(_db):
        raise RuntimeError("reindex failed")

    monkeypatch.setattr(year_service, "reindex_quotes", boom)
    with pytest.raises(RuntimeError):
        await year_service.delete_quote(db, 3)
    await db.rollback()
    assert len(await _rows(db)) == 4


async def test_reading_extra_flag_writes_nothing(db):
    assert await year_service.is_extra_flag_asked(db, 2099) is False
    assert (await db.execute(select(YearExtraFlag))).first() is None


async def test_fallback_quote_is_the_same_all_day(monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 12, 1, tzinfo=tz)

    async def fake_list(_db):
        return [SimpleNamespace(id=i, quote_text=f"q{i}") for i in range(2, 200)]

    monkeypatch.setattr(year_service, "datetime", Frozen)
    monkeypatch.setattr(year_service, "_list_quotes_ordered", fake_list)
    seen = {(await year_service.get_daily_quote(None)).index for _ in range(20)}
    assert len(seen) == 1
