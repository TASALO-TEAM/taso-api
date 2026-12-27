"""Rates business logic service."""

import asyncio
import copy
import json
import logging
import time as _time
from typing import Any, Literal
from datetime import datetime, timezone

from sqlalchemy import func, select, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.scrapers.eltoque import ElToqueError, fetch_eltoque_strict
from src.scrapers.cubanomic_live import fetch_cubanomic_live
from src.scrapers.binance import fetch_binance
from src.scrapers.bcc import fetch_bcc
from src.scrapers.qvapay import fetch_qvapay
from src.models.rate_snapshot import RateSnapshot
from src.services import last_good

logger = logging.getLogger(__name__)


# Legacy: tolerancia de legacy/tasa.py (TOLERANCIA = 0.0001)
CHANGE_TOLERANCE = 0.0001
CURRENCY_MAP = {"USDT_TRC20": "USDT", "ECU": "EUR"}

ChangeDirection = Literal["up", "down", "neutral"]


def _as_utc(ts: datetime) -> datetime:
    """SQLite devuelve fechas sin zona aunque la columna sea timezone=True."""
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def calculate_change(current: float, previous: float | None) -> ChangeDirection:
    """
    Calcula dirección del cambio entre tasa actual y anterior.

    Legacy pattern: lógica de comparación de legacy/tasa.py

    Args:
        current: Tasa actual
        previous: Tasa anterior (None si no hay historial)

    Returns:
        'up' si subió, 'down' si bajó, 'neutral' si no cambió significativamente
    """
    if previous is None:
        return "neutral"

    difference = current - previous

    if difference > CHANGE_TOLERANCE:
        return "up"
    elif difference < -CHANGE_TOLERANCE:
        return "down"
    else:
        return "neutral"


async def _fetch_safe(coro_func, timeout_secs: int, source_name: str) -> Any:
    """
    Ejecuta un scraper asíncrono con timeout individual.
    Si falla, retorna None sin afectar los demás scrapers.

    Legacy pattern: fetch_safe() de legacy/tasa.py
    """
    try:
        return await asyncio.wait_for(coro_func(), timeout=timeout_secs)
    except asyncio.TimeoutError:
        logger.warning(f"⚠️ Timeout en {source_name} ({timeout_secs}s)")
        return None
    except Exception as e:
        logger.error(f"❌ Error en {source_name}: {e}")
        return None


# Segundos entre reintentos de la API de ElToque (1s, 2s...). Los tests lo ponen en 0.
_RETRY_BACKOFF = 1.0


async def _eltoque_api_with_retries(
    max_attempts: int = 3, timeout: float = 8.0
) -> tuple[dict | None, str | None]:
    """Consulta la API oficial hasta max_attempts veces.

    Devuelve (datos, None) si responde, o (None, motivo_del_último_fallo).
    Los errores deterministas (token vencido/inválido) no se reintentan.
    """
    reason: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            data = await fetch_eltoque_strict(timeout=timeout)
            logger.info(f"✅ ElToque API OK (intento {attempt}/{max_attempts})")
            return data, None
        except ElToqueError as e:
            reason = e.reason
            logger.warning(f"⚠️ ElToque API intento {attempt}/{max_attempts}: {e.reason}")
            if not e.retryable:
                break
        except Exception as e:  # defensivo: no debe tumbar el ciclo
            reason = f"{type(e).__name__}: {e}"
            logger.warning(f"⚠️ ElToque API intento {attempt}/{max_attempts}: {reason}")
        if attempt < max_attempts:
            await asyncio.sleep(_RETRY_BACKOFF * attempt)
    return None, reason


def merge_eltoque_sources(api: dict | None, cubanomic: dict | None) -> dict | None:
    """Combina la API oficial (prioridad) con Cubanomic (completa lo que falte).

    - Si la API respondió: sus monedas mandan; Cubanomic solo añade las que la API no trae.
    - Si la API falló: todo sale de Cubanomic.
    - Si fallaron las dos: None.

    Las claves se normalizan (ECU->EUR, USDT_TRC20->USDT) ANTES de mezclar, para que la
    misma moneda de las dos fuentes no quede duplicada.
    Devuelve el formato de ElToque ({"tasas": {...}}) más `origin` (moneda -> "api" |
    "cubanomic"), `mode` ("api" | "hybrid" | "cubanomic") y `meta` (ofertas por moneda
    de Cubanomic).
    """
    tasas: dict[str, float] = {}
    origin: dict[str, str] = {}

    if api:
        for code, value in (api.get("tasas") or {}).items():
            try:
                tasas[CURRENCY_MAP.get(code, code)] = float(value)
            except (TypeError, ValueError):
                continue
        origin = {code: "api" for code in tasas}

    if cubanomic:
        for code, value in (cubanomic.get("tasas") or {}).items():
            if code not in tasas:
                tasas[code] = float(value)
                origin[code] = "cubanomic"

    if not tasas:
        return None

    from_cub = sum(1 for o in origin.values() if o == "cubanomic")
    if not api:
        mode = "cubanomic"
    else:
        mode = "hybrid" if from_cub else "api"

    base = api or cubanomic or {}
    return {
        **{k: v for k, v in base.items() if k not in ("tasas", "meta", "source")},
        "tasas": tasas,
        "origin": origin,
        "mode": mode,
        "meta": (cubanomic or {}).get("meta", {}),
    }


async def _fetch_eltoque_merged(timeout: float = 8.0) -> dict | None:
    """ElToque = API oficial (3 intentos) + Cubanomic en paralelo, mezclados.

    Cubanomic se consulta siempre porque trae monedas que la API no tiene; si la API cae,
    ya está listo y no hay que esperar a un segundo viaje. Informa el estado al grupo de
    soporte (solo en cambios).
    """
    from src.services import eltoque_health

    (api, api_reason), cubanomic = await asyncio.gather(
        _eltoque_api_with_retries(3, timeout),
        fetch_cubanomic_live(timeout=10.0),
    )

    merged = merge_eltoque_sources(api, cubanomic)

    if api:
        health = "ok"
    elif merged:
        health = "degraded"
    else:
        health = "down"
        logger.error("❌ Ni la API de ElToque ni Cubanomic respondieron")

    if merged:
        extras = sum(1 for o in merged["origin"].values() if o == "cubanomic")
        logger.info(
            f"ElToque: modo={merged['mode']} monedas={len(merged['tasas'])} "
            f"(de Cubanomic: {extras})"
        )
    await eltoque_health.report(health, api_reason, extras=0 if not merged else extras)
    return merged


async def fetch_all_sources() -> dict[str, Any]:
    """
    Ejecuta los scrapers en paralelo con timeouts individuales.

    ElToque = API oficial (hasta 3 intentos, ~27s en el peor caso) mezclada con Cubanomic:
    la API manda y Cubanomic completa las monedas que le faltan; si la API cae, todo sale
    de Cubanomic. El timeout externo (40s) debe superar siempre ese peor caso, o el
    respaldo se cancelaría antes de poder usarse.
    """
    results = await asyncio.gather(
        _fetch_safe(_fetch_eltoque_merged, 40, "ElToque"),
        _fetch_safe(fetch_binance, 10, "Binance"),
        _fetch_safe(fetch_bcc, 10, "BCC"),
        _fetch_safe(fetch_qvapay, 12, "QvaPay"),
        return_exceptions=False,
    )

    return {
        "eltoque": results[0],
        "binance": results[1],
        "bcc": results[2],
        "qvapay": results[3],
    }


def _normalize_eltoque_data(data: dict) -> list[dict]:
    """
    Normaliza datos de ElToque a lista de {currency, buy_rate, sell_rate}.

    Legacy: estructura de legacy/tasa.py -> tasas_actuales
    """
    tasas = data.get("tasas", {})
    meta = data.get("meta") or {}
    result = []

    for currency, rate in tasas.items():
        # ElToque usa tasa única (venta)
        code = CURRENCY_MAP.get(currency, currency)
        # offers viene siempre de Cubanomic (meta), aunque la tasa sea de la API oficial: solo
        # completa la tasa con las ofertas reales detras, nunca la reemplaza. Sin dato -> None.
        offers = (meta.get(code) or {}).get("messages")
        result.append(
            {
                "currency": code,
                "buy_rate": None,  # ElToque no tiene compra
                "sell_rate": float(rate),
                "offers": offers,
            }
        )

    return result


def _normalize_bcc_data(data: dict) -> list[dict]:
    """Normaliza datos de BCC ({'USD': 125.0}, solo venta) a lista de {currency, buy_rate, sell_rate}."""
    return [
        {"currency": currency, "buy_rate": None, "sell_rate": float(value)}
        for currency, value in data.items()
    ]


def _normalize_qvapay_data(data: dict) -> list[dict]:
    """
    Normaliza datos de QvaPay a lista de {currency, buy_rate, sell_rate}.

    QvaPay: {'CUP': {'buy': 978.31, 'sell': 984.78}, 'ZELLE': {'buy': 1.02, 'sell': None}}
    Se omiten las monedas con ambos lados nulos.
    """
    result = []

    for currency, value in data.items():
        if not isinstance(value, dict):
            continue
        buy = value.get("buy")
        sell = value.get("sell")
        if buy is None and sell is None:
            continue
        result.append(
            {
                "currency": currency,
                "buy_rate": float(buy) if buy is not None else None,
                "sell_rate": float(sell) if sell is not None else None,
            }
        )

    return result


def _qvapay_average(buy: float | None, sell: float | None) -> float | None:
    """Promedio (compra + venta) / 2 de QvaPay; con un solo lado, ese lado."""
    if buy is not None and sell is not None:
        return (float(buy) + float(sell)) / 2
    if buy is not None:
        return float(buy)
    if sell is not None:
        return float(sell)
    return None


def _normalize_binance_data(data: dict) -> list[dict]:
    """
    Normaliza datos de Binance a lista de {currency, buy_rate, sell_rate}.

    Binance: {'BTCUSDT': '45000.00', 'ETHUSDT': '2500.00'}
    """
    result = []

    for symbol, price in data.items():
        # Extraer currency del símbolo (BTCUSDT -> BTC)
        currency = symbol.replace("USDT", "")
        result.append(
            {"currency": currency, "buy_rate": None, "sell_rate": float(price)}
        )

    return result


async def save_snapshot(session: AsyncSession, source: str, data: Any) -> None:
    """
    Persiste snapshot de tasas en la base de datos.

    Args:
        session: SQLAlchemy async session
        source: 'eltoque' | 'binance' | 'bcc' | 'qvapay'
        data: Datos crudos del scraper

    Legacy pattern: save_*_history() de legacy/tasa_manager.py
    """
    if data is None:
        logger.warning(f"⚠️ No se guardó snapshot de {source}: datos None")
        return

    # Normalizar datos según fuente
    if source == "eltoque":
        normalized = _normalize_eltoque_data(data)
    elif source == "bcc":
        normalized = _normalize_bcc_data(data)
    elif source == "binance":
        normalized = _normalize_binance_data(data)
    elif source == "qvapay":
        normalized = _normalize_qvapay_data(data)
    else:
        logger.warning(f"⚠️ Fuente desconocida: {source}")
        return

    # Crear registros
    now = datetime.now(timezone.utc)
    if source == "eltoque":
        # Dato fresco a memoria/archivo ANTES de tocar la DB: si la DB esta caida,
        # /tasas/eltoque sigue sirviendo la tasa vigente (only_if_newer: no pisa la
        # lectura de DB, que si trae change/prev_rate).
        last_good.remember(
            "eltoque",
            {
                i["currency"]: {
                    "rate": i["sell_rate"], "change": "neutral", "prev_rate": None, "offers": i.get("offers"),
                }
                for i in normalized
            },
            now,
            only_if_newer=True,
        )
    snapshots = []

    for item in normalized:
        snapshot = RateSnapshot(
            source=source,
            currency=item["currency"],
            buy_rate=item["buy_rate"],
            sell_rate=item["sell_rate"],
            offers=item.get("offers"),
            fetched_at=now,
        )
        snapshots.append(snapshot)

    session.add_all(snapshots)
    logger.info(f"✅ Guardados {len(snapshots)} snapshots de {source}")


async def _get_previous_snapshot(
    session: AsyncSession, source: str, currency: str, current_fetched_at: datetime
) -> float | None:
    """
    Obtiene la tasa anterior para una moneda y fuente específicas.

    Args:
        session: SQLAlchemy async session
        source: Fuente de datos
        currency: Moneda
        current_fetched_at: Timestamp del snapshot actual

    Returns:
        Tasa anterior (sell_rate) o None si no hay historial
    """
    stmt = (
        select(RateSnapshot.sell_rate)
        .where(
            RateSnapshot.source == source,
            RateSnapshot.currency == currency,
            RateSnapshot.fetched_at < current_fetched_at,
        )
        .order_by(RateSnapshot.fetched_at.desc())
        .limit(1)
    )
    try:
        result = await session.execute(stmt)
        row = result.first()
        return float(row[0]) if row and row[0] else None
    except Exception as e:
        logger.error(f"DB error in _get_previous_snapshot for {source}/{currency}: {e}")
        return None


async def _get_previous_qvapay_average(
    session: AsyncSession, currency: str, current_fetched_at: datetime
) -> float | None:
    """
    Promedio (compra + venta) / 2 del snapshot anterior de QvaPay para un método de pago.

    Función propia porque _get_previous_snapshot solo mira sell_rate.
    """
    stmt = (
        select(RateSnapshot.buy_rate, RateSnapshot.sell_rate)
        .where(
            RateSnapshot.source == "qvapay",
            RateSnapshot.currency == currency,
            RateSnapshot.fetched_at < current_fetched_at,
        )
        .order_by(RateSnapshot.fetched_at.desc())
        .limit(1)
    )
    try:
        result = await session.execute(stmt)
        row = result.first()
        if not row:
            return None
        return _qvapay_average(row[0], row[1])
    except Exception as e:
        logger.error(f"DB error in _get_previous_qvapay_average for {currency}: {e}")
        return None


# --- Caché en memoria de las lecturas de tasas ---------------------------------
# Un solo worker uvicorn: una caché de proceso basta (no hace falta Redis).
# Los datos solo cambian cuando el scheduler guarda tasas nuevas, y ahí se invalida.
RATES_CACHE_TTL_SECONDS = 45.0
# Tope de una lectura de tasas en DB (el pool ya corta a 5 s; esto cubre consultas lentas).
DB_READ_TIMEOUT_S = 10.0
_live_fallback_lock = asyncio.Lock()
_rates_cache: dict[tuple, tuple[float, Any]] = {}
_rates_lock = asyncio.Lock()


def invalidate_rates_cache() -> None:
    """Vacía la caché de lecturas (llamar tras guardar tasas nuevas)."""
    _rates_cache.clear()


def _cache_get(key: tuple) -> Any | None:
    hit = _rates_cache.get(key)
    if hit and _time.monotonic() - hit[0] < RATES_CACHE_TTL_SECONDS:
        return copy.deepcopy(hit[1])
    return None


def _cache_put(key: tuple, value: Any) -> None:
    _rates_cache[key] = (_time.monotonic(), copy.deepcopy(value))


async def _previous_rates_map(
    session: AsyncSession, source: str, snapshots: list[RateSnapshot]
) -> dict[str, float | None]:
    """Tasa anterior de todas las monedas de una fuente en UN viaje a la BD.

    Antes: 1 consulta por moneda (~35 viajes de red secuenciales en /latest).
    Misma regla que _get_previous_snapshot / _get_previous_qvapay_average: la fila más
    reciente con fetched_at < el del snapshot actual. QvaPay devuelve el promedio
    compra/venta; el resto, sell_rate (0 o NULL cuentan como sin dato).
    """
    result: dict[str, float | None] = {snap.currency: None for snap in snapshots}
    parts = [
        select(RateSnapshot.currency, RateSnapshot.buy_rate, RateSnapshot.sell_rate)
        .where(
            RateSnapshot.source == source,
            RateSnapshot.currency == snap.currency,
            RateSnapshot.fetched_at < snap.fetched_at,
        )
        .order_by(RateSnapshot.fetched_at.desc())
        .limit(1)
        .subquery()
        .select()
        for snap in snapshots
    ]
    if not parts:
        return result
    try:
        rows = (await session.execute(union_all(*parts))).all()
    except Exception as e:
        logger.error(f"DB error in _previous_rates_map for {source}: {e}")
        return result
    for currency, buy, sell in rows:
        if source == "qvapay":
            result[currency] = _qvapay_average(buy, sell)
        else:
            result[currency] = float(sell) if sell else None
    return result


def _format_qvapay_snapshot(snap: RateSnapshot, prev_rate: float | None) -> dict | None:
    """Arma {rate (promedio), buy, sell, change, prev_rate} de un snapshot de QvaPay."""
    buy = float(snap.buy_rate) if snap.buy_rate is not None else None
    sell = float(snap.sell_rate) if snap.sell_rate is not None else None
    average = _qvapay_average(buy, sell)
    if average is None:
        return None
    return {
        "rate": average,
        "buy": buy,
        "sell": sell,
        "change": calculate_change(average, prev_rate),
        "prev_rate": prev_rate,
    }


async def get_latest_rates(
    session: AsyncSession, max_age_minutes: int = 120, use_cache: bool = False
) -> dict[str, dict]:
    """Últimas tasas de todas las fuentes (ver _compute_latest_rates).

    Con use_cache=True reutiliza el cálculo durante RATES_CACHE_TTL_SECONDS (se invalida
    al guardar tasas nuevas) y calcula una sola vez aunque lleguen varias peticiones a la vez.
    Un resultado totalmente vacío (BD caída) no se cachea.
    """
    if not use_cache:
        return await _compute_latest_rates(session, max_age_minutes)
    key = ("latest", max_age_minutes)
    if (hit := _cache_get(key)) is not None:
        return hit
    async with _rates_lock:
        if (hit := _cache_get(key)) is not None:
            return hit
        value = await _compute_latest_rates(session, max_age_minutes)
        if any(value.values()):
            _cache_put(key, value)
        return value


async def _compute_latest_rates(
    session: AsyncSession, max_age_minutes: int = 120
) -> dict[str, dict]:
    """
    Obtiene el snapshot más reciente de cada fuente con estrategia resiliente.

    ESTRATEGIA DE FALLBACK EN CASCADA:
    1. Intenta obtener datos del timestamp más reciente de TODAS las fuentes
    2. Si una fuente no tiene datos en ese timestamp, busca sus últimos datos válidos
    3. Si no hay datos históricos, retorna dict vacío (pero nunca None)

    El bot SIEMPRE recibe datos válidos - si son viejos, se marca con data_age_minutes.

    Args:
        session: SQLAlchemy async session
        max_age_minutes: Máxima edad de datos en minutos antes de marcar como stale

    Returns:
        dict con estructura:
        {
            'eltoque': {'USD': {'rate': 365.0, 'change': 'up'}},
            'binance': {'BTC': {'rate': 45000.0}},
            'bcc': {'USD': {'rate': 125.0}},
            'qvapay': {'CUP': {'rate': 981.5, 'buy': 978.3, 'sell': 984.8}}
        }
    """
    from datetime import timedelta

    result = {}
    now = datetime.now(timezone.utc)

    for source in ["eltoque", "binance", "bcc", "qvapay"]:
        snapshots = []
        age_minutes = None

        # ESTRATEGIA 1: Intentar obtener datos del timestamp más reciente de ESTA fuente
        subquery = (
            select(func.max(RateSnapshot.fetched_at))
            .where(RateSnapshot.source == source)
            .scalar_subquery()
        )

        # Obtener todos los registros con ese fetched_at
        stmt = select(RateSnapshot).where(
            RateSnapshot.source == source, RateSnapshot.fetched_at == subquery
        )

        try:
            query_result = await session.execute(stmt)
            snapshots = query_result.scalars().all()
        except Exception as e:
            logger.error(f"DB error fetching source {source}: {e}")
            snapshots = []

        # ESTRATEGIA 2: Fallback - si no hay datos en este timestamp, buscar últimos disponibles
        if not snapshots:
            logger.warning(f"⚠️ {source}: Sin datos en timestamp máximo, buscando histórico...")

            # Buscar últimos 15 snapshots disponibles (cualquier fecha)
            fallback_stmt = (
                select(RateSnapshot)
                .where(RateSnapshot.source == source)
                .order_by(RateSnapshot.fetched_at.desc())
                .limit(15)
            )

            try:
                fallback_result = await session.execute(fallback_stmt)
                fallback_snapshots = fallback_result.scalars().all()
            except Exception as e:
                logger.error(f"DB error fetching fallback for {source}: {e}")
                fallback_snapshots = []

            if not fallback_snapshots:
                logger.error(
                    f"❌ {source}: Sin datos históricos en DB - retornando dict vacío"
                )
                result[source] = {}
                continue
            else:
                logger.info(
                    f"✅ {source}: Usando fallback con {len(fallback_snapshots)} registros históricos"
                )

                # ESTRATEGIA 3: Agrupar por currency y tomar el más reciente de cada uno
                # Esto es importante porque podemos tener múltiples snapshots de diferentes fechas
                latest_by_currency: dict[str, RateSnapshot] = {}
                for snap in fallback_snapshots:
                    if snap.currency not in latest_by_currency:
                        latest_by_currency[snap.currency] = snap

                snapshots = list(latest_by_currency.values())
                logger.info(
                    f"✅ {source}: {len(snapshots)} monedas únicas después de agrupar"
                )

        # Calcular edad de los datos
        if snapshots:
            data_age = now - _as_utc(snapshots[0].fetched_at)
            age_minutes = int(data_age.total_seconds() / 60)
            if age_minutes > max_age_minutes:
                logger.warning(
                    f"⚠️ {source}: Datos con {age_minutes}min de antigüedad (stale > {max_age_minutes}min)"
                )
            else:
                logger.info(f"✅ {source}: Datos frescos ({age_minutes}min)")

        # Tasas anteriores de todas las monedas de la fuente en una sola consulta
        prev_map = await _previous_rates_map(session, source, snapshots)

        # Formatear según fuente - NUNCA retornar None, siempre dict
        if source in ["eltoque", "binance", "bcc"]:
            formatted = {}
            for snap in snapshots:
                # Validar que sell_rate no sea None
                if snap.sell_rate is None:
                    logger.warning(f"⚠️ {source}/{snap.currency}: sell_rate es None, saltando")
                    continue

                rate = float(snap.sell_rate)

                # Tasa anterior (ya calculada en lote) para el indicador de cambio
                prev_rate = prev_map.get(snap.currency)

                formatted[snap.currency] = {
                    "rate": rate,
                    "change": calculate_change(rate, prev_rate),
                    "prev_rate": prev_rate,
                    "fetched_at": snap.fetched_at.isoformat(),
                    "data_age_minutes": age_minutes,
                }
                if source == "eltoque":
                    formatted[snap.currency]["offers"] = snap.offers

            result[source] = formatted
            if not formatted:
                logger.warning(f"⚠️ {source}: No se pudo formatear ningún dato válido")

        elif source == "qvapay":
            formatted = {}
            for snap in snapshots:
                if snap.buy_rate is None and snap.sell_rate is None:
                    logger.warning(
                        f"⚠️ {source}/{snap.currency}: buy_rate y sell_rate son None, saltando"
                    )
                    continue

                prev_rate = prev_map.get(snap.currency)
                info = _format_qvapay_snapshot(snap, prev_rate)
                if info is None:
                    continue
                info["fetched_at"] = snap.fetched_at.isoformat()
                info["data_age_minutes"] = age_minutes
                formatted[snap.currency] = info

            result[source] = formatted
            if not formatted:
                logger.warning(f"⚠️ {source}: No se pudo formatear ningún dato válido")

    # Debug final
    total_rates = sum(len(rates) for rates in result.values())
    logger.info(f"✅ get_latest_rates: {total_rates} tasas en total de 5 fuentes")

    return result


async def get_source_rates(
    session: AsyncSession, source: str, max_age_minutes: int = 120, use_cache: bool = False
) -> tuple[dict[str, dict], datetime | None]:
    """Como _get_source_rates, pero un fallo de DB (p. ej. statement timeout) devuelve ({}, None).

    Con use_cache=True reutiliza el resultado (mismo TTL e invalidación que get_latest_rates);
    los fallos de DB nunca se cachean.
    """
    key = ("source", source, max_age_minutes)
    if use_cache and (hit := _cache_get(key)) is not None:
        return hit
    try:
        # Tope propio: una DB lenta no debe retener el request (ni el pool) mas de 10 s.
        value = await asyncio.wait_for(
            _get_source_rates(session, source, max_age_minutes), timeout=DB_READ_TIMEOUT_S
        )
    except Exception as e:  # SQLAlchemyError, TimeoutError del pool/asyncpg/wait_for, OSError
        logger.error("DB error in get_source_rates for %s: %r", source, e)
        return {}, None
    if value[0]:
        last_good.remember(source, *value, only_if_newer=True)
        if use_cache:
            _cache_put(key, value)
    return value


async def eltoque_fallback() -> tuple[dict[str, dict], datetime | None]:
    """Tasas de ElToque cuando la DB no entrega nada: ultima buena (memoria/archivo)
    y, si no hay ninguna (instalacion nueva), consulta en vivo con un solo vuelo."""
    rates, updated_at = last_good.recall("eltoque")
    if rates:
        return rates, updated_at
    async with _live_fallback_lock:
        rates, updated_at = last_good.recall("eltoque")  # otro request pudo llenarla
        if rates:
            return rates, updated_at
        data = await _fetch_safe(_fetch_eltoque_merged, 20, "ElToque")
        if not data:
            return {}, None
        now = datetime.now(timezone.utc)
        rates = {
            r["currency"]: {
                "rate": r["sell_rate"], "change": "neutral", "prev_rate": None, "offers": r.get("offers"),
            }
            for r in _normalize_eltoque_data(data)
        }
        last_good.remember("eltoque", rates, now)
        return rates, now


async def _get_source_rates(
    session: AsyncSession, source: str, max_age_minutes: int = 120
) -> tuple[dict[str, dict], datetime | None]:
    """
    Obtiene tasas de una fuente específica con cambio calculado y estrategia resiliente.

    ESTRATEGIA DE FALLBACK:
    1. Intenta obtener datos del timestamp más reciente
    2. Si no hay, busca últimos datos históricos disponibles
    3. Retorna dict vacío (nunca None) si no hay datos

    Args:
        session: SQLAlchemy async session
        source: 'eltoque' | 'bcc' | 'binance' | 'qvapay'
        max_age_minutes: Máxima edad de datos antes de marcar como stale

    Returns:
        Tupla con (dict de tasas, timestamp actualizado)
        - dict vacío si no hay datos disponibles
    """
    from datetime import timedelta

    now = datetime.now(timezone.utc)

    # ESTRATEGIA 1: Intentar obtener datos del timestamp más reciente
    subquery = (
        select(func.max(RateSnapshot.fetched_at))
        .where(RateSnapshot.source == source)
        .scalar_subquery()
    )

    stmt = select(RateSnapshot).where(
        RateSnapshot.source == source, RateSnapshot.fetched_at == subquery
    )

    query_result = await session.execute(stmt)
    snapshots = query_result.scalars().all()

    # ESTRATEGIA 2: Fallback - buscar histórico si no hay datos recientes
    if not snapshots:
        logger.warning(f"⚠️ {source}: Sin datos recientes, buscando histórico...")

        fallback_stmt = (
            select(RateSnapshot)
            .where(RateSnapshot.source == source)
            .order_by(RateSnapshot.fetched_at.desc())
            .limit(15)
        )
        fallback_result = await session.execute(fallback_stmt)
        fallback_snapshots = fallback_result.scalars().all()

        if not fallback_snapshots:
            logger.error(f"❌ {source}: Sin datos históricos - retornando dict vacío")
            return {}, None
        else:
            logger.info(
                f"✅ {source}: Usando fallback con {len(fallback_snapshots)} registros"
            )

            # Agrupar por currency y tomar el más reciente de cada uno
            latest_by_currency: dict[str, RateSnapshot] = {}
            for snap in fallback_snapshots:
                if snap.currency not in latest_by_currency:
                    latest_by_currency[snap.currency] = snap

            snapshots = list(latest_by_currency.values())

    # Calcular edad de datos
    updated_at = snapshots[0].fetched_at
    data_age = now - _as_utc(updated_at)
    age_minutes = int(data_age.total_seconds() / 60)

    if age_minutes > max_age_minutes:
        logger.warning(f"⚠️ {source}: Datos con {age_minutes}min de antigüedad (stale)")
    else:
        logger.info(f"✅ {source}: Datos frescos ({age_minutes}min)")

    # Tasas anteriores de todas las monedas en una sola consulta
    prev_map = await _previous_rates_map(session, source, snapshots)

    # Formatear datos - NUNCA retornar None
    formatted = {}

    for snap in snapshots:
        if source in ["eltoque", "binance", "bcc"]:
            # Validar que sell_rate no sea None
            if snap.sell_rate is None:
                logger.warning(f"⚠️ {source}/{snap.currency}: sell_rate es None, saltando")
                continue

            rate = float(snap.sell_rate)
            prev_rate = prev_map.get(snap.currency)
            formatted[snap.currency] = {
                "rate": rate,
                "change": calculate_change(rate, prev_rate),
                "prev_rate": prev_rate,
            }
            if source == "eltoque":
                formatted[snap.currency]["offers"] = snap.offers

        elif source == "qvapay":
            if snap.buy_rate is None and snap.sell_rate is None:
                logger.warning(
                    f"⚠️ {source}/{snap.currency}: buy_rate y sell_rate son None, saltando"
                )
                continue

            prev_rate = prev_map.get(snap.currency)
            info = _format_qvapay_snapshot(snap, prev_rate)
            if info is not None:
                formatted[snap.currency] = info

    if not formatted:
        logger.warning(f"⚠️ {source}: No se pudo formatear ningún dato válido")

    return formatted, updated_at


async def get_history(
    session: AsyncSession, source: str, currency: str, days: int
) -> list[RateSnapshot]:
    """
    Obtiene histórico de tasas para una fuente y moneda.

    Args:
        session: SQLAlchemy async session
        source: Fuente de datos
        currency: Moneda a consultar
        days: Días de histórico

    Returns:
        Lista de RateSnapshot ordenados por fetched_at desc
    """
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    stmt = (
        select(RateSnapshot)
        .where(
            RateSnapshot.source == source,
            RateSnapshot.currency == currency,
            RateSnapshot.fetched_at >= cutoff,
        )
        .order_by(RateSnapshot.fetched_at.desc())
    )

    try:
        result = await session.execute(stmt)
        return list(result.scalars().all())
    except Exception as e:
        logger.error(f"DB error fetching history for {source}/{currency}: {e}")
        return []


async def save_history_snapshot(db: AsyncSession, rates_data: dict) -> None:
    """
    Save a snapshot of all rates to the history_snapshots table.
    Called automatically by the scheduler every 15 minutes.

    Accepts both raw scraper formats and normalized test formats.
    """
    from src.models.rates import HistorySnapshot
    from datetime import datetime

    # --- ElToque ---
    eltoque_data = rates_data.get('eltoque') or {}
    if 'tasas' in eltoque_data:
        # Raw API format: {"tasas": {"USD": 365, "EUR": ..., "MLC": ...}}
        eltoque_tasas = eltoque_data.get('tasas') or {}
        eltoque_usd = eltoque_tasas.get('USD')
        eltoque_eur = eltoque_tasas.get('EUR')
        eltoque_mlc = eltoque_tasas.get('MLC')
    else:
        # Normalized test format: {"USD": {"rate": 517.26, ...}, ...}
        eltoque_usd = eltoque_data.get('USD', {}).get('rate')
        eltoque_eur = eltoque_data.get('EUR', {}).get('rate')
        eltoque_mlc = eltoque_data.get('MLC', {}).get('rate')

    # For each currency, value can be dict with 'compra'/'venta' (raw) or 'buy'/'sell' (normalized)
    def _extract_rate(currency_data):
        if not currency_data:
            return None
        # If it's a dict, try _average_buy_sell_rate; if it's numeric, return directly
        if isinstance(currency_data, (int, float)):
            return float(currency_data)
        return _average_buy_sell_rate(currency_data)

    # --- BCC ---
    bcc_data = rates_data.get('bcc') or {}
    bcc_usd = _extract_rate(bcc_data.get('USD'))
    bcc_eur = _extract_rate(bcc_data.get('EUR'))
    bcc_mlc = _extract_rate(bcc_data.get('MLC'))

    # --- Binance ---
    binance_data = rates_data.get('binance') or {}
    if any(k.endswith('USDT') for k in binance_data.keys()):
        # Raw format: {"BTCUSDT": "45000", "ETHUSDT": "2500"}
        btc_price = binance_data.get('BTCUSDT')
        eth_price = binance_data.get('ETHUSDT')
        binance_btc = float(btc_price) if btc_price else None
        binance_eth = float(eth_price) if eth_price else None
    else:
        # Normalized test format: {"BTC": {"rate": 95000}, "ETH": {"rate": 3500}}
        binance_btc = binance_data.get('BTC', {}).get('rate')
        binance_eth = binance_data.get('ETH', {}).get('rate')

    snapshot = HistorySnapshot(
        fetched_at=datetime.now(timezone.utc),
        eltoque_usd=eltoque_usd,
        eltoque_eur=eltoque_eur,
        eltoque_mlc=eltoque_mlc,
        bcc_usd=bcc_usd,
        bcc_eur=bcc_eur,
        bcc_mlc=bcc_mlc,
        binance_btc=binance_btc,
        binance_eth=binance_eth,
    )

    db.add(snapshot)
    await db.commit()
    logger.info(f"📊 History snapshot saved: {snapshot.fetched_at}")


def _average_buy_sell_rate(rate_data: dict | float | None) -> float | None:
    """
    Calculate average of buy/sell rates for a source.
    Supports both Spanish keys ('compra'/'venta') and English ('buy'/'sell').
    
    Args:
        rate_data: Dict with buy/sell keys.
                   For BCC: float directly.
                   None if no data.
    
    Returns:
        Average rate as float, or None if unavailable.
    """
    if not rate_data:
        return None
    
    # Already a numeric value (BCC)
    if isinstance(rate_data, (int, float)):
        return float(rate_data)
    
    # Dictionary with buy/sell (Spanish or English keys)
    buy = rate_data.get('compra', rate_data.get('buy'))
    sell = rate_data.get('venta', rate_data.get('sell'))
    
    # Convert to float if present
    try:
        if buy is not None and sell is not None:
            return (float(buy) + float(sell)) / 2
        elif buy is not None:
            return float(buy)
        elif sell is not None:
            return float(sell)
    except (ValueError, TypeError):
        pass
    
    return None
