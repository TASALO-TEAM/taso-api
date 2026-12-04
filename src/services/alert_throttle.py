"""Limitador de avisos de error a Telegram.

Incidente 2026-12-04: un solo cuelgue produjo ~650 avisos casi iguales
("QueuePool limit ..."), uno por peticion fallida. Aqui cada tipo de error
avisa UNA vez por ventana; los repetidos se cuentan y se informan en el
siguiente aviso. Estado en memoria del proceso: si la API reinicia, se
reinicia el conteo (aceptable).
"""

import time
from typing import Dict, List, Optional

WINDOW_S = 600       # un aviso por tipo de error cada 10 min
MAX_KEYS = 200       # tope de tipos distintos recordados (evita crecer sin limite)

_state: Dict[str, List[float]] = {}  # clave -> [instante del ultimo aviso, suprimidos]


def key_for(exc: BaseException) -> str:
    """Mismo tipo de excepcion + mismo inicio de mensaje = mismo aviso (sin importar la ruta)."""
    return f"{type(exc).__name__}:{str(exc)[:60]}"


def check(key: str, now: Optional[float] = None) -> Optional[int]:
    """None = callar (se cuenta como suprimido). Si hay que avisar, devuelve
    cuantos iguales se suprimieron desde el ultimo aviso (0 si es el primero)."""
    now = time.monotonic() if now is None else now
    entry = _state.get(key)
    if entry is not None and now - entry[0] < WINDOW_S:
        entry[1] += 1
        return None
    suppressed = int(entry[1]) if entry is not None else 0
    if entry is None and len(_state) >= MAX_KEYS:
        _state.clear()
    _state[key] = [now, 0]
    return suppressed


def reset() -> None:
    _state.clear()
