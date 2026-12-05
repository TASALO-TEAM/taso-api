"""Watchdog (A7): guardian del loop y sonda de DB, con salida simulada."""

import asyncio
import time

import pytest

from src.services import watchdog as wd


def test_guardian_termina_si_el_latido_se_congela():
    called = []
    wd._stop.clear()
    wd._last_beat = time.monotonic() - 1000  # latido viejo
    wd._guard(limit_s=10, poll_s=0.01, exit_fn=called.append)
    assert called == [1]


def test_guardian_no_termina_con_latido_fresco_y_se_detiene():
    called = []
    wd._stop.clear()
    wd._beat()
    import threading
    t = threading.Thread(target=wd._guard, args=(10, 0.01, called.append), daemon=True)
    t.start()
    time.sleep(0.1)
    wd._stop.set()
    t.join(timeout=1)
    assert called == [] and not t.is_alive()


class _FakeEngine:
    def __init__(self):
        self.disposed = 0

    def connect(self):
        raise RuntimeError("db caida")

    async def dispose(self):
        self.disposed += 1


@pytest.mark.asyncio
async def test_sonda_reconstruye_pool_tras_fallos_y_no_sale(monkeypatch):
    monkeypatch.setattr(wd, "DB_CHECK_EVERY_S", 0)
    monkeypatch.setattr(wd, "DB_FAILS_BEFORE_DISPOSE", 3)
    eng = _FakeEngine()
    task = asyncio.create_task(wd._db_probe(eng))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if eng.disposed:
            break
    task.cancel()
    assert eng.disposed >= 1
