"""Salud profunda (A8): snapshot sin excepciones y sonda de DB con tope de tiempo."""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import create_async_engine

from src.services import health_report as hr
from src.services import last_good


class _EngineCaido:
    def connect(self):
        raise RuntimeError("db caida")


class _EngineColgado:
    def connect(self):
        class _Ctx:
            async def __aenter__(self_inner):
                await asyncio.sleep(5)

            async def __aexit__(self_inner, *a):
                return False

        return _Ctx()


def test_snapshot_con_engine_none_no_lanza():
    s = hr.snapshot(None)
    assert s["pool"] == {}
    assert s["uptime_s"] >= 0
    assert s["loop_lag_s"] >= 0


def test_last_good_age_sin_datos_es_none():
    last_good.reset()
    assert hr.last_good_age_s("eltoque") is None


def test_last_good_age_con_datos():
    last_good.reset()
    antes = datetime.now(timezone.utc) - timedelta(seconds=90)
    last_good.remember("eltoque", {"USD": {"rate": 980}}, antes)
    edad = hr.last_good_age_s("eltoque")
    assert edad is not None and 85 <= edad <= 120
    last_good.reset()


def test_db_probe_ok_con_sqlite_real():
    async def _run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            return await hr.db_probe(engine)
        finally:
            await engine.dispose()

    r = asyncio.run(_run())
    assert r["ok"] is True and r["ms"] >= 0


def test_db_probe_fallo_devuelve_error_sin_lanzar():
    r = asyncio.run(hr.db_probe(_EngineCaido()))
    assert r["ok"] is False and r["error"] == "RuntimeError"


def test_db_probe_respeta_el_timeout():
    r = asyncio.run(hr.db_probe(_EngineColgado(), timeout=0.05))
    assert r["ok"] is False and r["ms"] < 1000


def test_pool_overflow_nunca_negativo():
    class _Pool:
        def size(self): return 8
        def checkedout(self): return 1
        def overflow(self): return -7  # SQLAlchemy: negativo = huecos libres

    class _Eng:
        class sync_engine:
            pool = _Pool()

    assert hr.pool_stats(_Eng) == {"size": 8, "checked_out": 1, "overflow": 0}
