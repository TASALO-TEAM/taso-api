"""Altas simultaneas del mismo usuario en /year, /tspl y year_extra_flag: nunca 500 ni de mas."""

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.database import Base
from src.models.tspl_subscription import TsplSubscription
from src.models.year_extra_flag import YearExtraFlag
from src.models.year_subscription import YearSubscription
from src.services import tspl_service, year_service


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    """Base en archivo: cada sesion usa su propia conexion, como dos requests."""
    # Cada test tiene su event loop; el lock del modulo queda atado al primero que lo disputa.
    monkeypatch.setattr(tspl_service, "_add_lock", asyncio.Lock())
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _twice(sessions, fn, first, second):
    async with sessions() as a, sessions() as b:
        return await asyncio.gather(fn(a, *first), fn(b, *second), return_exceptions=True)


async def _rows(sessions, model):
    async with sessions() as db:
        return (await db.execute(select(model))).scalars().all()


@pytest.mark.parametrize("fn", [year_service.set_subscription, year_service.set_my_subscription])
async def test_year_double_tap(sessions, fn):
    results = await _twice(sessions, fn, (1, 6), (1, 6))
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert len(await _rows(sessions, YearSubscription)) == 1


async def test_extra_flag_double_call(sessions):
    results = await _twice(sessions, year_service.get_or_create_extra_flag, (2027,), (2027,))
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert len(await _rows(sessions, YearExtraFlag)) == 1


async def test_tspl_double_tap(sessions):
    results = await _twice(sessions, tspl_service.add_my_subscription, (1, 6), (1, 6))
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert len(await _rows(sessions, TsplSubscription)) == 1


async def test_tspl_limit_holds_under_concurrency(sessions):
    async with sessions() as db:
        await tspl_service.add_my_subscription(db, 1, 1)
    results = await _twice(sessions, tspl_service.add_my_subscription, (1, 6), (1, 7))
    assert [str(r) for r in results if isinstance(r, ValueError)] == ["max_subscriptions_reached"]
    assert len(await _rows(sessions, TsplSubscription)) == 2
