
# HANDOFF — taso-api / taso-bot (código muerto + recursos del VPS)

Actualizado: 2026-11-11. Plan completo: `tasalo/docs/plans/2026-11-10-codigo-muerto-y-resiliencia-api.md`.

## Decisiones del dueño (Ersus)
- Cubanomic: se quitó scraper de tasas, rutas y job. **NO tocar la captura de imagen** (`image_capture.py`, `/images/eltoque*`, `/toqueimg`): usa `iframe.cubanomic.com` y sigue viva (`scrapers/cubanomic.py` se conserva por eso).
- Prueba de carga al VPS: autorizada, de madrugada, con límite de tasa.
- Rate limit por IP: no.
- Hora de Cuba: mantiene hora de verano (UTC-4) todo el año. Captura de imagen a las **8:15 Cuba** (antes 8:30; ver sesion 2026-11-14 al final) (`timezone="America/Havana"`). El VPS ya corre en hora de Cuba (`date` = CDT).

## Hecho (todo en `main` y desplegado salvo lo marcado)
- API: N+1 de `/latest` y `/eltoque` fuera, caché en memoria (TTL 45 s), ETag + Cache-Control, captura 8:30 Cuba (PR #5).
- API: `logger` definido en `binance.py`/`eltoque.py` (PR #6), `print()` → `logger` (PR #7), pool de conexiones + registro de peticiones por lotes con filtro de escáneres (PR #8), código muerto + Cubanomic de tasas (PR #9, commit 1334fb3). VPS reiniciado con todo esto.
- BD: `VACUUM (ANALYZE) rate_snapshots` hecho (193 mil filas muertas → 0). La poda de `api_request_log` ya existía (30 días en `refresh_all`).
- Bot: imports perezosos (PR #5) y código muerto (PR #6, 85af45f; cadena de imágenes heredada, `file_manager.py`, `check_feature_access`). En el VPS el código ya está en disco.
- VPS: unidades huérfanas `bbchat`, `bia`, `main`, `rss` eliminadas (copias en `/home/ersus/backup-units-bbalert/`).
- Medición (VPS, puerto 8040): `/latest` 1.45 s → 0.55 s frío / 3 ms con caché; `/eltoque` 0.345 s → 0.37 s / 2 ms; `history/daily` 180 días 6.7 s en frío (cuello: ~38 mil filas por red + Python, no la consulta).

## Pendiente (en orden)
1. (Hecho) `taso-bot` reiniciado en el VPS el 2026-11-11 08:35 con 85af45f: activo, ~68 MB RAM, sin Traceback ni aviso `Template base not found`; jobs (alertas de imagen/precio, digest /tspl) arrancaron.
2. (Hecho) Job "Captura diaria imagen ElToque (8:30 Cuba)" verificado el 2026-11-11: corrió 08:30:00, imagen nueva (618 KB), `stale=False`.
3. Prueba de carga de madrugada (hora Cuba) con límite de tasa, midiendo RAM y latencia.
4. Opcional: `history/daily` resuelto en SQL ("lectura más cercana a las 7:00 por día") para pasar de 6.7 s a milisegundos; rama aparte con test de equivalencia.
5. Opcional: `eltoque.py` traga en silencio 401/timeout/red; valorar `logger.warning`.
6. Descartado a propósito (ponytail): `httpx.AsyncClient` compartido en `ai_logic.py` (las llamadas a Groq son poco frecuentes; el ahorro es un handshake TLS).
7. README de taso-bot aún menciona `image_generator.py` (3 líneas); tabla `cubanomic_rates` queda huérfana en la BD (sin migración).

## Ojo
- Alertas de imagen del bot configuradas antes de las 8:30 Cuba reciben la imagen del día anterior (el bot reintenta 3 veces y sigue con la última). Pendiente decidir si se avisa o se valida hora mínima.
- Tests locales: el `.env` apunta a servicios reales y `TestClient(app)` se cuelga; usar `uv run --frozen --with pytest --with pytest-asyncio --with pytest-timeout python -m pytest --timeout=40 <archivo>`. Fallos preexistentes en `main`: `test_rates_service` ×3, `test_bcc` ×2, `test_redis_settings_default_values` (`.env` local). En el bot, 13 fallos preexistentes y `test_p_handler.py` no se recolecta (`p_more_callback` no existe).
- Windows + PowerShell: para ssh enviar scripts por stdin quitando `\r`; las comillas dobles anidadas se rompen.
- `ssh pan` entra sin clave; `sudo` pide contraseña (pedírsela al dueño, no guardarla).
- Un hook de pre-commit sube la versión en cada commit (`pyproject.toml`).


## Sesion 2026-11-14 — captura a las 8:15 con hash y reintentos (decidido por Ersus: "dale")
- **Por que:** hasta el 9/11 el servidor estaba en CST y el cron de "7:05" corria a las 8:05 reales (despues del corte de El Toque, 8:00 Cuba). Al corregir la zona horaria paso a las 7:05 reales (imagen vieja) y se tapo moviendolo a 8:30. Hay 3 capturas hechas entre 8:05 y 8:13 y las tres eran nuevas, por eso 8:15.
- **taso-api (PR #10, `3c6a651`, v0.13.2.0):** cron 8:15 `America/Havana`. `capture_and_store_image` compara el sha256 del archivo con el de antes de descargar: si es identico y el ultimo snapshot es de un dia anterior (fecha Cuba), devuelve `stale=True` **sin refrescar `captured_at`** (el bot usa ese campo para saber si la imagen es de hoy). El job reintenta cada 5 min hasta 7 veces (~8:50) si `stale` o falla (ids `eltoque_image_capture_retry_N`). `misfire_grace_time` 300 s en el cron y 120 s en los reintentos: con el default de APScheduler (1 s) un loop ocupado descartaria el reintento en silencio.
- **taso-bot (PR #12, `5640222`, v0.18.4.0):** `IMAGE_CAPTURE_TIME = "08:15"`. Los avisos cuya hora es anterior a la captura (p. ej. 7:30, que se ajustan a 8:16) se aceptan hasta `CAPTURE_GRACE_MIN = 40` min despues (hasta ~8:56), para cubrir los reintentos de la API. Antes solo valia ±5 min (ticks de 8:15 y 8:20), asi que una imagen que llegara a las 8:30 dejaba a esos usuarios sin envio ese dia. Los avisos a hora fija posterior (9:00) conservan su ventana de 5 min.
- **Verificacion:** 21 tests de captura en verde en taso-api (`uv run ...`, ver "Ojo"); bot: rojo/verde en worktree del VPS (la prueba de captura tardia falla con el codigo anterior), suite 422 pasan + 1 falla conocida (`test_imports_perezosos`, H-031, igual en `main`).
- **Desplegado a medias:** `git pull` hecho en el VPS en ambos repos (api `3c6a651`, bot `5640222`). **FALTA reiniciar `taso-api` y luego `taso-bot`** (pide sudo): hasta entonces corren con el cron de 8:30 y sin reintentos. Reiniciar fuera de 8:10-9:00 Cuba. Tras reiniciar: `journalctl -u taso-api` debe mostrar "ElToque image capture job added (08:15 Cuba)".
- **Sin verificar en vivo:** el primer ciclo real (manana 8:15 Cuba). Mirar el log de taso-api: `Captura diaria de ElToque OK (stale=..., intento=N)`.
- **Limite conocido:** `_sent_today` del bot vive en memoria; si el bot se reinicia entre 8:16 y 8:56 un usuario con aviso temprano podria recibir la imagen dos veces.
- **Descartado (medido):** liberar memoria del bot "descargando" modulos pesados tras usarlos no sirve, Python no devuelve la memoria (177,2 MB antes y despues). El recorte real seria reemplazar `pandas_ta` (H-032, ~70 MB), pendiente de aprobacion.

## Sesion 2026-11-17 - ElToque hibrido y monedas agrupadas
- Plan y tareas: `tasalo/docs/plans/2026-11-17-eltoque-hibrido-y-agrupado-monedas.md` y `taso-bot/task/registro` (BOARD API-T1..T8, D-026, `handoffs/eltoque-hibrido-2026-11-17.md`).
- **Por que:** el token de la API de ElToque vencio el 2026-11-14. Cubanomic (`api.cubanomic.com/api/v1/x-rates`, con `Referer`) se usa como respaldo y como complemento: da ~20 monedas.
- **Hecho en main/VPS (Grok, b347d7f):** 3 intentos a ElToque y Cubanomic solo si fallan.
- **Hecho y desplegado 2026-11-17 (v0.15.0.0):** mezcla API + Cubanomic y alertas al grupo soporte (PR #13, 26 tests); `UDS` de Cubanomic se expone como `ZELLE` (PR #14). El bot (taso-bot PR #53, v0.38.0.0) muestra lista fija EUR, USD, ZELLE, MLC, CLA + BTC, TRX, USDT, BNB.
- **Decidido por Ersus:** monedas de referencia visibles dentro de "Mostrar más", debajo de los grupos Principales, Cripto y Otras; `UDS` = Zelle, `CLA` = tarjeta Clásica; Zelle siempre tras USD en apps, miniapp y extensiones. FALTA: `offers`/`group`/`tier`/`name` en la API y los clientes (ver plan, tareas API-T2..T8).
- Token de ElToque vencido (2026-11-14): la API opera en modo `cubanomic` hasta poner el nuevo en `ELTOQUE_API_KEY` del `.env` del VPS.


### Actualizacion 2026-11-17 (noche) - agrupado en API hecho, version real en el aviso
- **API-T2/T3 HECHAS y desplegadas (PR #16, v0.16.0.0):** `offers` en `rate_snapshots` (migracion 4k aplicada en el VPS), catalogo `eltoque_catalog.py`, `/tasas/latest` y `/tasas/eltoque` devuelven por moneda `name`, `group` (main|crypto|other), `tier` (market|reference), `offers` y `order`. Verificado en vivo en el VPS (23:35 Cuba): 20 monedas, ZELLE justo despues de USD, sin CUP. Las de referencia (offers 0): ZELLE, BNB, LTC, USDT_ERC20, GBP, AUD, BRL, JMD, RUR, SVC, UYP.
- **API-T10 HECHA en main (PR #17, v0.16.1.0), SIN DESPLEGAR:** el aviso de Telegram decia siempre `1.6.0` porque `main.py` tenia `API_VERSION = "1.6.0"` a mano. Ahora `src/version.py` lee `pyproject.toml` (lo sube el hook) y el aviso agrega el commit corto: `taso-api v0.16.1.0 (abc1234) en linea`. Tests: `tests/test_version.py` (2). Para ver el cambio hay que `git pull` en el VPS y `sudo systemctl restart taso-api` (pide sudo a Ersus; fuera de 8:10-9:00 Cuba).
- **LO QUE SIGUE (en este orden):** (1) desplegar API-T10; (2) clientes API-T4 miniapp, API-T5 Android, API-T6 extensiones, cada uno en su rama y PR, leyendo `group/tier/name/offers` (tabla de archivos en el plan); (3) API-T7 token nuevo de ElToque (Ersus); (4) API-T8 verificacion en vivo.
- **Clientes:** el JSON ya trae el orden (`group` + `order`); el cliente solo agrupa y pliega "Mostrar mas" con `tier == reference`. `PREFERRED_ORDER` de respaldo en cada cliente: ZELLE tras USD y CLA tras MLC.
- **Multiagente:** regla permanente jefe + `ayudante-haiku` (solo lectura). Ver `taso-bot/task/registro/PROTOCOLO-JEFE-AYUDANTE.md`; ya esta enlazada desde `CLAUDE.md` y `AGENTS.md` de la raiz.
- **Trampas nuevas:** `uv run --frozen --with ruff ruff ...` (ruff no viene en el venv); en PowerShell los `python -c` con comillas anidadas fallan, usar archivo `.py` o leer el JSON completo con `ssh -T pan "cat /tmp/x.json"`.


## Sesion 2026-12-27 - carreras de alta y suite en verde (CERRADA)
- **Desplegado:** v0.23.2.0 (`25aed1e`) en el VPS, reiniciado 00:42 Cuba; /api/v1/health ok, journal sin tracebacks.
- **Arreglado:** altas simultaneas en `/year` (suscripciones y `year_extra_flag`) -> se captura IntegrityError; en `/tspl` -> `asyncio.Lock` (un solo proceso uvicorn; con varios workers usar pg_advisory_xact_lock). Prueba: `tests/test_subscription_race.py`. Fechas sin zona de SQLite: `rates_service._as_utc`.
- **Pruebas:** 423 pasan en local. `conftest.py` fuerza SQLite temporal e ignora el `.env` (sustituye las notas de "Ojo" sobre fallos preexistentes y cuelgues). Algunas pruebas todavia salen a internet (p. ej. `/admin/refresh`). No se han corrido en el VPS.
- **Comando:** `uv run --no-sync --with pytest --with pytest-asyncio --with pytest-timeout python -m pytest --timeout=40 -q` (si el `.venv` falla: `uv sync --frozen --all-extras`, tarda ~6 min).
- **Pendiente (no pedido aun, preguntar a Ersus):** `bcc.py` usa `verify=False`; dependencias vulnerables (starlette, urllib3, soupsieve, anyio, certifi, idna, lxml, mako, pydantic-settings); `ruff` con avisos previos; en el VPS hay sin versionar `data/`, `static/` y `src/services/rates_service.py.bak` (no tocados).
- **Claves:** `ssh pan` entra sin clave; `sudo` pide contrasena: pedirsela a Ersus, no guardarla.

## Sesion 2026-12-27: /toqueimg sin imagen desde el 22/12 (resuelto y desplegado)
- **Sintoma:** el archivo servido era del 22/12 08:33; la captura fallaba (excedio 100 s / goto timeout / boton no visible) y se servia la vieja (stale).
- **Causa probable:** scope de Chromium en 300M/350M (`src/scrapers/images.py`) con el swap del VPS lleno (1023/1023 MB, procesos de otro usuario). Con 300M se colgaba; con 550M/600M tardaba 11-15 s. No se pudo fechar por que empezo tras el 22 (journal desde el 26).
- **Cambio:** `SCOPE_MEMORY_HIGH=550M`, `SCOPE_MEMORY_MAX=600M`. 21 tests de captura en verde. Desplegado y `taso-api` reiniciado 12:34 Cuba. Captura de las 12:37 OK (imagen del 27/12).
- **Ojo:** la primera captura tras reiniciar (12:35) fallo con "boton no visible"; la siguiente salio. Puede seguir siendo intermitente. Revisar el log tras la captura del 28/12 8:15: `journalctl -u taso-api | grep -E "capture|download"`.
- **Si vuelve:** mirar `free -m` (swap) y `data/diagnostics/`. Capturar a mano: POST `/api/v1/images/eltoque/capture` con `X-API-Key` (ADMIN_API_KEY del `.env` del VPS).
- **Pendiente:** python-review/api-design y ledger ponytail-debt, pedidos y no hechos.

## Sesion 2026-12-27: viabilidad de Obscura en lugar de Chromium (decidido: NO cambiar)
- **Uso de navegador en produccion:** solo la captura de `/toqueimg` (`src/scrapers/images.py`). En taso-inv y taso-hb son scripts de verificacion (con Brave en el PC). Chromium no queda residente.
- **Prueba (VPS, Obscura v0.2.9 en /tmp, ya borrado):** carga y dibuja la pagina; el clic en "Guardar POST" no dispara descarga (2 de 2) y el canvas interceptado sale en blanco (70x141 px). Ver tambien issue h4ckf0r0day/obscura#1541 (descargas).
- **Memoria medida (pico del scope):** Chromium 519 MB (una medida, ~16 s); Obscura 142-228 MB sin producir la imagen.
- **Ojo:** 519 MB esta cerca de MemoryHigh=550M; si vuelve a fallar, mirar esto primero.
- **Sin probar:** recortar memoria de Chromium (flags / bloquear recursos). Opcional: `chromium-1208` (364 MB de disco) no lo usa la captura (usa chrome-headless-shell); no se borro.
- **Reevaluar Obscura** si una version nueva genera el canvas y la descarga.

## Sesion 2026-12-27 (tarde): Obscura, "pausar" Chromium y auditoria

### Estado
- **Commit subido a main, SIN DESPLEGAR** (falta OK de Ersus: `git pull` en el VPS y `sudo systemctl restart taso-api`, fuera de 8:10-9:00 Cuba).
- **Que cambia:** `POST /eltoque/capture` (cada `/toqueimg`) ya no abre Chromium si la imagen de hoy (capturada desde las 8:00 Cuba) esta guardada. Si ya hay una captura en curso sirve la anterior como `stale`. El job de las 8:15 no cambia. Volver atras: `TOQUEIMG_ALWAYS_CAPTURE=true` en `.env` + reinicio. Con el valor por defecto no se puede forzar una recaptura de la imagen de hoy. Suite: 426 pasan.
- **Verificar tras desplegar:** `/toqueimg` dos veces; en `journalctl -u taso-api` no debe salir `Imagen refrescada` por esas peticiones.

### Obscura
- Instalado v0.2.9 en `/home/ersus/.local/bin/obscura` (sha256 del tar `c96b3997f6a9993b113d3f680d4c0799583dace51bc6329803b34d9ec9c71b25`). `obscura mcp` responde y lista las herramientas `browser_*`.
- **No sirve para la imagen del bot:** sin descarga; en foto de pantalla solo salen banderas/flechas a tamano pequeno (tarjeta 600 px), con zoom o recorte se pierden. No repetir.
- El Claude Code del VPS es del usuario `mowgli` (no de `ersus`). NO se toco su cuenta. Comando para que lo active el:
  `mkdir -p ~/.local/bin && cd ~/.local/bin && curl -fsSL https://github.com/h4ckf0r0day/obscura/releases/download/v0.2.9/obscura-x86_64-linux.tar.gz | tar xz && claude mcp add --scope user obscura -- $HOME/.local/bin/obscura mcp`
- Memoria (RSS): mowgli 769 MB (uorbtrade 307, fcc-server 227, claude 218), ersus 453. No habia ningun Chrome abierto: Chromium en reposo no gasta RAM.

### Auditoria (taso-api; carga supuesta: un bot y pocas apps, 1 proceso uvicorn)
1. **Urgente:** el puerto 8040 responde desde internet en HTTP sin cifrar (`/api/v1/health` 200), saltandose Caddy. Arreglo: escuchar en 127.0.0.1 (antes confirmar que ningun cliente usa IP:8040).
2. `src/scrapers/bcc.py`: `verify=False`; alguien en el camino podria colar tasas falsas. Quitarlo y probar el certificado de bc.gob.cu.
3. `db_backup_service.create_backup` usa `subprocess.run` (hasta 600 s) dentro de un endpoint async: congela toda la API durante el backup. Arreglo: `await asyncio.to_thread(...)` en `routers/db_admin.py`.
4. `/api/v1/tasas/history/local` es publico, admite 730 dias y carga todas las filas en memoria para promediar. Arreglo: agregar en SQL o bajar el maximo.
5. API: los errores de `/images/*` responden HTTP 200 con `ok:false`; el monitoreo los cuenta como exito. Cambiarlo exige revisar los clientes.
- No revisado: stats, year, tickets, alertas de precio, colector de liquidaciones, dependencias, logs.

### Deuda ponytail (3 marcas, 0 sin disparador)
- `src/database.py` statement_timeout por server_settings: no vale con pgbouncer en modo transaccion.
- `src/services/tspl_service.py` asyncio.Lock: un solo proceso; con workers, pg_advisory_xact_lock.
- `src/services/image_capture.py` asyncio.Lock: un solo proceso; con workers, lock en Redis.

### Herramientas
- claude-mem no estaba disponible (sin MCP y el worker local 127.0.0.1:37777 no responde).

### Despliegue (2026-12-27, ~13:16 Cuba y siguiente reinicio)
- Lo anterior marcado "SIN DESPLEGAR" **ya esta desplegado** (OK de Ersus). Verificado: 2 POST de captura en 0,16 y 0,18 s, 0 capturas con navegador.
- Auditoria 2 (verify=False en bcc.py) y 3 (backup bloqueante) **arreglados** y desplegados con este commit. El certificado de bc.gob.cu valida desde el VPS.
- Auditoria 1 (puerto 8040): **NO cerrar aun**. `taso-ext` usa `http://tasalo.duckdns.org:8040` por defecto (`src/constants.js`, `manifest.json`). Orden: publicar taso-ext con `https://tasalo.duckdns.org` (como ya hace la de Firefox), esperar a que se actualicen los usuarios, y luego escuchar en 127.0.0.1.
- Siguen pendientes: auditoria 4 y 5, y que `mowgli` active Obscura en su Claude Code.
