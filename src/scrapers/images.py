"""Scraper de la imagen del post de iframe.cubanomic.com.

Enfoque (2026-06-30): en vez de hacer screenshot de un elemento del DOM
(#imgtasa, frágil por timing de render de la SPA Vue), se intercepta el
evento de descarga que dispara el botón "Guardar POST". Ese botón genera
la imagen real del post (vía canvas -> Blob) y el navegador emite un
evento de descarga que Playwright puede capturar directamente con
page.expect_download(), sin importar si es un <a download> o un Blob
generado por JS.

Ejecución: solo bajo petición (nunca en loop), resultado sobrescribe
siempre el mismo archivo canónico en disco.

(2026-12-04, incidente del pool) Aislamiento: Chromium ya NO corre dentro del
proceso de la API. Un reintento de captura se colgó 3 h en el mismo cgroup
(MemoryHigh=300MiB) y congeló todo el servicio. Ahora:
  - `download_eltoque_post_image` lanza un subproceso (`python -m src.scrapers.images`)
    con start_new_session=True y timeout DURO: al vencer se mata todo el grupo.
  - Si existe un user-manager de systemd (loginctl enable-linger), el subproceso
    se ejecuta en un scope propio con MemoryMax, fuera del cgroup de la API.
  - `browser.close()` tiene límite propio (antes podía bloquear sin fin).
"""

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Dict, List

logger = logging.getLogger(__name__)

TARGET_URL = "https://iframe.cubanomic.com/"
BUTTON_TEXT = "Guardar POST"

# Timeout esperando que el botón esté visible (ms)
BUTTON_WAIT_MS = 15000
# Timeout esperando que se dispare el evento de descarga tras el clic (ms)
DOWNLOAD_WAIT_MS = 20000
# Límite para cerrar el navegador (s): antes un close() colgado bloqueaba horas.
BROWSER_CLOSE_TIMEOUT_S = 8
# Timeout DURO del subproceso completo (s). Mata el grupo de procesos al vencer.
HARD_TIMEOUT_S = 100
# Límites de memoria del scope aislado (si hay user-manager de systemd).
SCOPE_MEMORY_MAX = "350M"
SCOPE_MEMORY_HIGH = "300M"

_CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=192",
]


DIAG_KEEP = 5


def _diag_dir() -> Path:
    env = os.environ.get("TASALO_DATA_DIR")
    return (Path(env) if env else Path(__file__).resolve().parents[2] / "data") / "diagnostics"


def _podar_diagnosticos(directorio: Path, keep: int = DIAG_KEEP) -> None:
    """Deja solo los `keep` diagnosticos mas recientes (cada uno = .png + .html)."""
    try:
        grupos = sorted({f.stem for f in directorio.glob("captura_*")}, reverse=True)
        for stem in grupos[keep:]:
            for f in directorio.glob(f"{stem}.*"):
                f.unlink()
    except Exception:
        pass


async def _guardar_diagnostico(page, directorio: Path = None) -> str:
    """Guarda captura y HTML cuando falla la descarga (en data/diagnostics, NO en static).

    Devuelve un resumen (botones visibles + nombre del diagnostico) para el mensaje de
    error. Nunca lanza ni tarda mas de ~20 s.
    """
    try:
        d = directorio or _diag_dir()
        d.mkdir(parents=True, exist_ok=True)
        stem = time.strftime("captura_%Y%m%d_%H%M%S")
        try:
            await asyncio.wait_for(page.screenshot(path=str(d / f"{stem}.png")), timeout=10)
        except Exception as e:
            logger.warning("[download] no se pudo guardar el screenshot de diagnostico: %r", e)
        html = await asyncio.wait_for(page.content(), timeout=5)
        (d / f"{stem}.html").write_text(html[:200_000], encoding="utf-8")
        botones = await asyncio.wait_for(page.get_by_role("button").all_inner_texts(), timeout=5)
        _podar_diagnosticos(d)
        return f"botones={[b.strip()[:30] for b in botones][:8]} diag={stem}"
    except Exception as e:
        return f"sin diagnostico ({e!r})"


async def _download_in_process(output_path: str, timeout: int = 30000) -> Dict:
    """Descarga real con Playwright. Debe ejecutarse SOLO en el subproceso."""
    try:
        from playwright.async_api import async_playwright, Error as PlaywrightError
    except ImportError:
        return {"success": False, "error": "Playwright no instalado"}

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=_CHROMIUM_ARGS)
            try:
                page = await browser.new_page(
                    viewport={"width": 1280, "height": 900},
                    accept_downloads=True,
                )
                await page.goto(TARGET_URL, wait_until="networkidle", timeout=timeout)

                button = page.get_by_role("button", name=BUTTON_TEXT)
                try:
                    await button.wait_for(state="visible", timeout=BUTTON_WAIT_MS)
                except PlaywrightError:
                    diag = await _guardar_diagnostico(page)
                    return {
                        "success": False,
                        "error": f"Botón '{BUTTON_TEXT}' no visible tras {BUTTON_WAIT_MS}ms ({diag})",
                    }

                try:
                    async with page.expect_download(timeout=DOWNLOAD_WAIT_MS) as download_info:
                        await button.click()
                    download = await download_info.value
                except PlaywrightError as e:
                    diag = await _guardar_diagnostico(page)
                    return {"success": False, "error": f"No se disparó descarga tras el clic: {e} ({diag})"}

                await download.save_as(output_path)
                file_size = os.path.getsize(output_path)
                logger.info("✅ [download] Imagen descargada: %s (%d bytes)", output_path, file_size)
                return {"success": True, "file_size": file_size}
            finally:
                try:
                    await asyncio.wait_for(browser.close(), timeout=BROWSER_CLOSE_TIMEOUT_S)
                except Exception as e:  # incluye TimeoutError: el subproceso muere igual al terminar
                    logger.warning("[download] browser.close() no terminó limpio: %r", e)
    except PlaywrightError as e:
        return {"success": False, "error": f"Playwright error: {e}"}
    except Exception as e:
        return {"success": False, "error": repr(e)}


def _isolation_prefix(hard_timeout: int) -> tuple:
    """Prefijo `systemd-run --user --scope` y env, o ([], env) si no hay user-manager."""
    env = dict(os.environ)
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is None or not shutil.which("systemd-run"):
        return [], env
    runtime = f"/run/user/{uid}"
    if not os.path.exists(f"{runtime}/bus"):
        return [], env
    env["XDG_RUNTIME_DIR"] = runtime
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    prefix: List[str] = [
        "systemd-run", "--user", "--scope", "--quiet",
        "-p", f"MemoryMax={SCOPE_MEMORY_MAX}",
        "-p", f"MemoryHigh={SCOPE_MEMORY_HIGH}",
        "-p", f"RuntimeMaxSec={hard_timeout + 10}",
    ]
    return prefix, env


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    except AttributeError:  # Windows (solo tests locales)
        proc.kill()


def _worker_argv(output_path: str, timeout: int) -> List[str]:
    return [sys.executable, "-m", "src.scrapers.images", output_path, str(timeout)]


async def download_eltoque_post_image(
    output_path: str,
    timeout: int = 30000,
    hard_timeout: int = HARD_TIMEOUT_S,
) -> Dict:
    """Descarga la imagen del post en un subproceso aislado con timeout duro.

    Nunca bloquea el event loop de la API más de `hard_timeout` segundos y nunca
    lanza excepciones: siempre devuelve dict con success/file_size/error.
    """
    prefix, env = _isolation_prefix(hard_timeout)
    cmd = [*prefix, *_worker_argv(output_path, timeout)]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except Exception as e:
        return {"success": False, "error": f"No se pudo lanzar la captura: {e!r}"}

    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=hard_timeout)
    except asyncio.TimeoutError:
        _kill_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            pass
        logger.error("[download] Captura excedió %ds: subproceso terminado a la fuerza", hard_timeout)
        return {"success": False, "error": f"Captura excedió {hard_timeout}s (terminada a la fuerza)"}
    except asyncio.CancelledError:
        _kill_group(proc)
        raise

    for line in reversed(out.decode("utf-8", "replace").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                break
    return {"success": False, "error": f"Captura sin resultado válido (rc={proc.returncode})"}


async def ensure_directory_exists(output_path: str) -> None:
    """Asegura que el directorio padre existe."""
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)


if __name__ == "__main__":  # subproceso: python -m src.scrapers.images <ruta> [timeout_ms]
    _out = sys.argv[1]
    _timeout = int(sys.argv[2]) if len(sys.argv) > 2 else 30000
    _res = asyncio.run(_download_in_process(_out, _timeout))
    print(json.dumps(_res))
    sys.stdout.flush()
    os._exit(0 if _res.get("success") else 1)  # no esperar a hilos/driver colgados
