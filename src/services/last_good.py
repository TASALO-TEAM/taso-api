"""Ultima tasa buena por fuente: memoria + archivo atomico.

Existe para que el dolar de ElToque NUNCA falle aunque la DB este saturada o caida
(incidente 2026-12-04: ~750 errores `QueuePool` con /tasas/eltoque devolviendo 500).

Se alimenta de dos lados:
  - cada lectura exitosa de la DB (con cambio/prev_rate) -> remember()
  - cada refresco programado, ANTES de guardar en DB (dato fresco aunque la DB falle)
    -> remember(..., only_if_newer=True)
Se consume con recall(): memoria primero, archivo si el proceso acaba de arrancar.
"""

import copy
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Escritura a disco como maximo una vez por minuto y fuente (el archivo es chico).
WRITE_EVERY_S = 60.0

_mem: dict[str, tuple[dict, datetime]] = {}
_last_write: dict[str, float] = {}


def _data_dir() -> Path:
    env = os.environ.get("TASALO_DATA_DIR")
    return Path(env) if env else Path(__file__).resolve().parents[2] / "data"


def _path(source: str) -> Path:
    return _data_dir() / f"last_good_{source}.json"


def reset() -> None:
    """Solo para tests: vacia memoria y borra los archivos de respaldo."""
    _mem.clear()
    _last_write.clear()
    for f in _data_dir().glob("last_good_*.json"):
        f.unlink(missing_ok=True)


def remember(source: str, rates: dict, updated_at: Optional[datetime], only_if_newer: bool = False) -> None:
    """Guarda la tasa en memoria y (limitado) en disco. Nunca lanza excepciones."""
    if not rates or updated_at is None:
        return
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    prev = _mem.get(source)
    if only_if_newer and prev and prev[1] > updated_at:  # igual pasa: la lectura de DB trae change/prev_rate
        return
    _mem[source] = (copy.deepcopy(rates), updated_at)

    now = time.monotonic()
    if now - _last_write.get(source, float("-inf")) < WRITE_EVERY_S:
        return
    _last_write[source] = now
    try:
        target = _path(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"updated_at": updated_at.isoformat(), "rates": rates}),
            encoding="utf-8",
        )
        os.replace(tmp, target)
    except (OSError, TypeError, ValueError) as e:
        logger.warning("[last_good] No se pudo escribir %s: %r", source, e)


def recall(source: str) -> tuple[dict, Optional[datetime]]:
    """Ultima tasa buena conocida: ({}, None) si no hay ninguna."""
    hit = _mem.get(source)
    if hit is None:
        try:
            raw = json.loads(_path(source).read_text(encoding="utf-8"))
            ts = datetime.fromisoformat(raw["updated_at"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            hit = (raw["rates"], ts)
            _mem[source] = hit
        except (OSError, ValueError, KeyError, TypeError):
            return {}, None
    return copy.deepcopy(hit[0]), hit[1]
