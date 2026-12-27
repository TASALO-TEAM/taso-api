"""Image capture service — gestiona la imagen única del post de ElToque.

Modelo (2026-06-30): archivo canónico único, sobrescrito en cada intento.
Una sola fila en DB (upsert), sin historial por fecha. Si la descarga falla,
se sirve el archivo/fila existente marcados como 'stale'.

(2026-09-26, ticket #5): junto con cada descarga fresca de la imagen se
captura también el JSON de tasas de la misma fuente (fetch_cubanomic),
guardado en extra_data.rates. Así el texto que acompaña la imagen siempre
coincide con lo dibujado en ella (mismo instante), sin depender de un
endpoint cacheado aparte que podría desincronizarse.
"""

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Dict, Optional
from zoneinfo import ZoneInfo
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from src.config import get_settings
from src.models.image_snapshot import ImageSnapshot
from src.scrapers.images import download_eltoque_post_image, ensure_directory_exists
from src.scrapers.cubanomic import fetch_cubanomic

logger = logging.getLogger(__name__)

IMAGE_STORAGE_PATH = "/home/ersus/tasalo/taso-api/static/images/eltoque"
CANONICAL_FILENAME = "eltoque_post.png"
CUBA_TZ = ZoneInfo("America/Havana")


def _sha256(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _cuba_date(dt: datetime):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CUBA_TZ).date()


def get_storage_path() -> str:
    return os.environ.get("TASALO_IMAGE_STORAGE_PATH", IMAGE_STORAGE_PATH)


def get_canonical_path() -> str:
    return os.path.join(get_storage_path(), CANONICAL_FILENAME)


# shortcut: vale para un solo proceso uvicorn; con varios workers, lock en Redis.
_on_demand_lock = asyncio.Lock()


async def get_or_capture_image(db: AsyncSession, now: Optional[datetime] = None) -> Dict:
    """Peticion bajo demanda: abre Chromium solo si falta la imagen de hoy (corte 8:00 Cuba)."""
    image = await get_latest_image(db, "eltoque")
    has_file = image is not None and os.path.exists(image.image_path)

    if has_file and not get_settings().toqueimg_always_capture:
        captured = image.captured_at.replace(tzinfo=image.captured_at.tzinfo or timezone.utc)
        captured = captured.astimezone(CUBA_TZ)
        today = (now or datetime.now(CUBA_TZ)).date()
        if captured.date() == today and captured.hour >= 8:
            return {"success": True, "image": image, "cached": True, "stale": False}

    # Ya hay un Chromium abierto por otra peticion: servir lo que hay en vez de abrir otro.
    if has_file and _on_demand_lock.locked():
        return {"success": True, "image": image, "cached": True, "stale": True}

    async with _on_demand_lock:
        return await capture_and_store_image(db)


async def capture_and_store_image(
    db: AsyncSession,
    source: str = "eltoque",
) -> Dict:
    """
    Intenta refrescar la imagen del post (siempre, bajo demanda) y la
    almacena en un path canónico único + una sola fila en DB.

    Estrategia:
      1. Intentar descarga fresca haciendo clic en 'Guardar POST'
      2. Éxito → sobrescribir archivo canónico, upsert de la fila en DB
      3. Fallo → si existe archivo/fila previa, devolverla marcada 'stale'
      4. Fallo total (sin nada previo) → error real

    Args:
        db: Database session
        source: Source name ("eltoque")
    """
    output_path = get_canonical_path()
    await ensure_directory_exists(output_path)

    previous = await get_latest_image(db, source)
    previous_date = _cuba_date(previous.captured_at) if previous else None
    hash_before = _sha256(output_path)
    # Liberar la conexion del pool ANTES de la descarga (hasta ~100 s): una sesion
    # con transaccion abierta retenia un hueco del pool todo ese tiempo (incidente 2026-12-04).
    await db.rollback()

    download_result = await download_eltoque_post_image(output_path)

    if download_result.get("success"):
        # El Toque corta a las 8:00 (Cuba) y a veces tarda en publicar: si el archivo
        # es identico al de un dia anterior, aun no hay imagen de hoy. No se refresca
        # captured_at (el bot lo usa para saber si la imagen es de hoy).
        if (
            hash_before
            and previous_date
            and _sha256(output_path) == hash_before
            and previous_date < datetime.now(CUBA_TZ).date()
        ):
            logger.warning("[capture] Imagen identica a la de %s: aun no hay imagen de hoy (stale)", previous_date)
            previous = await get_latest_image(db, source)  # re-leer: rollback expiro la instancia
            return {
                "success": True,
                "image": previous,
                "cached": True,
                "stale": True,
                "error": "imagen sin cambios desde un dia anterior",
            }
        logger.info("✅ [capture] Imagen refrescada: %s", output_path)
        rates = await _fetch_rates_for_snapshot()
        return await _upsert_snapshot(db, source, output_path, download_result, rates)

    logger.warning(
        "⚠️ [capture] Descarga falló (%s), evaluando fallback local...",
        download_result.get("error", "unknown"),
    )

    existing = await get_latest_image(db, source)
    if existing and os.path.exists(existing.image_path):
        logger.info("♻️ [capture] Sirviendo imagen local existente (stale)")
        return {
            "success": True,
            "image": existing,
            "cached": True,
            "stale": True,
            "error": download_result.get("error"),
        }

    return {
        "success": False,
        "error": download_result.get("error", "Descarga falló y no hay imagen local previa"),
    }


async def _fetch_rates_for_snapshot() -> Optional[dict]:
    """Trae USD/EUR/MLC de la misma fuente, para el mismo instante que la imagen.

    Nunca lanza excepción: si falla, la imagen se guarda igual sin tasas
    en extra_data (mismo espíritu 'nunca falla' del resto del módulo).
    """
    try:
        result = await fetch_cubanomic(days=7)
        if result and result.get("ok"):
            return result.get("data")
    except Exception as e:
        logger.warning("⚠️ [capture] No se pudieron obtener tasas junto a la imagen: %s", e)
    return None


async def _upsert_snapshot(
    db: AsyncSession,
    source: str,
    output_path: str,
    result: dict,
    rates: Optional[dict] = None,
) -> dict:
    """Crea o actualiza la única fila de ImageSnapshot para esta fuente."""
    try:
        existing = await get_latest_image(db, source)
        extra_data = json.dumps({
            "url": "https://iframe.cubanomic.com/",
            "method": "download_guardar_post",
            "rates": rates,
        })

        if existing:
            existing.image_path = output_path
            existing.file_size = result.get("file_size", 0)
            existing.captured_at = datetime.now(timezone.utc)
            existing.extra_data = extra_data
            snapshot = existing
        else:
            snapshot = ImageSnapshot(
                source=source,
                image_path=output_path,
                file_size=result.get("file_size", 0),
                extra_data=extra_data,
            )
            db.add(snapshot)

        await db.commit()
        await db.refresh(snapshot)
        return {"success": True, "image": snapshot, "cached": False, "stale": False}
    except Exception as e:
        await db.rollback()
        logger.error("❌ [capture] Error guardando snapshot en DB: %s", e)
        return {"success": False, "error": str(e)}


async def get_latest_image(
    db: AsyncSession,
    source: str = "eltoque"
) -> Optional[ImageSnapshot]:
    """
    Obtiene la (única) imagen actual para una fuente.

    Args:
        db: Database session
        source: Source name

    Returns:
        ImageSnapshot or None
    """
    stmt = (
        select(ImageSnapshot)
        .where(ImageSnapshot.source == source)
        .order_by(ImageSnapshot.captured_at.desc())
        .limit(1)
    )

    try:
        result = await db.execute(stmt)
        return result.scalars().first()
    except Exception as e:
        logger.error(f"DB error in get_latest_image for {source}: {e}")
        return None
