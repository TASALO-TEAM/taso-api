"""Watchdog de la API (A7, incidente 2026-12-04).

Causa raiz del incidente: el event loop quedo congelado HORAS (captura con
Chromium en el mismo proceso) y nadie lo noto. Un chequeo hecho dentro del
mismo loop jamas lo detectaria, asi que:

  1. Hilo guardian (independiente del loop): si el latido del loop no se
     actualiza en FREEZE_LIMIT_S, el proceso termina con os._exit(1) y systemd
     (Restart=always) lo revive en segundos.
  2. Sonda de DB (dentro del loop): SELECT 1 con timeout. Tras varios fallos
     seguidos RECONSTRUYE el pool (engine.dispose()). NO reinicia el proceso:
     si Supabase cae, reiniciar no ayuda y causaria bucle de reinicios; ahi la
     API sigue sirviendo con `last_good`.
"""

import asyncio
import logging
import os
import threading
import time
from typing import Callable, Optional

from sqlalchemy import text

logger = logging.getLogger(__name__)

HEARTBEAT_EVERY_S = 5
FREEZE_LIMIT_S = 120          # holgado: nada legitimo bloquea el loop tanto tiempo
GUARD_POLL_S = 5
DB_CHECK_EVERY_S = 30
DB_CHECK_TIMEOUT_S = 8
DB_FAILS_BEFORE_DISPOSE = 3

_last_beat = time.monotonic()
_stop = threading.Event()


def _beat() -> None:
    global _last_beat
    _last_beat = time.monotonic()


def seconds_since_beat() -> float:
    return time.monotonic() - _last_beat


def _guard(limit_s: float, poll_s: float, exit_fn: Callable[[int], None]) -> None:
    while not _stop.wait(poll_s):
        lag = seconds_since_beat()
        if lag > limit_s:
            logger.critical(
                "WATCHDOG: event loop sin latido %.0fs (limite %ss): terminando proceso para que systemd lo reinicie",
                lag, limit_s,
            )
            exit_fn(1)
            return


async def _heartbeat() -> None:
    while True:
        _beat()
        await asyncio.sleep(HEARTBEAT_EVERY_S)


async def _db_probe(engine) -> None:
    fails = 0
    while True:
        await asyncio.sleep(DB_CHECK_EVERY_S)
        try:
            async def _ping():
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
            await asyncio.wait_for(_ping(), timeout=DB_CHECK_TIMEOUT_S)
            if fails:
                logger.info("WATCHDOG: DB respondio de nuevo tras %d fallos", fails)
            fails = 0
        except Exception as e:
            fails += 1
            logger.warning("WATCHDOG: sonda DB fallo (%d/%d): %r", fails, DB_FAILS_BEFORE_DISPOSE, e)
            if fails >= DB_FAILS_BEFORE_DISPOSE:
                try:
                    await engine.dispose()
                    logger.error("WATCHDOG: pool de DB reconstruido (engine.dispose)")
                except Exception as e2:
                    logger.error("WATCHDOG: dispose fallo: %r", e2)
                fails = 0


def start(engine, exit_fn: Optional[Callable[[int], None]] = None) -> list:
    """Arranca latido + sonda (tareas asyncio) y el hilo guardian. Devuelve las tareas."""
    _stop.clear()
    _beat()
    threading.Thread(
        target=_guard,
        args=(FREEZE_LIMIT_S, GUARD_POLL_S, exit_fn or os._exit),
        name="taso-watchdog",
        daemon=True,
    ).start()
    return [asyncio.create_task(_heartbeat()), asyncio.create_task(_db_probe(engine))]


def stop(tasks: list) -> None:
    _stop.set()
    for t in tasks:
        t.cancel()
