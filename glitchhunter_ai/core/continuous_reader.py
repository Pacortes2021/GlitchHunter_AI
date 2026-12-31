"""
Lectores continuos por tienda.

Reemplaza el "escaneo directo" por ciclos (todas las tiendas juntas y luego una pausa) por lectores
independientes: cada tienda se lee cuando le toca según su propio ritmo (core/scheduler.py), en un
grupo de hilos compartido. Una tienda lenta ya no atrasa a las demás, y lo que trae una lectura se
procesa apenas llega.
"""

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Callable, List, Optional, Tuple

from glitchhunter_ai.core.scheduler import DEEP, HOT, StoreScheduler, build_scheduler, parse_interval_overrides
from glitchhunter_ai.core.store_health import global_store_health
from glitchhunter_ai.scrapers.direct_reader import (
    BIG_STORE_HOT_SECTIONS,
    CATALOG_STORES,
    DIRECT_STORES,
    HOT_LANE_STORES,
    NO_PRODUCT_PAGE_STORES,
    SHOPIFY_STORES,
    STORE_NAMES,
)

logger = logging.getLogger("GlitchHunter.Readers")

SHOPIFY_KEY = "shopify"
SHOPIFY_LANE = "turno"
PROGRESS_STATE = "reader_progress"   # por dónde va cada recorrido (tabla radar_state)
RECHECK_KEY = "vigencia"
RECHECK_LANE = "turno"
RECHECK_SECONDS = 60.0        # cada cuánto se releen ofertas publicadas que ninguna lectura ha visto hace horas
RECHECK_QUEUE_FULL = 5        # fichas en espera por tienda antes de pedir más
_PARIS_ID_RE = re.compile(r"^paris-(mk[a-z0-9]{6,}|\d{5,})$")
SHOPIFY_POLL_SECONDS = 10.0   # fetch_shopify_next respeta su propio espaciado global
WATCHLIST_BATCH_SIZE = 8      # máximo de palabras de búsqueda por turno en grandes tiendas


class ContinuousReader:
    def __init__(
        self,
        pipeline: Any,
        workers: int,
        hot_interval: float,
        deep_interval: float,
        deep_min: float,
        deep_max: float,
        store_intervals: str = "",
        publish_every: float = 20.0,
        categories: Optional[List[str]] = None,
        catalog_pages: int = 10,
        speed_fn: Optional[Callable[[], float]] = None,
        on_published: Optional[Callable[[int], Any]] = None,
        store_filter: Optional[Callable[[str], bool]] = None,
        watchlist_provider: Optional[Callable[[], List[str]]] = None,
        recheck_provider: Optional[Callable[[List[str]], List[Dict[str, Any]]]] = None,
    ):
        self.pipeline = pipeline
        self.reader = pipeline.direct_reader
        self.categories = categories or []
        self.catalog_pages = catalog_pages
        self.speed_fn = speed_fn or (lambda: 1.0)
        self.on_published = on_published
        self.publish_every = publish_every
        self._watchlist_provider = watchlist_provider
        # Reparto entre radares (RADAR_ONLY_STORES / RADAR_SKIP_STORES): este radar solo lee las suyas
        # (de RADAR_HOT_ONLY_STORES, solo el carril rápido)
        hot_filter = store_filter
        if store_filter is None:
            from glitchhunter_ai.config import hot_lane_enabled as hot_filter, store_enabled as store_filter
        enabled = [s for s in DIRECT_STORES if store_filter(s)]
        self.stores = enabled
        hot_stores = [s for s in HOT_LANE_STORES if s in DIRECT_STORES and hot_filter(s)]
        deep_stores = [s for s in enabled if s not in SHOPIFY_STORES]
        shops = [s for s in SHOPIFY_STORES if s in enabled]
        self.reader.shopify_stores = shops
        if shops:
            # Cada arranque parte en otra tienda: empezando siempre por la primera, las últimas no alcanzan su turno
            self.reader.start_shopify_at(int(time.time() // 3600) % len(shops))
        self.scheduler: StoreScheduler = build_scheduler(
            hot_stores, deep_stores, hot_interval, deep_interval, deep_min, deep_max,
            overrides=parse_interval_overrides(store_intervals),
        )
        if shops:
            self.scheduler.add(SHOPIFY_KEY, SHOPIFY_LANE, SHOPIFY_POLL_SECONDS)
        # Ofertas por releer: las propias o, en el recolector, las que pide el servidor (recheck_provider)
        self._recheck_provider = recheck_provider
        self._recheck_stores = [
            s for s in dict.fromkeys(enabled + [s for s in hot_stores if s == "paris"]) if s not in SHOPIFY_STORES
            and s not in NO_PRODUCT_PAGE_STORES]
        if self._recheck_stores and (recheck_provider or hasattr(pipeline, "next_rechecks")):
            self.scheduler.add(RECHECK_KEY, RECHECK_LANE, RECHECK_SECONDS)
        self.pool = ThreadPoolExecutor(max_workers=max(2, workers), thread_name_prefix="lector")
        if hasattr(pipeline, "note_lap"):
            self.reader.lap_listener = pipeline.note_lap
        self._restore_progress()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._stats_lock = threading.Lock()
        self._kw_lock = threading.Lock()
        self._kw_cursor: Dict[str, int] = {}
        self._minute = {"reads": 0, "products": 0, "fresh": 0, "alerts": 0}

    # --- avance de los recorridos --------------------------------------------------
    def _restore_progress(self) -> None:
        try:
            saved = self.pipeline.db.get_state(PROGRESS_STATE)
            if saved:
                self.reader.restore_progress(saved)
        except Exception as exc:
            logger.warning("⚠️ No se pudo retomar el avance de los recorridos: %s", exc)

    def _save_progress(self) -> None:
        try:
            self.pipeline.db.set_state(PROGRESS_STATE, self.reader.export_progress())
        except Exception as exc:
            logger.warning("⚠️ No se pudo guardar el avance de los recorridos: %s", exc)

    # --- lectura de un carril ------------------------------------------------------
    def _fetch_with_calls(self, store_id: str, lane: str) -> Tuple[List, int]:
        if lane == HOT:
            return self.reader.fetch_hot(store_id), 1
        items: List = []
        if store_id not in CATALOG_STORES:
            # Tiendas sin recorrido de catálogo: watchlist dosificada en lotes y categorías prioritarias
            keywords = (
                self._watchlist_provider()
                if self._watchlist_provider is not None
                else self.pipeline.db.get_watchlist_keywords()
            )
            if len(keywords) > WATCHLIST_BATCH_SIZE:
                with self._kw_lock:
                    start_idx = self._kw_cursor.get(store_id, 0) % len(keywords)
                    batch_kw = [keywords[(start_idx + i) % len(keywords)] for i in range(WATCHLIST_BATCH_SIZE)]
                    self._kw_cursor[store_id] = (start_idx + WATCHLIST_BATCH_SIZE) % len(keywords)
            else:
                batch_kw = list(keywords)
            for kw in batch_kw:
                items.extend(self.reader.search(store_id, kw))
            for cat in self.categories:
                items.extend(self.reader.fetch_category(store_id, cat))
            return items, max(1, len(batch_kw) + len(self.categories))
        return self.reader.fetch_deep(store_id, self.catalog_pages), max(1, self.catalog_pages)

    def _fetch(self, store_id: str, lane: str) -> List:
        items, _ = self._fetch_with_calls(store_id, lane)
        return items

    def _process(self, store_id: str, items: List, latency_ms: Optional[float] = None) -> tuple:
        if latency_ms is not None:
            alerts, fresh = self.pipeline.process_store_products(store_id, items, latency_ms=latency_ms)
        else:
            alerts, fresh = self.pipeline.process_store_products(store_id, items)
        with self._stats_lock:
            self._minute["reads"] += 1
            self._minute["products"] += len(items)
            self._minute["fresh"] += fresh
            self._minute["alerts"] += len(alerts)
        return alerts, fresh

    def run_recheck(self) -> int:
        """
        Relee en la tienda las ofertas publicadas que las lecturas normales dejaron de ver, para que una oferta que
        sigue vigente no venza solo porque no volvimos a pasar por ella. Retorna cuántas releyó.
        """
        stores = [
            s for s in self._recheck_stores
            if not self.reader.backoff.is_paused(s) and self.reader.recheck_pending(s) < RECHECK_QUEUE_FULL
            and not (s == "paris" and self._recheck_provider)   # las de Paris las relee el servidor
        ]
        rows = self._recheck_provider(stores) if self._recheck_provider else self.pipeline.next_rechecks(stores)
        by_store: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            by_store.setdefault(row["store_id"], []).append(row)
        done = 0
        paris = [r["product_id"] for r in by_store.pop("paris", []) if _PARIS_ID_RE.match(r["product_id"])]
        found = self.reader.paris_by_ids(paris) if paris else None
        if found is not None:
            self.pipeline.db.mark_out_of_stock([i for i in paris if i not in found])
            if found:
                self._process("paris", list(found.values()))
            done += len(paris)
        for store_id, pending in by_store.items():
            if store_id in BIG_STORE_HOT_SECTIONS:   # van en su carril rápido, sin sumar peticiones
                self.reader.queue_recheck(store_id, [r["url"] for r in pending])
                continue
            for row in pending:
                item, gone = self.reader.recheck_product(store_id, row["url"])
                if gone and not self._recheck_provider:
                    self.pipeline.db.mark_out_of_stock([row["product_id"]])
                    done += 1
                elif item is not None:
                    self._process(store_id, [item])
                    done += 1
        return done

    def run_lane(self, store_id: str, lane: str) -> None:
        if store_id == RECHECK_KEY:
            try:
                self.run_recheck()
            except Exception as exc:
                logger.warning("⚠️ [Vigencia] No se pudieron releer ofertas: %s", exc)
            finally:
                self.scheduler.done(store_id, lane, 0, 0)
            return
        count, fresh, ok = 0, 0, True
        target_store = store_id
        fetch_ms = 0.0
        t_fetch = time.perf_counter()
        try:
            if store_id == SHOPIFY_KEY:
                result = self.reader.fetch_shopify_next()
                fetch_ms = (time.perf_counter() - t_fetch) * 1000.0
                if result:
                    shop, _, items = result
                    target_store = shop
                    count = len(items)
                    if items:
                        _, fresh = self._process(shop, items, latency_ms=round(fetch_ms, 1))
                return
            if "_fetch" in self.__dict__:
                items, calls = self._fetch(store_id, lane), 1
            else:
                items, calls = self._fetch_with_calls(store_id, lane)
            fetch_ms = ((time.perf_counter() - t_fetch) * 1000.0) / max(1, calls)
            count = len(items)
            if items:
                _, fresh = self._process(store_id, items, latency_ms=round(fetch_ms, 1))
        except Exception as exc:
            if fetch_ms == 0.0:
                fetch_ms = (time.perf_counter() - t_fetch) * 1000.0
            ok = False
            logger.warning("⚠️ [Lector %s/%s] falló: %s", store_id, lane, exc)
        finally:
            self.scheduler.done(store_id, lane, count, fresh, ok=ok)
            if target_store != SHOPIFY_KEY:
                is_paused = bool(getattr(self.reader, "backoff", None) and self.reader.backoff.is_paused(target_store))
                if count > 0 or not is_paused:
                    global_store_health.record_scan(
                        store_id=target_store,
                        store_name=STORE_NAMES.get(target_store, target_store.title()),
                        latency_ms=fetch_ms,
                        items_count=count,
                        error=not ok,
                    )
                    if global_store_health.should_alert_empty_store(target_store):
                        notifier = getattr(self.pipeline, "_notify_store_health_alert", None)
                        if callable(notifier):
                            notifier(target_store, STORE_NAMES.get(target_store, target_store.title()))

    # --- bucle -------------------------------------------------------------------
    def _loop(self) -> None:
        last_publish = last_stats = time.monotonic()
        publishing = None
        while not self._stop.is_set():
            try:
                self.scheduler.speed = self.speed_fn()
                for store_id, lane in self.scheduler.due():
                    self.pool.submit(self.run_lane, store_id, lane)
                now = time.monotonic()
                if (
                    not getattr(self.pipeline, "forward_only", False)
                    and now - last_publish >= self.publish_every
                    and (publishing is None or publishing.done())
                ):
                    last_publish = now
                    publishing = self.pool.submit(self._publish)
                if now - last_stats >= 60:
                    last_stats = now
                    self._log_minute()
                    self.pool.submit(self._save_progress)
            except Exception as exc:
                logger.error("❌ Error en el planificador de lectores: %s", exc)
            self._stop.wait(1.0)

    def _publish(self) -> None:
        try:
            published = self.pipeline.publish_tick()
            if published and self.on_published:
                self.on_published(published)
        except Exception as exc:
            logger.warning("⚠️ No se pudo publicar en el canal: %s", exc)

    def _log_minute(self) -> None:
        with self._stats_lock:
            m, self._minute = self._minute, {"reads": 0, "products": 0, "fresh": 0, "alerts": 0}
        logger.info(
            "⚡ [Lectores] último minuto: %d lectura(s), %d producto(s), %d oferta(s) nueva(s) o más baratas, %d alerta(s).",
            m["reads"], m["products"], m["fresh"], m["alerts"],
        )

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="planificador-lectores", daemon=True)
        self._thread.start()
        hot = sum(1 for (_, lane) in self.scheduler.lanes if lane == HOT)
        deep = sum(1 for (_, lane) in self.scheduler.lanes if lane == DEEP)
        logger.info(
            "⚡ Lectores por tienda activos: %d carriles rápidos (cada %ds), %d recorridos (ritmo base %ds, "
            "adaptativo %d-%ds) y %d tiendas Shopify por turnos.",
            hot, self.scheduler.hot_interval, deep, self.scheduler.deep_interval,
            self.scheduler.deep_min, self.scheduler.deep_max, len(self.reader.shopify_stores or []),
        )

    def stop(self) -> None:
        self._stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
