"""Tests del aislamiento de la captura de imagen (incidente 2026-12-04).

Garantias: un worker colgado se mata en el timeout duro sin bloquear el event
loop, la salida JSON del worker se parsea, y nunca se lanzan excepciones.
"""
import asyncio
import sys
import time

import pytest

from src.scrapers import images


@pytest.fixture(autouse=True)
def _sin_systemd(monkeypatch):
    monkeypatch.setattr(images, "_isolation_prefix", lambda hard: ([], {}))


@pytest.mark.asyncio
async def test_worker_colgado_se_mata_en_el_timeout_duro(monkeypatch, tmp_path):
    monkeypatch.setattr(
        images, "_worker_argv",
        lambda out, t: [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    t0 = time.monotonic()
    res = await images.download_eltoque_post_image(str(tmp_path / "x.png"), hard_timeout=1)
    assert time.monotonic() - t0 < 8
    assert res["success"] is False
    assert "excedió" in res["error"]


@pytest.mark.asyncio
async def test_event_loop_sigue_libre_durante_la_captura(monkeypatch, tmp_path):
    monkeypatch.setattr(
        images, "_worker_argv",
        lambda out, t: [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    ticks = 0

    async def latido():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    task = asyncio.create_task(latido())
    await images.download_eltoque_post_image(str(tmp_path / "x.png"), hard_timeout=1)
    task.cancel()
    assert ticks >= 10  # el loop siguio girando ~1 s


@pytest.mark.asyncio
async def test_resultado_json_del_worker(monkeypatch, tmp_path):
    code = "import json; print('ruido'); print(json.dumps({'success': True, 'file_size': 7}))"
    monkeypatch.setattr(images, "_worker_argv", lambda out, t: [sys.executable, "-c", code])
    res = await images.download_eltoque_post_image(str(tmp_path / "x.png"), hard_timeout=10)
    assert res == {"success": True, "file_size": 7}


@pytest.mark.asyncio
async def test_worker_sin_json_devuelve_error_sin_excepcion(monkeypatch, tmp_path):
    monkeypatch.setattr(images, "_worker_argv", lambda out, t: [sys.executable, "-c", "print('nada')"])
    res = await images.download_eltoque_post_image(str(tmp_path / "x.png"), hard_timeout=10)
    assert res["success"] is False


@pytest.mark.asyncio
async def test_no_se_puede_lanzar_devuelve_error(monkeypatch, tmp_path):
    monkeypatch.setattr(images, "_worker_argv", lambda out, t: ["/ruta/que/no/existe"])
    res = await images.download_eltoque_post_image(str(tmp_path / "x.png"), hard_timeout=5)
    assert res["success"] is False
    assert "lanzar" in res["error"]
