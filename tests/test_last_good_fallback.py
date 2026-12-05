"""A6: el dolar de ElToque nunca falla aunque la DB este caida (incidente 2026-12-04)."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from starlette.requests import Request
from starlette.responses import Response

from src.routers import rates as rates_router
from src.services import last_good, rates_service

USD = {"USD": {"rate": 520.0, "change": "up", "prev_rate": 515.0, "offers": 12}}


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})


def test_last_good_sobrevive_al_reinicio_via_archivo():
    ts = datetime.now(timezone.utc) - timedelta(minutes=5)
    last_good.remember("eltoque", USD, ts)
    last_good._mem.clear()  # simula proceso nuevo: solo queda el archivo
    rates, got_ts = last_good.recall("eltoque")
    assert rates == USD
    assert abs((got_ts - ts).total_seconds()) < 1


def test_only_if_newer_no_pisa_un_dato_mas_nuevo():
    now = datetime.now(timezone.utc)
    last_good.remember("eltoque", USD, now)
    last_good.remember("eltoque", {"USD": {"rate": 1.0}}, now - timedelta(minutes=1), only_if_newer=True)
    assert last_good.recall("eltoque")[0] == USD


def test_recall_vacio_si_no_hay_nada():
    assert last_good.recall("eltoque") == ({}, None)


@pytest.mark.asyncio
async def test_get_source_rates_tiene_tope_de_lectura(monkeypatch):
    async def lenta(*a, **k):
        await asyncio.sleep(30)

    monkeypatch.setattr(rates_service, "_get_source_rates", lenta)
    monkeypatch.setattr(rates_service, "DB_READ_TIMEOUT_S", 0.1)
    assert await rates_service.get_source_rates(MagicMock(), "eltoque") == ({}, None)


@pytest.mark.asyncio
async def test_get_source_rates_ok_alimenta_last_good(monkeypatch):
    ts = datetime.now(timezone.utc)

    async def ok(*a, **k):
        return USD, ts

    monkeypatch.setattr(rates_service, "_get_source_rates", ok)
    await rates_service.get_source_rates(MagicMock(), "eltoque")
    assert last_good.recall("eltoque") == (USD, ts)


@pytest.mark.asyncio
async def test_endpoint_eltoque_con_db_caida_sirve_respaldo_marcado_stale(monkeypatch):
    last_good.remember("eltoque", USD, datetime.now(timezone.utc) - timedelta(hours=3))

    async def db_caida(*a, **k):
        return {}, None

    monkeypatch.setattr(rates_service, "get_source_rates", db_caida)
    res = await rates_router.get_eltoque_rates(_request(), Response(), db=MagicMock(), max_age_minutes=120)
    assert res.rates["USD"].rate == 520.0
    assert res.stale is True
    assert res.age_seconds >= 3 * 3600 - 5


@pytest.mark.asyncio
async def test_endpoint_eltoque_dato_reciente_no_es_stale(monkeypatch):
    last_good.remember("eltoque", USD, datetime.now(timezone.utc) - timedelta(minutes=2))

    async def db_caida(*a, **k):
        return {}, None

    monkeypatch.setattr(rates_service, "get_source_rates", db_caida)
    res = await rates_router.get_eltoque_rates(_request(), Response(), db=MagicMock(), max_age_minutes=120)
    assert res.stale is False


@pytest.mark.asyncio
async def test_fallback_en_vivo_si_no_hay_respaldo(monkeypatch):
    async def vivo(fn, secs, name):
        return {"tasas": {"USD": 530.0}, "meta": {}}

    monkeypatch.setattr(rates_service, "_fetch_safe", vivo)
    rates, ts = await rates_service.eltoque_fallback()
    assert rates["USD"]["rate"] == 530.0
    assert ts is not None
    assert last_good.recall("eltoque")[0]["USD"]["rate"] == 530.0  # queda guardado


@pytest.mark.asyncio
async def test_fallback_sin_nada_devuelve_vacio_sin_excepcion(monkeypatch):
    async def nada(fn, secs, name):
        return None

    monkeypatch.setattr(rates_service, "_fetch_safe", nada)
    assert await rates_service.eltoque_fallback() == ({}, None)


@pytest.mark.asyncio
async def test_save_snapshot_alimenta_last_good_antes_de_la_db():
    session = MagicMock()
    await rates_service.save_snapshot(session, "eltoque", {"tasas": {"USD": 525.0}, "meta": {}})
    assert last_good.recall("eltoque")[0]["USD"]["rate"] == 525.0


@pytest.mark.asyncio
async def test_lectura_db_mas_vieja_no_hace_retroceder_last_good(monkeypatch):
    fresco = {"USD": {"rate": 530.0, "change": "neutral", "prev_rate": None, "offers": None}}
    now = datetime.now(timezone.utc)
    last_good.remember("eltoque", fresco, now, only_if_newer=True)  # lo que mete el scheduler

    async def vieja(*a, **k):
        return USD, now - timedelta(minutes=30)

    monkeypatch.setattr(rates_service, "_get_source_rates", vieja)
    await rates_service.get_source_rates(MagicMock(), "eltoque", use_cache=False)
    assert last_good.recall("eltoque")[0] == fresco


@pytest.mark.asyncio
async def test_misma_marca_la_lectura_db_con_cambio_reemplaza_la_del_scheduler(monkeypatch):
    ts = datetime.now(timezone.utc)
    neutral = {"USD": {"rate": 520.0, "change": "neutral", "prev_rate": None, "offers": 12}}
    last_good.remember("eltoque", neutral, ts, only_if_newer=True)

    async def db(*a, **k):
        return USD, ts

    monkeypatch.setattr(rates_service, "_get_source_rates", db)
    await rates_service.get_source_rates(MagicMock(), "eltoque", use_cache=False)
    assert last_good.recall("eltoque")[0] == USD
