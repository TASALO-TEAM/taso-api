"""Datos de salud para /health y /health/deep (A8).

Nada aqui lanza excepciones: un chequeo de salud que se cae no sirve de nada.
`snapshot()` es barato y no toca la DB; `db_probe()` hace un SELECT 1 con tope de tiempo.
"""

import asyncio
import time
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text

from src.services import last_good, watchdog

_STARTED = time.monotonic()


def pool_stats(engine) -> dict:
    """Uso del pool de conexiones (vacio si el engine no es un QueuePool)."""
    try:
        pool = engine.sync_engine.pool
        return {
            "size": pool.size(),
            "checked_out": pool.checkedout(),
            "overflow": max(0, pool.overflow()),  # SQLAlchemy da negativo = huecos libres
        }
    except Exception:
        return {}


def last_good_age_s(source: str = "eltoque") -> Optional[int]:
    """Segundos desde la ultima tasa buena guardada, o None si no hay."""
    try:
        rates, ts = last_good.recall(source)
    except Exception:
        return None
    if not rates or ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - ts).total_seconds())


def snapshot(engine) -> dict:
    return {
        "uptime_s": round(time.monotonic() - _STARTED),
        "loop_lag_s": round(watchdog.seconds_since_beat(), 1),
        "pool": pool_stats(engine),
        "eltoque_last_good_age_s": last_good_age_s(),
    }


async def db_probe(engine, timeout: float = 3.0) -> dict:
    t0 = time.monotonic()

    async def _ping():
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=timeout)
        return {"ok": True, "ms": round((time.monotonic() - t0) * 1000)}
    except Exception as e:
        return {
            "ok": False,
            "ms": round((time.monotonic() - t0) * 1000),
            "error": type(e).__name__,
        }
