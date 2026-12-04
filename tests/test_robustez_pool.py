"""Pool y timeouts del engine (incidente 2026-12-04: QueuePool limit of size 3 overflow 2)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import database
from src.models.rate_snapshot import RateSnapshot
from src.services import retention_service


@pytest.fixture
def restaurar_engine():
    previo = (database._engine, database.async_session_factory)
    yield
    database._engine, database.async_session_factory = previo


def test_engine_postgres_pool_8_4_y_consultas_de_15s(restaurar_engine):
    with patch.object(database, "create_async_engine") as crear:
        database.get_engine("postgresql+asyncpg://u:p@localhost:5432/db")

    kw = crear.call_args.kwargs
    assert (kw["pool_size"], kw["max_overflow"], kw["pool_timeout"]) == (8, 4, 5)
    assert kw["connect_args"]["server_settings"] == {"statement_timeout": "15000"}
    assert kw["connect_args"]["command_timeout"] == 30


async def test_poda_postgres_sube_el_timeout_solo_para_la_transaccion():
    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.execute = AsyncMock(return_value=MagicMock(rowcount=0))
    db.commit = AsyncMock()

    await retention_service.prune_old_rates(db, days=180)

    assert "SET LOCAL statement_timeout" in str(db.execute.call_args_list[0].args[0])


async def test_poda_sigue_funcionando_en_sqlite(db_session):
    ahora = datetime.now(timezone.utc)
    db_session.add_all([
        RateSnapshot(source="eltoque", currency="USD", sell_rate=400, fetched_at=ahora - timedelta(days=400)),
        RateSnapshot(source="eltoque", currency="USD", sell_rate=410, fetched_at=ahora),
    ])
    await db_session.commit()

    r = await retention_service.prune_old_rates(db_session, days=180)

    assert r["rate_snapshots_deleted"] == 1
