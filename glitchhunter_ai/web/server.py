"""
GlitchHunter AI - Servidor Web FastAPI & Radar en Tiempo Real
Provee:
- Dashboard reactivo Cyberpunk/Terminal en tiempo real (HTML5/Tailwind/Lucide)
- Canal WebSocket (/ws/glitches) con broadcast instantáneo de nuevos glitches
- Endpoints REST (/api/glitches, /api/scan, /api/test-glitch, /api/stats, /api/status)
"""

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Security, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from glitchhunter_ai.config import (
    FORWARD_API_KEY,
    FORWARD_TO_URL,
    INGEST_MAX_PRODUCTS,
    ALLOW_TEST_GLITCH,
    API_AUTH_KEY,
    AUTO_SCAN_ENABLED,
    CORS_ORIGINS,
    DIRECT_DEEP_INTERVAL_SECONDS,
    DIRECT_DEEP_MAX_SECONDS,
    DIRECT_DEEP_MIN_SECONDS,
    DIRECT_FETCH_WORKERS,
    DIRECT_HOT_INTERVAL_SECONDS,
    DIRECT_PCFACTORY_PAGES_PER_CYCLE,
    DIRECT_PUBLISH_EVERY_SECONDS,
    DIRECT_SCAN_CATEGORIES,
    DIRECT_SCAN_ENABLED,
    DIRECT_STORE_INTERVALS,
    DIRECT_RETRY_SECONDS,
    DIRECT_SCAN_INTERVAL_SECONDS,
    EVENT_DIRECT_SCAN_INTERVAL_SECONDS,
    EVENT_MODE,
    EVENT_WINDOWS,
    DATA_DIR,
    MIN_DISCOUNT_PERCENTAGE,
    SCAN_INTERVAL_SECONDS,
    STORES,
    USE_LIVE_SCRAPING,
    WEB_HOST,
    WEB_PORT,
)
from glitchhunter_ai.core.backing import parse_utc
from glitchhunter_ai.core.cart_sniper import generate_direct_add_to_cart_url
from glitchhunter_ai.core.shelves import shelf_category
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.models import (
    GlitchAlert,
    GlitchSeverity,
    GlitchVerdict,
    ProductItem,
    SemanticClassificationResult,
)
from glitchhunter_ai.core.best_deals import BestDealsCurator
from glitchhunter_ai.core.continuous_reader import ContinuousReader
from glitchhunter_ai.core.forwarder import Forwarder
from glitchhunter_ai.core.home_rank import HomeRanker, line_key
from glitchhunter_ai.core.interests import Interests
from glitchhunter_ai.core.live_search import LiveSearch
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline, PipelineBusyError
from glitchhunter_ai.core.search import watch_pattern, watch_text, watches
from glitchhunter_ai.core.price_signals import _is_retail_price_point, active_event, is_odd_price, parse_event_windows, risk_tier, price_lag_label
from glitchhunter_ai.core.store_health import global_store_health
from glitchhunter_ai.notifications.telegram_bot import TelegramAlertDispatcher
from glitchhunter_ai.notifications.telegram_feedback import TelegramFeedbackPoller
from glitchhunter_ai.scrapers.direct_reader import DIRECT_STORES, STORE_NAMES as DIRECT_STORE_NAMES

logger = logging.getLogger("GlitchHunter.Server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = Path(__file__).resolve().parent
STATIC_PATH = BASE_DIR / "static"


class ConnectionManager:
    """Administrador de conexiones WebSocket para broadcast en tiempo real."""

    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        logger.info(f"⚡ Cliente WebSocket conectado. Total activos: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
            logger.info(f"🔌 Cliente WebSocket desconectado. Total activos: {len(self.active_connections)}")

    async def broadcast(self, message: dict):
        """Difunde un mensaje JSON a todos los clientes web conectados."""
        if not self.active_connections:
            return

        dead_connections = []
        for connection in self.active_connections:
            try:
                await connection.send_json(message)
            except Exception:
                dead_connections.append(connection)

        for dead in dead_connections:
            self.disconnect(dead)


manager = ConnectionManager()
db = PriceDatabase()
pipeline = GlitchHuntingPipeline(db=db)
best_deals = BestDealsCurator(db)
interests = Interests(db)
home_ranker = HomeRanker(db, interests)
live_search = LiveSearch(pipeline, workers=DIRECT_FETCH_WORKERS)

MAIN_EVENT_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _sync_broadcast_callback(alert: Any):
    """
    Callback thread-safe invocado por el pipeline (desde hilos de trabajo o loop principal)
    para encolar broadcast en el event loop principal de asyncio.
    Garantiza que alertas detectadas en worker threads se transmitan vía WebSocket sin perderse.
    """
    try:
        if isinstance(alert, dict):
            payload = alert
        elif hasattr(alert, "model_dump"):
            payload = alert.model_dump(mode="json")
        else:
            payload = {"type": "alert", "data": str(alert)}

        global MAIN_EVENT_LOOP
        loop = MAIN_EVENT_LOOP
        if loop is None or not loop.is_running():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(manager.broadcast(payload), loop)
        else:
            logger.debug("No hay event loop principal activo disponible para broadcast WebSocket.")
    except Exception as exc:
        logger.debug(f"Error en _sync_broadcast_callback: {exc}")


pipeline.on_glitch_callback = _sync_broadcast_callback


async def background_scanner_loop():
    """
    Revisor Continuo Profesional (Arquitectura de Excelencia).
    Escanea periódicamente las tiendas. Si una oferta ya existe al mismo precio,
    la mantiene viva en la página silenciosamente y NUNCA repite la notificación.
    Solo alerta y notifica cuando descubre ofertas genuinamente nuevas o caídas de precio mayores.
    """
    if not AUTO_SCAN_ENABLED:
        logger.info("ℹ️ Escaneo automático en segundo plano desactivado por configuración.")
        return

    logger.info(f"🔄 Revisor Continuo de Retail activo (ciclo cada {SCAN_INTERVAL_SECONDS}s).")

    while True:
        try:
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)
            now_str = datetime.now().strftime("%H:%M:%S")
            loop = asyncio.get_running_loop()
            detected = await loop.run_in_executor(
                None, lambda: pipeline.run_scan(USE_LIVE_SCRAPING, wait_for_lock_seconds=180)
            )
            stats = db.get_stats()
            total_g = stats.get("total_glitches", 0)
            total_d = stats.get("moderate_deals", 0)
            if detected:
                logger.info(
                    f"⚡ [Revisor Continuo {now_str}] {len(detected)} NUEVA(S) OFERTA(S) detectada(s) y notificadas por única vez. "
                    f"({total_g} glitches y {total_d} ofertas comerciales activas en radar)"
                )
            else:
                logger.info(
                    f"⏱️ [Revisor Continuo {now_str}] Catálogo verificado en las 7 fuentes: 0 ofertas nuevas. "
                    f"Radar activo con {total_g} glitches (≥65%) y {total_d} ofertas comerciales (40%-64%)."
                )
        except asyncio.CancelledError:
            logger.info("🛑 Tarea de escáner en segundo plano cancelada limpiamente.")
            break
        except Exception as exc:
            logger.error(f"❌ Error en ciclo de escaneo automático: {exc}")


EVENT_WINDOW_LIST = parse_event_windows(EVENT_WINDOWS)


def current_direct_interval() -> int:
    """Intervalo del escaneo directo: más frecuente mientras hay un evento comercial activo."""
    if active_event(EVENT_WINDOW_LIST, EVENT_MODE):
        return min(DIRECT_SCAN_INTERVAL_SECONDS, EVENT_DIRECT_SCAN_INTERVAL_SECONDS)
    return DIRECT_SCAN_INTERVAL_SECONDS


def next_direct_delay(interval: float, elapsed: float, skipped: bool) -> float:
    """
    Espera hasta el próximo escaneo directo. El intervalo se cuenta de inicio a inicio (un escaneo
    de 50 s con intervalo de 60 s espera 10 s, no 60), y si se omitió por un escaneo completo en
    curso se reintenta pronto en vez de perder un intervalo entero.
    """
    if skipped:
        return float(DIRECT_RETRY_SECONDS)
    return max(5.0, float(interval) - elapsed)


async def direct_scanner_loop():
    """
    Escaneo directo frecuente de Falabella y Ripley (modo híbrido): watchlist y categorías
    prioritarias leídas en tiempo real desde la tienda, entre los ciclos del escaneo completo.
    """
    logger.info(
        f"⚡ Escaneo directo {', '.join(DIRECT_STORE_NAMES[s] for s in DIRECT_STORES)} activo (cada {DIRECT_SCAN_INTERVAL_SECONDS}s, "
        f"categorías: {', '.join(DIRECT_SCAN_CATEGORIES) or 'solo watchlist'})."
    )
    last_event = None
    delay = float(current_direct_interval())
    while True:
        try:
            event = active_event(EVENT_WINDOW_LIST, EVENT_MODE)
            if event != last_event:
                if event:
                    logger.info(f"🎯 Modo evento ACTIVO ({event}): escaneo directo cada {current_direct_interval()}s.")
                elif last_event:
                    logger.info(f"🎯 Modo evento terminado: escaneo directo vuelve a cada {DIRECT_SCAN_INTERVAL_SECONDS}s.")
                last_event = event
            await asyncio.sleep(delay)
            started = time.monotonic()
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, lambda: pipeline.run_direct_scan(categories=DIRECT_SCAN_CATEGORIES)
            )
            delay = next_direct_delay(
                current_direct_interval(), time.monotonic() - started, pipeline.last_direct_scan_skipped
            )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.error(f"❌ Error en escaneo directo: {exc}")
            delay = float(current_direct_interval())


CONTINUOUS_READER: Optional[ContinuousReader] = None


def event_speed() -> float:
    """Factor de ritmo de los lectores: en eventos comerciales todo se lee más seguido."""
    if active_event(EVENT_WINDOW_LIST, EVENT_MODE) and DIRECT_SCAN_INTERVAL_SECONDS > 0:
        return max(0.25, min(1.0, EVENT_DIRECT_SCAN_INTERVAL_SECONDS / DIRECT_SCAN_INTERVAL_SECONDS))
    return 1.0


def _notify_feed_published(count: int) -> None:
    if MAIN_EVENT_LOOP is not None:
        asyncio.run_coroutine_threadsafe(manager.broadcast({"type": "feed_new", "count": count}), MAIN_EVENT_LOOP)


def build_continuous_reader() -> ContinuousReader:
    global CONTINUOUS_READER
    CONTINUOUS_READER = ContinuousReader(
        pipeline,
        workers=DIRECT_FETCH_WORKERS,
        hot_interval=DIRECT_HOT_INTERVAL_SECONDS,
        deep_interval=DIRECT_DEEP_INTERVAL_SECONDS,
        deep_min=DIRECT_DEEP_MIN_SECONDS,
        deep_max=DIRECT_DEEP_MAX_SECONDS,
        store_intervals=DIRECT_STORE_INTERVALS,
        publish_every=DIRECT_PUBLISH_EVERY_SECONDS,
        categories=DIRECT_SCAN_CATEGORIES,
        catalog_pages=DIRECT_PCFACTORY_PAGES_PER_CYCLE,
        speed_fn=event_speed,
        on_published=_notify_feed_published,
    )
    return CONTINUOUS_READER


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ciclo de vida del servidor: inicializa BD, corre escaneo inicial y activa bucle de fondo."""
    global MAIN_EVENT_LOOP
    MAIN_EVENT_LOOP = asyncio.get_running_loop()
    logger.info("🚀 Iniciando Radar Web GlitchHunter AI...")
    db.init_db()

    # Si la base de datos está vacía, el primer escaneo corre en un hilo de trabajo
    # para no bloquear el arranque del servidor mientras se scrapean las tiendas
    stats = db.get_stats()
    initial_scan = None
    # Publicar en el canal las ofertas del catálogo actual que aún no se habían publicado
    if USE_LIVE_SCRAPING:
        pipeline.publish_new_deals()
    if stats.get("total_products", 0) == 0:
        logger.info("📡 Inicializando radar: ejecutando primer escaneo LIVE de catálogo retail chileno...")
        initial_scan = MAIN_EVENT_LOOP.run_in_executor(None, pipeline.run_scan, USE_LIVE_SCRAPING)

    # Iniciar la tarea de escaneo periódico en segundo plano
    scanner_task = asyncio.create_task(background_scanner_loop())
    # Lectores por tienda: cada tienda con su propio ritmo (reemplaza al escaneo directo por ciclos)
    readers = None
    if USE_LIVE_SCRAPING and AUTO_SCAN_ENABLED and DIRECT_SCAN_ENABLED:
        readers = build_continuous_reader()
        readers.start()
    # Agente "Lo mejor": cada hora guarda el top del día (las mejores ofertas quedan registradas)
    best_deals.start()
    # Unir paneles: cada lectura de este radar también se envía al radar de destino
    forwarder = None
    if FORWARD_TO_URL:
        if not FORWARD_API_KEY:
            logger.warning("⚠️ [Reenvío] FORWARD_TO_URL sin FORWARD_API_KEY: el servidor de destino rechazará las lecturas.")
        forwarder = Forwarder(FORWARD_TO_URL, FORWARD_API_KEY, queue_dir=DATA_DIR / "forward_queue").start()
        pipeline.forwarder = forwarder
    direct_task = None

    # Receptor de votos 👍/👎 de Telegram (solo con un bot real, fuera del modo simulación)
    feedback_poller = None
    if not pipeline.telegram_dispatcher.is_simulation:
        feedback_poller = TelegramFeedbackPoller(pipeline.telegram_dispatcher.bot_token, db)
        feedback_poller.start()

    yield

    if feedback_poller:
        feedback_poller.stop()
    if forwarder:
        forwarder.stop()
    best_deals.stop()

    # Cancelar tareas al apagar el servidor
    if readers:
        readers.stop()
    if direct_task:
        direct_task.cancel()
    scanner_task.cancel()
    try:
        await scanner_task
    except asyncio.CancelledError:
        pass
    if initial_scan is not None and not initial_scan.done():
        logger.info("⏳ Esperando a que finalice el escaneo inicial en curso...")
        await asyncio.wait([initial_scan])
    logger.info("🛑 Apagando Radar Web GlitchHunter AI...")


api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _is_allowed_origin(origin: Optional[str], host: Optional[str], scheme: str = "http") -> bool:
    """
    Sin cabecera Origin (curl, CLI, tests) se permite. Con Origin, solo el propio dashboard
    (mismo host) o los orígenes configurados en CORS_ORIGINS. Un POST sin cuerpo desde otra
    página es una "simple request" que el navegador envía sin preflight: sin este control,
    cualquier sitio que visite el usuario podría lanzar escaneos o votar.
    """
    if not origin:
        return True
    allowed = set(parsed_origins)
    if host:
        allowed.update({f"{scheme}://{host}", f"http://{host}", f"https://{host}"})
    return origin.rstrip("/") in allowed


def verify_same_origin(request: Request) -> bool:
    """Rechaza peticiones que cambian datos si vienen de otro sitio web."""
    if not _is_allowed_origin(request.headers.get("origin"), request.headers.get("host"), request.url.scheme):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origen no permitido.")
    return True


def verify_admin_key(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
    authorization: Optional[str] = Header(None),
) -> bool:
    """
    Control de Acceso Administrativo (Hallazgo 3 de Auditoría):
    Protege rutas de escaneo e inyección. Si API_AUTH_KEY está configurada en .env,
    exige coincidencia con 'X-API-Key' o 'Authorization: Bearer <key>'.
    En modo desarrollo local (API_AUTH_KEY vacía), permite acceso transparente.
    """
    verify_same_origin(request)
    if not API_AUTH_KEY:
        return True

    provided_key = api_key
    if not provided_key and authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            provided_key = parts[1]
        elif len(parts) == 1:
            provided_key = parts[0]

    if not provided_key or provided_key != API_AUTH_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación administrativa requerida: API Key inválida o ausente.",
        )
    return True


app = FastAPI(
    title="GlitchHunter AI - Retail Glitch Radar",
    description="Plataforma de detección en tiempo real de errores de precio y bugs retail en Chile",
    version="1.0.0",
    lifespan=lifespan,
)

# Configuración de CORS dinámica según configuración de entorno
parsed_origins = [o.strip() for o in CORS_ORIGINS.split(",") if o.strip()]

app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=parsed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def no_stale_frontend(request: Request, call_next):
    """
    La página y sus archivos estáticos se revalidan siempre (no-cache + ETag): sin esto, el
    navegador puede seguir mostrando una versión antigua de la página después de una actualización.
    """
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# Montar archivos estáticos para la interfaz de usuario
if STATIC_PATH.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_PATH)), name="static")


@app.get("/", include_in_schema=False)
async def serve_index():
    """Sirve la interfaz web interactiva tipo terminal / radar."""
    index_file = STATIC_PATH / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return JSONResponse({"status": "ok", "message": "GlitchHunter AI backend corriendo. /static/index.html no encontrado."})


@app.websocket("/ws/glitches")
async def websocket_glitches_endpoint(websocket: WebSocket):
    """
    Canal WebSocket bidireccional en tiempo real.
    Emite instantáneamente cada nuevo glitch detectado por el pipeline.
    """
    if not _is_allowed_origin(websocket.headers.get("origin"), websocket.headers.get("host")):
        await websocket.close(code=1008)
        return
    await manager.connect(websocket)
    try:
        # Enviar estado de bienvenida al conectar
        await websocket.send_json({
            "type": "WELCOME",
            "message": "Conectado al radar en tiempo real de GlitchHunter AI",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        while True:
            # Mantener conexión viva y procesar pings de clientes
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as exc:
        logger.debug(f"Cierre de conexión WebSocket: {exc}")
        manager.disconnect(websocket)


def _match_watchlist_entries(
    title: str,
    best_price: Optional[float] = None,
    entries: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Evalúa coincidencia contra entradas de watchlist en memoria (evita consultas N+1)."""
    if not title:
        return False
    wl = entries if entries is not None else db.get_watchlist_entries()
    text = watch_text(title)
    for entry in wl:
        kw = str(entry.get("keyword") or "")
        if kw and watches(kw, text):
            cap = entry.get("max_price")
            if cap is None or best_price is None or best_price <= float(cap):
                return True
    return False


def _attach_feedback_votes(cards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Hidrata `upvotes` y `downvotes` en lote para tarjetas de feed / lo mejor."""
    if not cards:
        return cards
    votes = db.get_feedback_counts([c.get("alert_id") for c in cards if c.get("alert_id")])
    for c in cards:
        v = votes.get(c.get("alert_id"), {})
        c["upvotes"] = int(v.get("up", c.get("upvotes") or 0))
        c["downvotes"] = int(v.get("down", c.get("downvotes") or 0))
    return cards


def format_glitch_record(
    row: Dict[str, Any],
    watchlist_entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Convierte un registro de glitch de la BD al formato anidado esperado por app.js."""
    store_id = row.get("store_id") or "retail"
    store_name = next((s["name"] for s in STORES if s["id"] == store_id), store_id.title())
    current_price = float(row.get("current_price") or 0.0)
    normal_price = float(row.get("normal_price") or 0.0)
    discount_pct = float(row.get("discount_pct") or 0.0)
    savings_clp = float(row.get("savings_clp") or 0.0)
    ratio = normal_price / max(current_price, 1.0)
    missing_zero = (ratio >= 8.5 and ratio <= 11.5)

    prod_url = row.get("url") or ""
    prod_id = row.get("product_id") or ""
    title = row.get("title") or "Producto"
    card_raw = row.get("card_price")
    best_p = float(card_raw) if card_raw is not None and 0 < float(card_raw) < current_price else current_price

    sniper_url = generate_direct_add_to_cart_url(store_id, prod_url, prod_id)
    is_watchlist = _match_watchlist_entries(title, best_price=best_p, entries=watchlist_entries)
    real_latency = global_store_health.get_store_latency(store_id)
    verif_level = row.get("verification_level") or "VERIFICADO"
    if verif_level == "COMPRABLE":
        # Registros antiguos marcados COMPRABLE solo por el patrón del enlace Sniper (sin validar)
        verif_level = "VERIFICADO"

    mkt_median = float(row["market_median_price"]) if row.get("market_median_price") is not None and float(row["market_median_price"]) > 0 else None
    mkt_cnt = int(row.get("market_stores_count") or 0)
    verdict_data: Dict[str, Any] = {
        "is_glitch": True,
        "severity": row.get("severity") or "MODERADO",
        "confidence_score": float(row.get("confidence_score") or 90.0),
        "discount_percentage": discount_pct,
        "absolute_savings_clp": savings_clp,
        "is_missing_zero": missing_zero,
        "is_fake_inflation": False,
        "verification_level": verif_level,
        "reason": row.get("reason") or f"Descuento de {discount_pct:.1f}%",
        "verified_drop": bool(row.get("verified_drop")) if "verified_drop" in row else bool(mkt_median and mkt_cnt >= 2),
        "evidence_source": row.get("evidence_source") or ("market" if mkt_median and mkt_cnt >= 2 else None),
        "evidence_label": row.get("evidence_label") or (f"Más barato que {mkt_cnt} tiendas" if mkt_median and mkt_cnt >= 2 else None),
    }
    for extra_key in ("baseline_30d", "baseline_90d", "min_90d", "history_days", "modified_z_score", "inflation_warning", "risk_tier_label"):
        if row.get(extra_key) is not None:
            verdict_data[extra_key] = row[extra_key]

    return {
        "alert_id": row.get("id") or f"ALT-{store_id.upper()}-{uuid.uuid4().hex[:6].upper()}",
        "created_at": row.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        "detected_at_exact": row.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        "origin": "SIMULACION" if "test" in prod_id.lower() or "sim" in prod_id.lower() or prod_id.startswith(("fal-", "rip-", "par-", "lid-", "mlc-", "pcf-")) else "EN_VIVO",
        "pipeline_latency_ms": real_latency,
        "verification_level": verif_level,
        "alert_url": prod_url,
        "add_to_cart_url": sniper_url,
        "is_watchlist_match": is_watchlist,
        "market_median_price": mkt_median,
        "market_discount_pct": float(row["market_discount_pct"]) if row.get("market_discount_pct") is not None else None,
        "market_stores_count": mkt_cnt,
        "market_match_method": row.get("market_match_method"),
        "market_matched_model": row.get("market_matched_model"),
        "upvotes": int(row.get("upvotes") or 0),
        "downvotes": int(row.get("downvotes") or 0),
        "telegram_sent": bool(row.get("telegram_sent") or False),
        "product": {
            "id": prod_id,
            "store_id": store_id,
            "store_name": store_name,
            "title": title,
            "brand": row.get("brand"),
            "seller": row.get("seller"),
            "category": shelf_category(title, store_id),
            "current_price": current_price,
            "normal_price": normal_price,
            "card_price": float(row["card_price"]) if row.get("card_price") is not None and float(row["card_price"]) > 0 else None,
            "url": prod_url,
            "add_to_cart_url": sniper_url,
            "image_url": row.get("image_url") or "",
            "in_stock": True,
        },
        "verdict": verdict_data,
    }


@app.get("/api/glitches")
async def get_glitches(
    store_id: Optional[str] = Query(None, description="Filtrar por ID de tienda (falabella, ripley, etc.)"),
    severity: Optional[str] = Query(None, description="Filtrar por severidad (CRITICO, ALTO, MODERADO)"),
    limit: int = Query(100, ge=1, le=500, description="Cantidad máxima de resultados"),
):
    """
    Retorna la lista de alertas de glitches registradas en la base de datos.
    Soporta filtros por tienda y severidad.
    """
    def _load() -> List[Dict[str, Any]]:
        raw_glitches = db.get_recent_glitches(limit=limit)
        wl_entries = db.get_watchlist_entries()
        formatted = [format_glitch_record(g, watchlist_entries=wl_entries) for g in raw_glitches]
        if store_id:
            formatted = [g for g in formatted if g["product"]["store_id"].lower() == store_id.lower()]
        if severity:
            sev_upper = severity.upper()
            formatted = [g for g in formatted if (g["verdict"]["severity"] or "").upper() == sev_upper]
        return formatted

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _load)


def format_commercial_deal_record(
    row: Dict[str, Any],
    watchlist_entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Convierte un registro de oferta comercial (40% - 64%) al formato anidado esperado."""
    store_id = row.get("store_id") or "retail"
    store_name = next((s["name"] for s in STORES if s["id"] == store_id), store_id.title())
    current_price = float(row.get("current_price") or 0.0)
    normal_price = float(row.get("normal_price") or 0.0)
    discount_pct = float(row.get("discount_pct") or 0.0)
    savings_clp = float(row.get("savings_clp") or 0.0)
    prod_url = row.get("url") or ""
    prod_id = row.get("product_id") or ""
    title = row.get("title") or "Producto en Oferta"
    card_raw = row.get("card_price")
    best_p = float(card_raw) if card_raw is not None and 0 < float(card_raw) < current_price else current_price

    sniper_url = generate_direct_add_to_cart_url(store_id, prod_url, prod_id)
    is_watchlist = _match_watchlist_entries(title, best_price=best_p, entries=watchlist_entries)

    verdict_data: Dict[str, Any] = {
        "is_glitch": False,
        "severity": "MODERADO",
        "confidence_score": 80.0,
        "discount_percentage": discount_pct,
        "absolute_savings_clp": savings_clp,
        "is_missing_zero": False,
        "is_fake_inflation": False,
        "verified_drop": bool(row.get("verified_drop")) if "verified_drop" in row else False,
        "evidence_source": row.get("evidence_source"),
        "evidence_label": row.get("evidence_label"),
        "reason": f"Descuento comercial destacado de {discount_pct:.1f}%",
    }
    for extra_key in ("baseline_30d", "baseline_90d", "min_90d", "history_days"):
        if row.get(extra_key) is not None:
            verdict_data[extra_key] = row[extra_key]

    return {
        "alert_id": f"DEAL-{store_id.upper()}-{int(hashlib.sha1(prod_id.encode()).hexdigest(), 16) % 100000000}",
        "created_at": row.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        "origin": "OFERTA_COMERCIAL",
        "alert_url": prod_url,
        "add_to_cart_url": sniper_url,
        "is_watchlist_match": is_watchlist,
        "upvotes": int(row.get("upvotes") or 0),
        "downvotes": int(row.get("downvotes") or 0),
        "product": {
            "id": prod_id,
            "store_id": store_id,
            "store_name": store_name,
            "title": title,
            "brand": row.get("brand"),
            "seller": row.get("seller"),
            "category": shelf_category(title, store_id),
            "current_price": current_price,
            "normal_price": normal_price,
            "card_price": float(row["card_price"]) if row.get("card_price") is not None else None,
            "url": prod_url,
            "add_to_cart_url": sniper_url,
            "image_url": row.get("image_url") or "",
            "in_stock": True,
        },
        "verdict": verdict_data,
    }


@app.get("/api/deals")
async def get_deals(
    min_discount: float = Query(40.0, ge=0.0, le=100.0, description="Descuento mínimo porcentual (ej: 40)"),
    max_discount: float = Query(65.0, ge=0.0, le=100.0, description="Descuento máximo porcentual (ej: 65)"),
    store_id: Optional[str] = Query(None, description="Filtrar por ID de tienda (falabella, ripley, etc.)"),
    limit: int = Query(100, ge=1, le=500, description="Cantidad máxima de resultados"),
):
    """
    Retorna ofertas comerciales moderadas (ej: 40% a 64% de descuento).
    Alimenta la segunda columna de ofertas del radar web.
    """
    if min_discount > max_discount:
        raise HTTPException(status_code=422, detail="min_discount no puede ser mayor que max_discount.")

    def _load() -> List[Dict[str, Any]]:
        raw_deals = db.get_commercial_deals(
            min_discount=min_discount,
            max_discount=max_discount,
            limit=limit,
            store_id=store_id,
            max_age_hours=24,
        )
        wl_entries = db.get_watchlist_entries()
        return [format_commercial_deal_record(d, watchlist_entries=wl_entries) for d in raw_deals]

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _load)


STORE_NAMES: Dict[str, str] = {s["id"]: s["name"] for s in STORES}


def _before_source(post: Dict[str, Any], product: Dict[str, Any], verdict: Dict[str, Any]) -> str:
    """De dónde sale el precio "antes" guardado: lo declara la "tienda", es el "habitual" o el de "otras_tiendas"."""
    before, b30 = float(product.get("normal_price") or 0), float(verdict.get("baseline_30d") or 0)
    source = str(verdict.get("evidence_source") or "")
    if b30 > 0 and abs(before - b30) <= b30 * 0.02:
        return "habitual"
    if post.get("kind") == "deal" and source in ("historial_30d", "mercado"):
        return "habitual" if source == "historial_30d" else "otras_tiendas"
    return "tienda"


def _real_discount(post: Dict[str, Any], product: Dict[str, Any], verdict: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Rebaja contra el precio habitual que vimos antes de publicar o, si lo que la respalda es el mercado, contra la
    otra tienda más barata (None sin ninguna de las dos). `source` dice cuál. `store_*` es lo que declara la tienda, solo si difiere: en las bajas contra historial el "antes" guardado ya es el habitual.
    """
    ref, best = post.get("real_reference"), float(post.get("best_price") or 0)
    source = "habitual"
    if post.get("backing") == "mercado" and post.get("backing_price"):   # el historial solo no la respalda
        ref, source = {"price": post["backing_price"], "days": 0}, "mercado"
    if not ref or best <= 0:
        return None
    price = float(ref["price"])
    store_before = float(product.get("normal_price") or 0)
    differs = (
        store_before > best and abs(store_before - price) > price * 0.02
        and _before_source(post, product, verdict) == "tienda"
    )
    return {
        "source": source,
        "reference": price,
        "days": ref["days"],
        "discount_pct": round(max(0.0, (price - best) / price * 100.0), 2),
        "savings_clp": max(0.0, price - best),
        "store_before": store_before if differs else None,
        "store_discount_pct": round((store_before - best) / store_before * 100.0, 2) if differs else None,
    }


def format_feed_post(
    post: Dict[str, Any],
    watchlist_entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Publicación del canal con el formato de tarjeta que espera app.js (precios y hora fijos)."""
    payload = dict(post["payload"])
    if post["kind"] == "deal":
        payload["timestamp"] = post["received_at"]
        card = format_commercial_deal_record(payload, watchlist_entries=watchlist_entries)
        # El voto se registra por producto: así el modificador de confianza por categoría aprende
        card["alert_id"] = post["product_id"]
    else:
        card = payload
        if watchlist_entries is not None:
            p = card.get("product") or {}
            title = str(p.get("title") or "")
            card["is_watchlist_match"] = _match_watchlist_entries(
                title, best_price=post.get("best_price"), entries=watchlist_entries
            )
    # Un solo nombre por tienda: cada scraper usa el suyo ("Líder" / "Líder Chile", "Paris" / "Paris.cl")
    product = card.get("product") or {}
    product["store_name"] = STORE_NAMES.get(product.get("store_id") or post["store_id"], product.get("store_name"))
    if not product.get("brand") and payload.get("brand"):
        product["brand"] = payload.get("brand")
    if not product.get("seller") and payload.get("seller"):
        product["seller"] = payload.get("seller")
    # Sanitizar enlaces de carro rotos heredados en Paris Marketplace (ej. pid=0 o pid=20)
    for target in (card, product):
        cart_u = str(target.get("add_to_cart_url") or "")
        if cart_u and re.search(r"paris\.cl/cart-add\?pid=\d{1,5}(?:&|$)", cart_u, re.IGNORECASE):
            target["add_to_cart_url"] = ""

    # El mismo rubro con que la base filtra: los rótulos de cada tienda son genéricos o se cruzan
    product["category"] = shelf_category(str(product.get("title") or ""), str(post["store_id"]))

    card["feed_id"] = post["id"]
    card["feed_kind"] = post["kind"]
    # Señales históricas: nivel de riesgo de anulación y cifra de precio inusual
    verdict = card.get("verdict") or {}
    if "verified_drop" not in verdict:
        mkt_cnt = int(card.get("market_stores_count") or 0)
        verdict["verified_drop"] = bool(
            (card.get("market_median_price") and mkt_cnt >= 2)
            or (verdict.get("baseline_30d") and post.get("best_price") and post["best_price"] < float(verdict["baseline_30d"]) * 0.70)
        )
    best_val = float(post.get("best_price") or 0)
    b30_val = float(verdict.get("baseline_30d") or 0)
    ev_src = str(verdict.get("evidence_source") or payload.get("evidence_source") or "")
    if ev_src == "carga_masiva" and _is_retail_price_point(int(round(best_val))) and not (b30_val > 0 and best_val < b30_val * 0.85):
        verdict["verified_drop"] = False
    if ev_src == "missing_zero_tech" and b30_val > 0 and best_val >= b30_val * 0.95:
        verdict["verified_drop"] = False
        verdict["is_missing_zero"] = False
    if not verdict.get("evidence_label") and card.get("market_median_price") and int(card.get("market_stores_count") or 0) >= 2:
        verdict["evidence_label"] = f"Más barato que {int(card['market_stores_count'])} tiendas"
    card["before_source"] = _before_source(post, product, verdict)
    card["real_discount"] = _real_discount(post, product, verdict)
    if card["real_discount"]:
        real = card["real_discount"]
        if real["source"] == "habitual":
            verdict["baseline_30d"] = real["reference"]
        verdict["verified_drop"] = real["discount_pct"] >= 8
        if real["reference"] < best_val * 5:
            verdict["is_missing_zero"] = False
        discount = real["discount_pct"]
    else:
        discount = verdict.get("discount_percentage", post.get("discount_pct"))
    card["verdict"] = verdict
    card["backing"] = (
        {"source": post["backing"], "price": post.get("backing_price"), "count": post.get("backing_count")}
        if post.get("backing") else None
    )
    card["group_key"] = line_key(str(post["store_id"]), str(product.get("title") or ""), product.get("brand"), post.get("shelf"))
    card["group_total"] = post.get("group_total")
    card["rank_score"] = post.get("rank_score")
    card["searched"] = bool(post.get("searched"))
    dropped_at = parse_utc(payload.get("dropped_at"))
    card["dropped_at"] = dropped_at.replace(tzinfo=timezone.utc).isoformat() if dropped_at else None
    card["previous_low"] = payload.get("previous_low")
    card["usual_price"] = (post.get("real_reference") or {}).get("price")
    card["was_error"] = bool(payload.get("was_error"))
    # Paris entrega el % de rebaja y no el precio anterior: el lector lo calcula (los precios reales terminan en 90)
    card["before_estimated"] = bool(
        post["store_id"] == "paris" and card["before_source"] == "tienda"
        and round(float(product.get("normal_price") or 0)) % 100 != 90
    )
    card["risk_tier"] = risk_tier(discount)
    card["odd_price"] = is_odd_price(post.get("best_price"), post.get("store_id"))
    card["status"] = post.get("status") or "active"
    card["expired_reason"] = post.get("expired_reason")
    card["status_changed_at"] = post.get("status_changed_at")
    card["price_now"] = post.get("price_now")
    card["created_at"] = post["received_at"]
    card["received_at"] = post["received_at"]
    if post["kind"] == "deal":
        seen_at, source = payload.get("price_seen_at"), payload.get("source")
    else:
        seen_at, source = product.get("timestamp"), product.get("source")
    card["price_lag_label"] = price_lag_label(seen_at, post["received_at"], source)
    return card


WATCHLIST_SCAN_LIMIT = 10000   # publicaciones entre las que se buscan las vigiladas


@app.get("/api/feed")
async def get_feed(
    after_id: int = Query(0, ge=0, le=2**62, description="Solo publicaciones con id mayor a este (para traer únicamente lo nuevo)"),
    before_id: int = Query(0, ge=0, le=2**62, description="Solo publicaciones con id menor a este (paginación hacia atrás)"),
    limit: int = Query(300, ge=1, le=1000, description="Cantidad máxima de publicaciones"),
    min_discount: float = Query(0, ge=0, le=100, description="Descuento mínimo (%)"),
    kind: Optional[str] = Query(None, pattern="^(glitch|deal)$", description="Solo errores de precio u ofertas"),
    stores: Optional[str] = Query(None, max_length=2000, description="Tiendas separadas por coma"),
    verified_only: bool = Query(False, description="Solo ofertas con respaldo real verificado"),
    active_only: bool = Query(False, description="Solo publicaciones vigentes"),
    max_price: float = Query(0, ge=0, description="Precio máximo (0 = sin tope)"),
    watchlist: bool = Query(False, description="Solo lo que calza con la watchlist"),
    category: Optional[str] = Query(None, max_length=60, description="Categoría del radar"),
    balanced: bool = Query(False, description="Reparte el límite entre las tiendas en vez de traer solo lo más nuevo"),
    order: str = Query("recent", pattern="^(recent|best)$", description="best: las mejores ofertas primero (core/home_rank.py)"),
    group: str = Query("", max_length=200, description="Con order=best, solo las de esta línea de productos (`group_key`)"),
):
    """
    Canal de ofertas: cada oferta se publica una sola vez, con su precio y hora de recepción.
    De la más reciente a la más antigua o, con `order=best`, de mejor a peor (`rank_score`). Los filtros traen también
    publicaciones antiguas.
    """
    store_list = [s.strip().lower() for s in (stores or "").split(",") if s.strip()][:50]

    filters = dict(
        min_discount=min_discount, kind=kind, stores=store_list, verified_only=verified_only, active_only=active_only,
        max_price=max_price, category=category,
    )

    def _load() -> List[Dict[str, Any]]:
        if order == "best" and not (after_id or before_id):
            posts = home_ranker.top(WATCHLIST_SCAN_LIMIT if watchlist else limit, group=group, **filters)
        else:
            posts = home_ranker.add_scores(db.get_feed(
                after_id=after_id,
                limit=WATCHLIST_SCAN_LIMIT if watchlist else limit,
                before_id=before_id,
                diversify_initial=(after_id == 0 and before_id == 0 and not kind and not store_list),
                balanced=balanced and not watchlist,
                **filters,
            ))
        wl_entries = db.get_watchlist_entries()
        if watchlist:
            posts = [p for p in posts if _match_watchlist_entries(
                str((p["payload"].get("product") or p["payload"]).get("title") or ""), p["best_price"], wl_entries)][:limit]
        db.attach_real_references(posts)
        return _attach_feedback_votes([format_feed_post(p, watchlist_entries=wl_entries) for p in posts])

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _load)


def _third_party_seller(row: Dict[str, Any]) -> Optional[str]:
    """Vendedor externo de un producto (None si lo vende la propia tienda o no se sabe)."""
    seller = str(row.get("seller") or "").strip()
    own = {"falabella", "sodimac", "tottus"} if row["store_id"] in ("falabella", "sodimac") else {
        str(row["store_id"]).lower(), str(STORE_NAMES.get(row["store_id"]) or "").lower()}
    return seller if seller and seller.lower() not in own else None


def _checked_story(row: Dict[str, Any]) -> Dict[str, Any]:
    """Lo que nuestro historial dice de un precio, listo para la página."""
    story = row["story"]
    return {
        "story": story["kind"], "since": story["since"].replace(tzinfo=timezone.utc).isoformat(), "days": story["days"],
        "usual": story["usual"], "drop_pct": story["drop_pct"],
    }


def format_store_offer(row: Dict[str, Any], watchlist_entries: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Producto que la tienda anuncia rebajado, con el formato de tarjeta del canal y `store_offer` con lo comprobado."""
    checked = _checked_story(row)
    card = format_feed_post({
        "id": -int(row["row_id"]),   # negativo: no es una publicación del canal
        "kind": "deal", "product_id": row["product_id"], "store_id": row["store_id"], "best_price": row["best_price"],
        "discount_pct": row["discount_pct"], "received_at": checked["since"], "payload": row, "real_reference": None,
    }, watchlist_entries=watchlist_entries)
    card["price_lag_label"] = None
    card["store_offer"] = {
        "discount_pct": round(float(row["discount_pct"]), 1),
        **checked, "seller": _third_party_seller(row),
        "seen_at": parse_utc(row["timestamp"]).replace(tzinfo=timezone.utc).isoformat(),
    }
    return card


@app.get("/api/store-offers")
async def get_store_offers(
    min_discount: float = Query(50, ge=30, le=100, description="Descuento mínimo que anuncia la tienda (%)"),
    stores: Optional[str] = Query(None, max_length=2000, description="Tiendas separadas por coma"),
    max_price: float = Query(0, ge=0, description="Precio máximo (0 = sin tope)"),
    limit: int = Query(1000, ge=1, le=1000, description="Cantidad máxima de productos"),
):
    """
    Todo lo que las tiendas anuncian ahora con ese descuento, y si nuestro historial lo confirma
    (`store_offer.story`: real, new o flat). `by_store` cuenta también lo que no cupo en `limit`.
    """
    store_list = [s.strip().lower() for s in (stores or "").split(",") if s.strip()][:50]

    def _load() -> Dict[str, Any]:
        found = db.get_store_offers(min_discount, stores=store_list, max_price=max_price, limit=limit)
        wl_entries = db.get_watchlist_entries()
        cards = [format_store_offer(r, watchlist_entries=wl_entries) for r in found["offers"]]
        return {"offers": _attach_feedback_votes(cards), "by_store": found["by_store"]}

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _load)


@app.get("/api/feed/counts")
async def get_feed_counts(
    kind: Optional[str] = Query(None, pattern="^(glitch|deal)$"),
    verified_only: bool = Query(False),
    active_only: bool = Query(False),
):
    """Cuántas publicaciones hay en cada tienda y categoría, aunque la página solo haya cargado una parte."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, lambda: db.get_feed_counts(kind=kind, verified_only=verified_only, active_only=active_only))


@app.get("/api/feed/status")
async def get_feed_status(
    since: Optional[str] = Query(None, max_length=40, description="ISO: solo cambios de vigencia posteriores"),
):
    """
    Cambios de vigencia de las publicaciones (expirada / vigente otra vez), para actualizar las
    tarjetas ya mostradas sin volver a descargar ni dibujar el canal. Usa `now` como próximo `since`.
    """
    loop = asyncio.get_running_loop()
    rows = await loop.run_in_executor(None, db.get_feed_status_changes, since)
    return {
        "now": datetime.now(timezone.utc).isoformat(),
        "changes": [
            {
                "feed_id": c["id"],
                "status": c["status"],
                "expired_reason": c["expired_reason"],
                "status_changed_at": c["status_changed_at"],
                "price_now": c["price_now"],
            }
            for c in rows
        ],
    }


def _local_search_result(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    out["store_name"] = STORE_NAMES.get(row["store_id"]) or DIRECT_STORE_NAMES.get(row["store_id"], row["store_id"])
    out["source"] = "radar"
    out.update(_checked_story(row), seller=_third_party_seller(row))
    out["seen_at"] = parse_utc(row["last_updated"]).replace(tzinfo=timezone.utc).isoformat()
    return out


@app.get("/api/search")
async def search_catalog(
    q: str = Query(..., min_length=2, max_length=60, description="Texto a buscar en los títulos"),
    only_discounted: bool = Query(False, description="Solo productos con descuento"),
    sort: str = Query("deal", pattern="^(deal|price)$", description="deal: mejor rebaja primero; price: más barato primero"),
    limit: int = Query(200, ge=1, le=500),
):
    """
    Búsqueda instantánea en todo el catálogo que el radar ya leyó (no solo en las ofertas publicadas). El producto va
    antes que sus accesorios (`relevance`), y `story` dice si nuestro historial confirma la rebaja.
    """
    loop = asyncio.get_running_loop()
    rows = await loop.run_in_executor(
        None, lambda: db.search_products(q, limit=limit, only_discounted=only_discounted, sort=sort))
    return {"query": q, "count": len(rows), "results": [_local_search_result(r) for r in rows]}


class LiveSearchRequest(BaseModel):
    q: str = Field(..., min_length=2, max_length=60)


@app.get("/api/searches")
async def get_recent_searches():
    """Lo que se ha buscado hace poco, y las mejores rebajas de hoy para eso (comprobadas o por confirmar: `story`)."""
    def _load() -> Dict[str, Any]:
        return {
            "queries": interests.recent(),
            "offers": [{**_local_search_result(r), "asked": r["asked"]} for r in interests.offers()],
        }

    return await asyncio.get_running_loop().run_in_executor(None, _load)


@app.post("/api/searches", dependencies=[Depends(verify_same_origin)])
async def remember_search(req: LiveSearchRequest):
    """Recuerda una búsqueda para que la portada muestre primero lo que calza."""
    saved = await asyncio.get_running_loop().run_in_executor(None, interests.remember, req.q)
    return {"saved": saved}


@app.delete("/api/searches", dependencies=[Depends(verify_same_origin)])
async def forget_search(q: str = Query(..., min_length=2, max_length=60)):
    await asyncio.get_running_loop().run_in_executor(None, interests.forget, q)
    return {"queries": interests.recent()}


@app.post("/api/search/live", dependencies=[Depends(verify_same_origin)])
async def start_live_search(req: LiveSearchRequest):
    """Busca en vivo en el buscador propio de cada tienda compatible. Responde con el trabajo para seguir su avance."""
    await asyncio.get_running_loop().run_in_executor(None, interests.remember, req.q)
    try:
        job = live_search.start(req.q)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if job is None:
        raise HTTPException(status_code=429, detail="Hay otras búsquedas en vivo en curso. Intenta en unos segundos.")
    return job


@app.get("/api/search/live/pending", dependencies=[Depends(verify_admin_key)])
async def get_pending_live_searches():
    """Búsquedas en vivo recientes para que el recolector residencial aporte sus tiendas."""
    if not API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Configura API_AUTH_KEY en este servidor.")
    return {"jobs": live_search.pending_jobs()}


@app.get("/api/search/live/{job_id}")
async def get_live_search(job_id: str):
    job = live_search.snapshot(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Búsqueda no encontrada o expirada.")
    return job


def _best_card(
    post: Dict[str, Any],
    rank: int,
    watchlist_entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    card = format_feed_post(post, watchlist_entries=watchlist_entries)
    card["best_rank"] = rank
    card["best_score"] = post.get("best_score")
    card["best_reasons"] = post.get("best_reasons") or []
    return card


@app.get("/api/best")
async def get_best(
    days: float = Query(7, gt=0, le=90, description="Período a revisar (días hacia atrás)"),
    limit: int = Query(20, ge=1, le=100),
    per_store: int = Query(3, ge=1, le=20, description="Máximo de publicaciones por tienda"),
    active: bool = Query(False, description="Solo las que siguen vigentes"),
):
    """Las mejores ofertas del período según el curador (descuento, ahorro, evidencia, historial, votos)."""
    def _load() -> List[Dict[str, Any]]:
        posts = best_deals.rank(days=days, limit=limit, per_store=per_store, only_active=active)
        wl_entries = db.get_watchlist_entries()
        cards = [_best_card(p, i + 1, watchlist_entries=wl_entries) for i, p in enumerate(posts)]
        return _attach_feedback_votes(cards)

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _load)


@app.get("/api/best/history")
async def get_best_history(
    days: int = Query(14, ge=1, le=120),
    per_day: int = Query(5, ge=1, le=20),
):
    """El top que el curador guardó cada día (las mejores ofertas pasadas, aunque ya hayan expirado)."""
    def _load() -> List[Dict[str, Any]]:
        rows = best_deals.history(days=days, per_day=per_day)
        wl_entries = db.get_watchlist_entries()
        all_cards: List[Dict[str, Any]] = []
        result = []
        for r in rows:
            db.attach_real_references(r["posts"])
            day_cards = [_best_card(p, i + 1, watchlist_entries=wl_entries) for i, p in enumerate(r["posts"])]
            all_cards.extend(day_cards)
            result.append({"day": r["day"], "posts": day_cards})
        _attach_feedback_votes(all_cards)
        return result

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _load)


@app.get("/api/products/{product_id}/history")
async def get_product_price_history(
    product_id: str,
    days: int = Query(90, ge=1, le=365, description="Días de historial a resumir"),
):
    """Resumen estadístico y serie temporal de precios de un producto para gráficos 30d/90d."""
    def _load() -> Optional[Dict[str, Any]]:
        product = db.get_product(product_id)
        summary = db.get_price_history_summary(product_id, days=days)
        if not product and not summary.get("points"):
            return None
        return {
            "product_id": product_id,
            "product": product,
            "days": days,
            **summary,
        }

    loop = asyncio.get_running_loop()
    payload = await loop.run_in_executor(None, _load)
    if payload is None:
        raise HTTPException(status_code=404, detail="Producto o historial no encontrado.")
    return payload


class IngestRequest(BaseModel):
    store_id: str = Field(..., min_length=1, max_length=64)
    products: List[ProductItem]
    latency_ms: Optional[float] = Field(None, ge=0.0, le=600000.0)


class SocialIngestRequest(BaseModel):
    deals: List[Dict[str, Any]] = Field(default_factory=list)


@app.post("/api/ingest", dependencies=[Depends(verify_admin_key)])
async def ingest_products(req: IngestRequest):
    """
    Recibe la lectura de una tienda hecha por otro radar (el PC de la casa lee las tiendas que
    bloquean al servidor) y la procesa como una lectura propia: historial, detección y canal.
    Exige API_AUTH_KEY: sin clave configurada nadie puede inyectar productos.
    """
    if not API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Configura API_AUTH_KEY en este servidor para recibir lecturas.")
    if len(req.products) > INGEST_MAX_PRODUCTS:
        raise HTTPException(status_code=413, detail=f"Máximo {INGEST_MAX_PRODUCTS} productos por lectura.")
    store_id = req.store_id.lower()
    products = [p for p in req.products if p.store_id.lower() == store_id]
    loop = asyncio.get_running_loop()
    try:
        # Menos que el tiempo de espera del reenvío (45 s): así recibe el 503 y conserva la lectura
        alerts, fresh = await loop.run_in_executor(
            None, lambda: pipeline.process_store_products(store_id, products, lock_timeout=30.0, raise_if_busy=True)
        )
    except PipelineBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if products:
        global_store_health.record_scan(
            store_id=store_id,
            store_name=STORE_NAMES.get(store_id) or DIRECT_STORE_NAMES.get(store_id, store_id.title()),
            latency_ms=float(req.latency_ms) if req.latency_ms is not None else 0.0,
            items_count=len(products),
            error=False,
        )
    return {"status": "ok", "store_id": store_id, "received": len(products), "fresh": fresh, "alerts": len(alerts)}


@app.get("/api/recheck", dependencies=[Depends(verify_admin_key)])
async def get_rechecks(stores: str = Query(..., max_length=2000, description="Tiendas separadas por coma")):
    """
    Ofertas publicadas que el recolector debe releer en su ficha: las de tiendas que este servidor no puede leer y que
    ninguna lectura ha visto en horas. Las devuelve por /api/ingest, como cualquier lectura.
    """
    store_list = [s.strip().lower() for s in stores.split(",") if s.strip()][:50]
    loop = asyncio.get_running_loop()
    return {"offers": await loop.run_in_executor(None, pipeline.next_rechecks, store_list)}


@app.post("/api/search/live/{job_id}/ingest", dependencies=[Depends(verify_admin_key)])
async def ingest_live_search_results(job_id: str, req: IngestRequest):
    """Recibe resultados de búsqueda en vivo desde el recolector residencial."""
    if not API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Configura API_AUTH_KEY en este servidor para recibir lecturas.")
    if len(req.products) > INGEST_MAX_PRODUCTS:
        raise HTTPException(status_code=413, detail=f"Máximo {INGEST_MAX_PRODUCTS} productos por lectura.")
    store_id = req.store_id.lower()
    products = [p for p in req.products if p.store_id.lower() == store_id]
    loop = asyncio.get_running_loop()
    added = await loop.run_in_executor(None, live_search.ingest_external_results, job_id, store_id, products)
    return {"status": "ok", "job_id": job_id, "store_id": store_id, "added": added}


@app.get("/api/readers")
async def get_readers():
    """Ritmo actual de cada lector por tienda (carril rápido y recorrido)."""
    if CONTINUOUS_READER is None:
        return {"active": False, "lanes": []}
    lanes = CONTINUOUS_READER.scheduler.snapshot()
    for lane in lanes:
        lane["store_name"] = DIRECT_STORE_NAMES.get(lane["store_id"], lane["store_id"])
    return {"active": True, "speed": CONTINUOUS_READER.scheduler.speed, "lanes": lanes}


@app.get("/api/benchmark/social")
async def get_social_benchmark(limit: int = Query(50, ge=1, le=200)):
    """Latencia y cobertura de GlitchHunter frente a Descuentos Rata y Odum."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: db.get_social_benchmark_summary(limit=limit))


@app.post("/api/benchmark/social/ingest", dependencies=[Depends(verify_admin_key)])
async def ingest_social_benchmark(req: SocialIngestRequest):
    """Recibe ofertas capturadas desde canales sociales por el recolector residencial."""
    if not API_AUTH_KEY:
        raise HTTPException(status_code=403, detail="Configura API_AUTH_KEY en este servidor.")
    from glitchhunter_ai.scrapers.social_radar import SocialChannelRadar

    deals = req.deals[:200]
    loop = asyncio.get_running_loop()

    def _run() -> Dict[str, int]:
        with pipeline._scan_lock:
            return SocialChannelRadar().ingest_social_deals(pipeline, deals)

    stats = await loop.run_in_executor(None, _run)
    return {"status": "ok", **stats}


@app.post("/api/scan", dependencies=[Depends(verify_admin_key)])
async def trigger_scan(
    use_live: bool = USE_LIVE_SCRAPING,
    watchlist_only: bool = False,
):
    """
    Dispara un ciclo de escaneo inmediato descargado en un hilo de trabajo (run_in_executor)
    para evitar bloquear el event loop principal del servidor web.
    Soporta modo general con rotación de catálogo o escaneo prioritario de watchlist.
    Protegido contra concurrencia con cerrojo atómico (Hallazgo F de Auditoría 4).
    """
    if pipeline.is_scanning:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "status": "busy",
                "message": "Un ciclo de escaneo ya se encuentra en ejecución. Por favor espera a que finalice.",
                "running": True,
            },
        )

    logger.info(f"⚡ Escaneo manual solicitado vía API (use_live={use_live}, watchlist_only={watchlist_only})")
    loop = asyncio.get_running_loop()
    # Cada nuevo glitch ya se difunde por WebSocket vía pipeline.on_glitch_callback
    if watchlist_only:
        detected = await loop.run_in_executor(None, pipeline.run_watchlist_scan, use_live)
    else:
        detected = await loop.run_in_executor(None, pipeline.run_scan, use_live)

    return {
        "status": "success",
        "scanned_stores": len(pipeline.scrapers),
        "detected_glitches_count": len(detected),
        "new_glitches": [a.model_dump(mode="json") for a in detected],
    }


@app.post("/api/test-glitch", dependencies=[Depends(verify_admin_key)])
async def inject_test_glitch():
    """
    Inyecta un glitch de prueba representativo para verificar en vivo
    la animación de radar, el sonido chiptune y el broadcast WebSocket.
    Aislado estrictamente de notificaciones push externas (send_notifications=False).
    """
    if not ALLOW_TEST_GLITCH:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="La inyección de glitches de prueba está deshabilitada en este entorno.",
        )
    sample_catalog = [
        {
            "store_id": "falabella",
            "store_name": "Falabella Chile",
            "title": "Smart TV Samsung OLED 65\" 4K UHD QN65S90C + Barra Sonido",
            "category": "televisores",
            "normal_price": 999990.0,
            "current_price": 99990.0,
            "card_price": 89990.0,
            "image_url": "https://images.falabella.com/valid-tv.jpg",
            "url": "https://www.falabella.com/falabella-cl/product/16912389/Smart-TV-Samsung-OLED-65-4K/16912389",
        },
        {
            "store_id": "pcfactory",
            "store_name": "PC Factory",
            "title": "Tarjeta de Video NVIDIA GeForce RTX 4080 Super Gaming 16GB",
            "category": "computacion",
            "normal_price": 1199990.0,
            "current_price": 119990.0,
            "card_price": 109990.0,
            "image_url": "https://www.pcfactory.cl/public/foto/rtx4080s.jpg",
            "url": "https://www.pcfactory.cl/producto/48912-nvidia-rtx4080super",
        },
        {
            "store_id": "ripley",
            "store_name": "Ripley Chile",
            "title": "Apple iPad Air M2 11\" Wi-Fi 128GB Gris Espacial (2024)",
            "category": "tecnologia",
            "normal_price": 749990.0,
            "current_price": 74990.0,
            "card_price": 69990.0,
            "image_url": "https://simple.ripley.cl/ipad-air-m2.jpg",
            "url": "https://simple.ripley.cl/apple-ipad-air-m2-11-wifi-128gb-2000398412841p",
        },
    ]

    choice = random.choice(sample_catalog)
    uid = uuid.uuid4().hex[:6].upper()
    product = ProductItem(
        id=f"test-{choice['store_id']}-{uid.lower()}",
        store_id=choice["store_id"],
        store_name=choice["store_name"],
        title=f"{choice['title']} (Simulación {uid})",
        category=choice["category"],
        normal_price=choice["normal_price"],
        current_price=choice["current_price"],
        card_price=choice.get("card_price"),
        image_url=choice["image_url"],
        url=choice["url"],
        in_stock=True,
    )

    # El broadcast WebSocket lo realiza pipeline.on_glitch_callback
    loop = asyncio.get_running_loop()
    alert = await loop.run_in_executor(None, lambda: pipeline.process_product(product, send_notifications=False))
    if alert:
        return alert.model_dump(mode="json")

    return {"status": "error", "message": "No se pudo generar glitch de prueba"}


@app.get("/api/stats")
async def get_stats():
    """Retorna métricas acumuladas del sistema: productos, glitches y ahorro total en CLP."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, db.get_stats)


@app.get("/api/status")
async def get_status():
    """Retorna el estado de salud operativa del sistema y la lista de retailers activos."""
    return {
        "status": "online",
        "name": "GlitchHunter AI Radar",
        "version": "1.0.0",
        "stores_monitored": len(STORES),
        "stores": STORES,
        "websocket_active_clients": len(manager.active_connections),
        "auto_scan_enabled": AUTO_SCAN_ENABLED,
        "scan_interval_seconds": SCAN_INTERVAL_SECONDS,
        "scan_interval_minutes": round(SCAN_INTERVAL_SECONDS / 60, 1),
        "direct_scan_interval_seconds": current_direct_interval(),
        "event_mode": active_event(EVENT_WINDOW_LIST, EVENT_MODE),
        "event_windows": [
            {"name": w.name, "start": w.start.isoformat(), "end": w.end.isoformat()} for w in EVENT_WINDOW_LIST
        ],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/store-health")
async def get_store_health():
    """Matriz de salud, latencia y tiempos de respuesta de cada tienda, y cuáles llevan más de un día sin lectura."""
    loop = asyncio.get_running_loop()
    return {"stores": global_store_health.get_matrix(), "unread": await loop.run_in_executor(None, unread_stores)}


UNREAD_AFTER_HOURS = 24.0
_UNREAD_CACHE: Dict[str, Any] = {"at": 0.0, "stores": []}


def unread_stores() -> List[Dict[str, Any]]:
    """Tiendas del radar sin ninguna lectura en el último día (la tienda la rechaza o no entrega productos)."""
    if time.monotonic() - _UNREAD_CACHE["at"] > 300 or not _UNREAD_CACHE["at"]:
        last = db.last_read_by_store()
        limit = datetime.now(timezone.utc) - timedelta(hours=UNREAD_AFTER_HOURS)
        stores = []
        for store_id, name in DIRECT_STORE_NAMES.items():
            seen = parse_utc(last[store_id]).replace(tzinfo=timezone.utc) if last.get(store_id) else None
            if store_id in DIRECT_STORES and (seen is None or seen < limit):
                stores.append({"store_id": store_id, "store_name": name, "last_read_at": seen.isoformat() if seen else None})
        _UNREAD_CACHE.update(at=time.monotonic(), stores=sorted(stores, key=lambda s: s["store_name"].lower()))
    return _UNREAD_CACHE["stores"]


class DealFeedbackRequest(BaseModel):
    vote: str = Field(..., description="Voto: 'up' (oferta real) o 'down' (falso positivo)")
    reason: Optional[str] = Field(None, max_length=500, description="Motivo opcional del voto")


@app.post("/api/deals/{deal_id}/feedback", dependencies=[Depends(verify_same_origin)])
async def submit_deal_feedback(deal_id: str, payload: DealFeedbackRequest):
    """
    Registra el voto de la comunidad sobre un glitch u oferta comercial.
    No requiere clave administrativa (permite recopilar feedback libre de los usuarios).
    """
    loop = asyncio.get_running_loop()
    exists = await loop.run_in_executor(None, db.offer_exists, deal_id)
    if not exists:
        raise HTTPException(status_code=404, detail="Oferta no encontrada.")
    try:
        res = await loop.run_in_executor(
            None,
            lambda: db.record_deal_feedback(
                deal_id=deal_id,
                vote=payload.vote,
                reason=payload.reason,
            ),
        )
        return {
            "status": "success",
            "deal_id": res["deal_id"],
            "vote": res["vote"],
            "upvotes": res["upvotes"],
            "downvotes": res["downvotes"],
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as exc:
        logger.error(f"Error al registrar feedback para deal {deal_id}: {exc}")
        raise HTTPException(status_code=500, detail="Error interno al registrar feedback")


@app.get("/api/feedback/stats")
async def get_feedback_statistics():
    """
    Retorna métricas globales de satisfacción y precisión del radar según feedback de usuarios.
    """
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, db.get_feedback_stats)
    except Exception as exc:
        logger.error(f"Error al obtener estadísticas de feedback: {exc}")
        raise HTTPException(status_code=500, detail="Error interno al obtener estadísticas de feedback")


class WatchlistRequest(BaseModel):
    keyword: str
    max_price: Optional[float] = Field(None, gt=0, description="Precio máximo opcional en CLP")

    @field_validator("keyword")
    @classmethod
    def _valid_keyword(cls, v: str) -> str:
        v = " ".join(str(v).split())
        if not 2 <= len(v) <= 60:
            raise ValueError("La palabra clave debe tener entre 2 y 60 caracteres.")
        return v


def _watchlist_response(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    entries = db.get_watchlist_entries()
    out: Dict[str, Any] = {
        "keywords": [e["keyword"] for e in entries],
        "entries": [{**e, "pattern": watch_pattern(e["keyword"])} for e in entries],
        "scan_keywords": db.get_scan_keywords(),   # lo que busca en las tiendas el recolector del Mac
    }
    if extra:
        out.update(extra)
    return out


@app.get("/api/watchlist")
async def get_watchlist():
    """Retorna las palabras clave prioritarias configuradas en la watchlist."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _watchlist_response)


@app.post("/api/watchlist", dependencies=[Depends(verify_admin_key)])
async def add_watchlist(payload: WatchlistRequest):
    """Agrega una nueva palabra clave a la watchlist del usuario (con precio máximo opcional)."""
    def _op() -> Dict[str, Any]:
        success = db.add_watchlist_keyword(payload.keyword, max_price=payload.max_price)
        return _watchlist_response({"success": success})

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _op)


@app.delete("/api/watchlist", dependencies=[Depends(verify_admin_key)])
async def delete_watchlist_by_query(keyword: str = Query(..., min_length=1, max_length=200)):
    """Elimina una palabra clave (por query param: admite '/' y otros caracteres especiales)."""
    def _op() -> Dict[str, Any]:
        removed = db.remove_watchlist_keyword(keyword)
        return _watchlist_response({"success": removed})

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _op)


@app.delete("/api/watchlist/{keyword:path}", dependencies=[Depends(verify_admin_key)])
async def delete_watchlist(keyword: str):
    """Elimina una palabra clave de la watchlist."""
    def _op() -> Dict[str, Any]:
        removed = db.remove_watchlist_keyword(keyword)
        return _watchlist_response({"success": removed})

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _op)


@app.post("/api/watchlist/scan", dependencies=[Depends(verify_admin_key)])
async def scan_watchlist_endpoint():
    """Ejecuta un escaneo bajo demanda exclusivo de las palabras clave de la watchlist."""
    if not pipeline:
        raise HTTPException(status_code=503, detail="Pipeline no inicializado")
    loop = asyncio.get_running_loop()
    glitches = await loop.run_in_executor(
        None,
        lambda: pipeline.run_watchlist_scan(use_live=USE_LIVE_SCRAPING),
    )
    return {
        "status": "success",
        "scanned_keywords": db.get_watchlist_keywords(),
        "glitches_found": len(glitches),
        "glitches": [g.model_dump(mode="json") for g in glitches],
    }


@app.get("/api/catalog/rotation")
async def get_catalog_rotation():
    """Retorna el estado de la rotación Round-Robin de categorías y ordenamiento prioritario."""
    if not pipeline or not pipeline.catalog_rotator:
        return {"status": "inactive"}
    return pipeline.catalog_rotator.get_status()


def start_server(host: str = WEB_HOST, port: int = WEB_PORT):
    """Función de entrada para arrancar el servidor con Uvicorn."""
    logger.info(f"🌐 Iniciando servidor GlitchHunter en http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    start_server()
