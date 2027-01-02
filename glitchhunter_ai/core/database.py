"""
Persistencia y Gestión de Precios Históricos para GlitchHunter AI.
Maneja base de datos SQLite con soporte WAL para concurrencia, cálculo de
precios base (baseline price) para desenmascarar falsos descuentos e inflación
previa (CyberDay bait), y almacenamiento de alertas de glitches.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
import re
import statistics
import sys
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Union
import uuid

# Configuración de rutas para imports robustos
_CURRENT_DIR = Path(__file__).resolve().parent
_PROJECT_DIR = _CURRENT_DIR.parent
_WORKSPACE_DIR = _PROJECT_DIR.parent

for path in (str(_PROJECT_DIR), str(_WORKSPACE_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

try:
    from glitchhunter_ai import config
except ImportError:
    try:
        import config
    except ImportError:
        config = None

try:
    from glitchhunter_ai.core.models import (
        GlitchAlert,
        GlitchSeverity,
        GlitchVerdict,
        PriceHistoryRecord,
        ProductItem,
    )
except ImportError:
    try:
        from core.models import (
            GlitchAlert,
            GlitchSeverity,
            GlitchVerdict,
            PriceHistoryRecord,
            ProductItem,
        )
    except ImportError:
        from models import (
            GlitchAlert,
            GlitchSeverity,
            GlitchVerdict,
            PriceHistoryRecord,
            ProductItem,
        )

from glitchhunter_ai.core.backing import (
    LAP_MAX_GAP_HOURS,
    covered_sweep,
    HISTORY_WINDOW_DAYS, STORY_WINDOW_DAYS, history_start, is_backed, last_sustained_high, parse_utc, price_story,
    usual_before_drop,
)
from glitchhunter_ai.core.shelves import SHELF_VERSION, shelf_category
from glitchhunter_ai.core.search import Term, fts_expression, normalize as _search_norm, parse_query, relevance, tokens, watch_text, watches

logger = logging.getLogger("glitchhunter.database")


def _enum_value(value: Any) -> str:
    """Texto plano de un Enum ('CRITICO' en vez de 'GlitchSeverity.CRITICO')."""
    if value is None:
        return ""
    return str(getattr(value, "value", value))


SEARCH_MAX_AGE_DAYS = 7      # un precio más viejo no se muestra como si fuera el de hoy
SEARCH_FRESH_HOURS = 48      # hasta aquí se considera al día; lo más antiguo va después

# Antigüedad mínima del historial para usarlo como precio base. Los errores duran minutos u horas: con 12 h,
# un producto visto esta mañana a $500.000 y ahora a $50.000 no se detectaba.
BASELINE_MIN_HOURS = 3


def _best_price(data: Dict[str, Any]) -> float:
    """Precio más bajo que se puede pagar (con tarjeta de la tienda si es menor): es el que guarda el historial."""
    current, card = float(data["current_price"]), data.get("card_price")
    return float(card) if card is not None and 0 < float(card) < current else current


# Hasta esta fecha (UTC) el historial guardaba el precio sin tarjeta; desde entonces, el mejor precio. Al comparar,
# las lecturas anteriores se llevan a precio con tarjeta: si no, todo producto con tarjeta parece haber bajado ese día
CARD_PRICE_HISTORY_FROM = "2026-12-30 03:59:00"
RECENT_SEARCHES_STATE = "recent_searches"   # lo que se ha buscado en la página (core/interests.py)
SCAN_SEARCHES = 8                  # cuántas búsquedas recientes se leen junto con la watchlist
REAL_REFERENCE_MIN_DAYS = 3        # historial previo mínimo para decir cuál era el precio habitual
HISTORY_DEDUP_DAYS = 7             # cada cuánto, como mínimo, se revisa todo el historial al arrancar
MODEL_INDEX_SECONDS = 900.0        # cada cuánto se rehace el índice de modelos
MODEL_INDEX_MIN_PRODUCTS = 20000   # con menos productos basta la búsqueda directa


class PriceDatabase:
    """
    Gestor de base de datos SQLite persistente para catálogo, historial de precios
    y alertas de glitches detectados.
    """

    def __init__(self, db_path: Optional[Union[str, Path]] = None):
        """
        Inicializa la instancia de base de datos.
        Si db_path es None, utiliza la ruta configurada en config.DB_PATH.
        """
        if db_path is not None:
            self.db_path = Path(db_path) if str(db_path) != ":memory:" else ":memory:"
        elif config is not None and hasattr(config, "DB_PATH"):
            self.db_path = Path(config.DB_PATH)
        else:
            self.db_path = _PROJECT_DIR / "data" / "glitchhunter.db"

        # Índice código de modelo -> productos, para comparar entre tiendas sin recorrer la tabla (_model_candidates)
        self._model_index: Optional[Dict[str, List[str]]] = None
        self._model_index_at = 0.0
        self._model_codes: Dict[str, str] = {}
        self._model_index_lock = threading.Lock()

        # Soporte para base de datos en memoria (ideal para tests unitarios)
        if str(self.db_path) == ":memory:":
            self.is_memory = True
            self._mem_conn = sqlite3.connect(":memory:", timeout=30.0, check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row
            self._mem_conn.execute("PRAGMA foreign_keys=ON;")
        else:
            self.is_memory = False
            self._mem_conn = None
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self.init_db()

    @contextlib.contextmanager
    def get_connection(self):
        """
        Generador de contexto para conexiones SQLite seguras entre hilos,
        con WAL mode activado y foreign keys habilitadas.
        """
        if self.is_memory:
            try:
                yield self._mem_conn
                self._mem_conn.commit()
            except Exception:
                self._mem_conn.rollback()
                raise
        else:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @staticmethod
    def _begin_write(conn: sqlite3.Connection) -> None:
        """
        Toma el turno de escritura antes de leer. En modo WAL, leer y luego escribir falla con
        "database is locked" (sin esperar) si otro hilo escribió entre medio.
        """
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE;")

    def init_db(self) -> None:
        """
        Crea las tablas e índices necesarios si no existen.
        Tablas:
          - products: catálogo consolidado y último precio conocido.
          - price_history: serie temporal de precios para cada producto.
          - glitch_alerts: registro de glitches detectados y su estado de despacho.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if not self.is_memory:
                cursor.execute("PRAGMA journal_mode=WAL;")

            # 1. Tabla de Productos
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS products (
                    id TEXT PRIMARY KEY,
                    store_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT,
                    url TEXT,
                    image_url TEXT,
                    current_price REAL NOT NULL,
                    normal_price REAL,
                    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

            # 2. Tabla de Historial de Precios
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id TEXT NOT NULL,
                    price REAL NOT NULL,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
                );
            """)

            # 3. Tabla de Alertas de Glitches
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS glitch_alerts (
                    id TEXT PRIMARY KEY,
                    product_id TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    confidence_score REAL NOT NULL,
                    discount_pct REAL NOT NULL,
                    savings_clp REAL NOT NULL,
                    reason TEXT NOT NULL,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    telegram_sent INTEGER DEFAULT 0,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
                );
            """)

            # 4. Tabla de Estado de Ofertas Continuas (Buscador de Excelencia)
            # Mantiene el ciclo de vida de cada oferta para no repetir notificaciones jamás
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tracked_deals (
                    product_id TEXT PRIMARY KEY,
                    store_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT,
                    normal_price REAL NOT NULL,
                    glitch_price REAL NOT NULL,
                    discount_pct REAL NOT NULL,
                    savings_clp REAL NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'MODERADO',
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    confidence_score REAL DEFAULT 90.0,
                    verification_level TEXT DEFAULT 'DETECTADO',
                    first_detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    alert_dispatched INTEGER DEFAULT 1,
                    alert_id TEXT NOT NULL,
                    url TEXT,
                    image_url TEXT,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
                );
            """)

            # Índices de Alto Rendimiento
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_store_id ON products(store_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_last_updated ON products(last_updated);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_store_updated ON products(store_id, last_updated);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_price_history_product_id ON price_history(product_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_price_history_timestamp ON price_history(timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_price_history_prod_time ON price_history(product_id, timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_glitch_alerts_product_id ON glitch_alerts(product_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_glitch_alerts_timestamp ON glitch_alerts(timestamp);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_glitch_alerts_severity ON glitch_alerts(severity);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tracked_deals_status ON tracked_deals(status);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_tracked_deals_store ON tracked_deals(store_id);")

            # Migración inicial: si tracked_deals está vacía, poblarla con las alertas históricas ya registradas
            # para que el revisor continuo sepa que ya fueron notificadas y no vuelva a alertarlas.
            try:
                cursor.execute("ALTER TABLE products ADD COLUMN card_price REAL;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE products ADD COLUMN list_price REAL;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE products ADD COLUMN in_stock INTEGER DEFAULT 1;")
            except Exception:
                pass
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_in_stock ON products(in_stock);")
            try:
                cursor.execute("ALTER TABLE products ADD COLUMN brand TEXT;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE products ADD COLUMN seller TEXT;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN card_price REAL;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN confidence_score REAL DEFAULT 90.0;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN verification_level TEXT DEFAULT 'DETECTADO';")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN market_median_price REAL;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN market_normal_price REAL;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN market_discount_pct REAL;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN market_stores_count INTEGER DEFAULT 0;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN market_match_method TEXT;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN market_matched_model TEXT;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN upvotes INTEGER DEFAULT 0;")
            except Exception:
                pass
            try:
                cursor.execute("ALTER TABLE tracked_deals ADD COLUMN downvotes INTEGER DEFAULT 0;")
            except Exception:
                pass

            # 5. Tabla de Watchlist / Palabras Clave Prioritarias
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS watchlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    keyword TEXT UNIQUE NOT NULL,
                    max_price REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("PRAGMA table_info(watchlist);")
            wl_cols = {r[1] for r in cursor.fetchall()}
            if "max_price" not in wl_cols:
                cursor.execute("ALTER TABLE watchlist ADD COLUMN max_price REAL;")

            # 5b. Estado persistente del radar (ej. rotación de catálogo / cursores)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS radar_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)

            # 6. Tabla de Caché de Referencias Inter-Tiendas (SoloTodo / Model Code)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS market_reference_cache (
                    cache_key TEXT PRIMARY KEY,
                    median_price REAL NOT NULL,
                    median_normal_price REAL,
                    stores_count INTEGER NOT NULL,
                    match_method TEXT NOT NULL,
                    matched_model TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_mkt_ref_expires ON market_reference_cache(expires_at);")
            cursor.execute("PRAGMA table_info(market_reference_cache);")
            if "cheapest_price" not in {r[1] for r in cursor.fetchall()}:
                cursor.execute("ALTER TABLE market_reference_cache ADD COLUMN cheapest_price REAL;")

            # 6b. Canal de ofertas: cada oferta se publica UNA vez, con el precio y la hora de recepción.
            # Solo se vuelve a publicar un producto si baja aún más de precio (oferta nueva).
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS offer_feed (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    best_price REAL NOT NULL,
                    discount_pct REAL NOT NULL,
                    received_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_product ON offer_feed(product_id);")
            # Migración: URL normalizada para deduplicar el mismo producto con IDs distintos
            cursor.execute("PRAGMA table_info(offer_feed);")
            feed_cols = {r[1] for r in cursor.fetchall()}
            if "url_key" not in feed_cols:
                cursor.execute("ALTER TABLE offer_feed ADD COLUMN url_key TEXT;")
            # Migración: tienda + título normalizado, para no repetir variantes del mismo producto
            if "title_key" not in feed_cols:
                cursor.execute("ALTER TABLE offer_feed ADD COLUMN title_key TEXT;")
            # Migración: vigencia de cada publicación (se revisa tras cada escaneo)
            for col, ddl in (
                ("status", "TEXT NOT NULL DEFAULT 'active'"),
                ("expired_reason", "TEXT"),
                ("status_changed_at", "TEXT"),
                ("price_now", "REAL"),
                # Respaldo: 'historial' | 'mercado' | '' (revisada, sin respaldo) | NULL (aún sin revisar)
                ("backing", "TEXT"),
                ("backing_price", "REAL"),
                ("backing_count", "INTEGER"),   # días de historial o cantidad de tiendas
                ("shelf", "TEXT"),   # rubro con que la página la muestra y filtra (core/shelves.py)
            ):
                if col not in feed_cols:
                    cursor.execute(f"ALTER TABLE offer_feed ADD COLUMN {col} {ddl};")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_status_changed ON offer_feed(status_changed_at);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_url ON offer_feed(url_key);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_title ON offer_feed(title_key);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_kind_received ON offer_feed(kind, received_at);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_prod_price ON offer_feed(product_id, best_price);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_offer_feed_backing ON offer_feed(backing, id);")

            # 7. Tabla de Feedback del Usuario (👍 Buena Oferta / 👎 Falso Positivo)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS deal_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    deal_id TEXT NOT NULL,
                    product_id TEXT,
                    store_id TEXT,
                    category TEXT,
                    vote TEXT NOT NULL,
                    reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_feedback_deal ON deal_feedback(deal_id);")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_feedback_store_cat ON deal_feedback(store_id, category);")

            # 8. Benchmark de latencia contra canales sociales (Descuentos Rata / Odum)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS social_benchmark (
                    external_id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    product_id TEXT,
                    title TEXT NOT NULL,
                    deal_price REAL NOT NULL,
                    normal_price REAL,
                    store_url TEXT,
                    external_published_at TEXT NOT NULL,
                    our_first_seen_at TEXT,
                    lead_minutes REAL,
                    outcome TEXT NOT NULL,
                    recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_social_bench_recorded ON social_benchmark(recorded_at);")

            cursor.execute("SELECT COUNT(*) AS cnt FROM tracked_deals;")
            if cursor.fetchone()["cnt"] == 0:
                cursor.execute("""
                    INSERT OR IGNORE INTO tracked_deals (
                        product_id, store_id, title, category,
                        normal_price, glitch_price, discount_pct, savings_clp,
                        severity, reason, status, first_detected_at, last_seen_at,
                        alert_dispatched, alert_id, url, image_url
                    )
                    SELECT 
                        g.product_id,
                        p.store_id,
                        p.title,
                        p.category,
                        p.normal_price,
                        p.current_price,
                        g.discount_pct,
                        g.savings_clp,
                        g.severity,
                        g.reason,
                        'ACTIVE',
                        g.timestamp,
                        g.timestamp,
                        1,
                        g.id,
                        p.url,
                        p.image_url
                    FROM glitch_alerts g
                    INNER JOIN products p ON g.product_id = p.id;
                """)

        self._prepare_search_index()
        self._refresh_shelves()

        # Limpiar cualquier duplicado histórico al inicializar
        try:
            self.cleanup_duplicate_glitches()
            # Recorre todo el historial (más de un minuto en el servidor): no se repite en cada arranque
            cleaned = self.get_state("history_dedup_at")
            due = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=HISTORY_DEDUP_DAYS)
            if not cleaned or cleaned < due.strftime("%Y-%m-%d %H:%M:%S"):
                self.cleanup_duplicate_price_history()
                self.set_state("history_dedup_at", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
            self.remove_legacy_unstable_products()
        except Exception:
            pass

    def _prepare_search_index(self) -> None:
        """
        Índice de los títulos para el buscador: sin él, cada búsqueda recorre los 475.000 productos (4 a 13 s en el
        servidor). Lo mantienen los disparadores de la tabla; aquí se crea, o se rehace si no calza con ella.
        """
        self._has_search_index = False
        try:
            with self.get_connection() as conn:
                exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'product_search';").fetchone()
                if exists:
                    listed = conn.execute("SELECT COUNT(*) FROM product_search_docsize;").fetchone()[0]
                    total = conn.execute("SELECT COUNT(*) FROM products;").fetchone()[0]
                    moved = conn.execute("""
                        SELECT COUNT(*) FROM (SELECT rowid AS r, id FROM products ORDER BY rowid DESC LIMIT 50) p
                        LEFT JOIN product_search ON product_search.rowid = p.r
                        WHERE product_search.product_id IS NOT p.id;
                    """).fetchone()[0]
                    if listed == total and not moved:
                        self._has_search_index = True
                        return
                self._begin_write(conn)
                for trigger in ("product_search_add", "product_search_remove", "product_search_rename"):
                    conn.execute(f"DROP TRIGGER IF EXISTS {trigger};")
                conn.execute("DROP TABLE IF EXISTS product_search;")
                conn.execute("CREATE VIRTUAL TABLE product_search USING fts5("
                             "title, product_id UNINDEXED, tokenize = 'unicode61 remove_diacritics 2');")
                conn.execute("INSERT INTO product_search (rowid, title, product_id) SELECT rowid, title, id FROM products;")
                conn.execute("""
                    CREATE TRIGGER product_search_add AFTER INSERT ON products BEGIN
                        INSERT INTO product_search (rowid, title, product_id) VALUES (new.rowid, new.title, new.id);
                    END;""")
                conn.execute("""
                    CREATE TRIGGER product_search_remove AFTER DELETE ON products BEGIN
                        DELETE FROM product_search WHERE rowid = old.rowid;
                    END;""")
                conn.execute("""
                    CREATE TRIGGER product_search_rename AFTER UPDATE OF title ON products WHEN old.title IS NOT new.title
                    BEGIN
                        UPDATE product_search SET title = new.title WHERE rowid = new.rowid;
                    END;""")
            self._has_search_index = True
        except sqlite3.Error as exc:
            logger.warning("⚠️ Buscador sin índice de títulos (será más lento): %s", exc)

    def _extract_product_dict(self, product: Union[ProductItem, Dict[str, Any]]) -> Dict[str, Any]:
        """Normaliza un ProductItem (Pydantic) o dict a un diccionario plano."""
        if hasattr(product, "model_dump"):
            data = product.model_dump()
        elif hasattr(product, "dict"):
            data = product.dict()
        elif isinstance(product, dict):
            data = product.copy()
        elif hasattr(product, "__dict__"):
            data = vars(product).copy()
        else:
            raise TypeError(f"Tipo de producto no soportado: {type(product)}")

        # Normalizar timestamp a UTC ISO string ("YYYY-MM-DD HH:MM:SS")
        data["last_updated"] = self._normalize_utc_timestamp(
            data.get("last_updated") or data.get("timestamp")
        )

        return data

    @staticmethod
    def _normalize_utc_timestamp(ts: Any) -> str:
        """Convierte datetime o string ISO (con zona horaria opcional) a UTC '%Y-%m-%d %H:%M:%S'."""
        if isinstance(ts, datetime):
            dt = ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        if ts is None:
            return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        raw = str(ts).strip()
        if not raw:
            return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return raw

    def upsert_product(self, product: Union[ProductItem, Dict[str, Any]]) -> bool:
        """
        Inserta o actualiza un producto en el catálogo y añade automáticamente
        una entrada en la tabla price_history.
        """
        data = self._extract_product_dict(product)
        prod_id = str(data["id"])
        store_id = str(data["store_id"])
        title = str(data["title"])
        category = str(data.get("category") or "General")
        url = str(data.get("url") or "")
        image_url = data.get("image_url")
        current_price = float(data["current_price"])
        normal_price = float(data["normal_price"]) if data.get("normal_price") is not None else None
        card_price = float(data["card_price"]) if data.get("card_price") is not None else None
        list_price = float(data["list_price"]) if data.get("list_price") is not None else None
        in_stock = 1 if bool(data.get("in_stock", True)) else 0
        last_updated = data["last_updated"]
        brand = str(data["brand"]).strip() if data.get("brand") else None
        seller = str(data["seller"]).strip() if data.get("seller") else None

        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Insert or update en tabla products
            cursor.execute("""
                INSERT INTO products (
                    id, store_id, title, category, url, image_url,
                    current_price, normal_price, card_price, in_stock, last_updated,
                    brand, seller, list_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    store_id = excluded.store_id,
                    title = excluded.title,
                    category = excluded.category,
                    url = excluded.url,
                    image_url = excluded.image_url,
                    current_price = excluded.current_price,
                    normal_price = excluded.normal_price,
                    card_price = excluded.card_price,
                    in_stock = excluded.in_stock,
                    last_updated = excluded.last_updated,
                    brand = COALESCE(excluded.brand, products.brand),
                    seller = COALESCE(excluded.seller, products.seller),
                    list_price = excluded.list_price;
            """, (
                prod_id, store_id, title, category, url, image_url,
                current_price, normal_price, card_price, in_stock, last_updated,
                brand, seller, list_price
            ))

            # Registrar en price_history:
            # 1. Si es el primer registro del producto.
            # 2. Si el precio cambió.
            # 3. Si el precio se mantuvo estable pero han transcurrido >= 12 horas desde la última muestra
            #    (construye profundidad temporal representativa de 30 días - Hallazgo 4 de Auditoría).
            cursor.execute("""
                SELECT price, timestamp FROM price_history
                WHERE product_id = ?
                ORDER BY timestamp DESC, id DESC
                LIMIT 1;
            """, (prod_id,))
            last_record = cursor.fetchone()

            best_price = _best_price({"current_price": current_price, "card_price": card_price})
            should_record = False
            if not last_record:
                should_record = True
            else:
                last_price = float(last_record["price"])
                if abs(best_price - last_price) > 0.01:
                    should_record = True
                else:
                    try:
                        last_ts_str = str(last_record["timestamp"])[:19]
                        curr_ts_str = str(last_updated)[:19]
                        dt_last = datetime.strptime(last_ts_str, "%Y-%m-%d %H:%M:%S")
                        dt_curr = datetime.strptime(curr_ts_str, "%Y-%m-%d %H:%M:%S")
                        if abs((dt_curr - dt_last).total_seconds()) >= 3600 * 12:
                            should_record = True
                    except Exception:
                        pass

            if should_record:
                cursor.execute("""
                    INSERT INTO price_history (product_id, price, timestamp)
                    VALUES (?, ?, ?);
                """, (prod_id, best_price, last_updated))

        return True

    def upsert_products_batch(self, products: Sequence[Union[ProductItem, Dict[str, Any]]]) -> int:
        """
        Inserta o actualiza un lote completo de productos en una sola transacción SQLite,
        evitando múltiples conexiones por escaneo. Retorna la cantidad procesada.
        """
        if not products:
            return 0

        deduped: Dict[str, Dict[str, Any]] = {}
        for item in products:
            data = self._extract_product_dict(item)
            prod_id = str(data["id"])
            deduped[prod_id] = {
                "id": prod_id,
                "store_id": str(data["store_id"]),
                "title": str(data["title"]),
                "category": str(data.get("category") or "General"),
                "url": str(data.get("url") or ""),
                "image_url": data.get("image_url"),
                "current_price": float(data["current_price"]),
                "normal_price": float(data["normal_price"]) if data.get("normal_price") is not None else None,
                "card_price": float(data["card_price"]) if data.get("card_price") is not None else None,
                "list_price": float(data["list_price"]) if data.get("list_price") is not None else None,
                "in_stock": 1 if bool(data.get("in_stock", True)) else 0,
                "last_updated": data["last_updated"],
                "brand": str(data["brand"]).strip() if data.get("brand") else None,
                "seller": str(data["seller"]).strip() if data.get("seller") else None,
            }

        items = list(deduped.values())
        prod_rows = [
            (
                d["id"], d["store_id"], d["title"], d["category"], d["url"], d["image_url"],
                d["current_price"], d["normal_price"], d["card_price"], d["in_stock"], d["last_updated"],
                d["brand"], d["seller"], d["list_price"],
            )
            for d in items
        ]

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany("""
                INSERT INTO products (
                    id, store_id, title, category, url, image_url,
                    current_price, normal_price, card_price, in_stock, last_updated,
                    brand, seller, list_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    store_id = excluded.store_id,
                    title = excluded.title,
                    category = excluded.category,
                    url = excluded.url,
                    image_url = excluded.image_url,
                    current_price = excluded.current_price,
                    normal_price = excluded.normal_price,
                    card_price = excluded.card_price,
                    in_stock = excluded.in_stock,
                    last_updated = excluded.last_updated,
                    brand = COALESCE(excluded.brand, products.brand),
                    seller = COALESCE(excluded.seller, products.seller),
                    list_price = excluded.list_price;
            """, prod_rows)

            last_by_id: Dict[str, tuple] = {}
            all_ids = [d["id"] for d in items]
            for i in range(0, len(all_ids), 400):
                chunk = all_ids[i:i + 400]
                marks = ",".join("?" for _ in chunk)
                cursor.execute(f"""
                    SELECT product_id, price, timestamp
                    FROM (
                        SELECT product_id, price, timestamp,
                               ROW_NUMBER() OVER (PARTITION BY product_id ORDER BY timestamp DESC, id DESC) AS rn
                        FROM price_history
                        WHERE product_id IN ({marks})
                    )
                    WHERE rn = 1;
                """, chunk)
                for r in cursor.fetchall():
                    last_by_id[str(r["product_id"])] = (float(r["price"]), str(r["timestamp"]))

            history_rows = []
            for d in items:
                last_rec = last_by_id.get(d["id"])
                should_record = False
                if not last_rec:
                    should_record = True
                else:
                    last_price, last_ts = last_rec
                    if abs(_best_price(d) - last_price) > 0.01:
                        should_record = True
                    else:
                        try:
                            dt_last = datetime.strptime(last_ts[:19], "%Y-%m-%d %H:%M:%S")
                            dt_curr = datetime.strptime(str(d["last_updated"])[:19], "%Y-%m-%d %H:%M:%S")
                            if abs((dt_curr - dt_last).total_seconds()) >= 3600 * 12:
                                should_record = True
                        except Exception:
                            pass
                if should_record:
                    history_rows.append((d["id"], _best_price(d), d["last_updated"]))

            if history_rows:
                cursor.executemany("""
                    INSERT INTO price_history (product_id, price, timestamp)
                    VALUES (?, ?, ?);
                """, history_rows)

        return len(prod_rows)

    @staticmethod
    def _comparable_prices(conn: sqlite3.Connection, product_id: Any, rows: Sequence[Any]) -> List[tuple]:
        """[(precio, fecha)] de un historial ordenado, con las lecturas antiguas llevadas a precio con tarjeta."""
        samples = [(float(r[0] or 0), str(r[1])) for r in rows]
        if not samples or samples[0][1] >= CARD_PRICE_HISTORY_FROM:
            return samples
        product = conn.execute("SELECT current_price, card_price FROM products WHERE id = ?;", (product_id,)).fetchone()
        current, card = (float(product[0] or 0), float(product[1] or 0)) if product else (0.0, 0.0)
        if not 0 < card < current:
            return samples
        return [
            (price * card / current if at < CARD_PRICE_HISTORY_FROM and price > card * 1.01 else price, at)
            for price, at in samples
        ]

    def get_baseline_price(self, product_id: str, days: int = 30) -> Optional[float]:
        """
        Calcula el precio base histórico de un producto usando la mediana móvil
        de los últimos 'days' días en price_history.

        La mediana es robusta ante inflación artificial de última hora (práctica
        común antes del CyberDay para inflar el % de descuento aparente).

        Para constituir un verdadero historial base de 30 días, los registros
        deben tener profundidad temporal (abarcar al menos BASELINE_MIN_HOURS).
        Soporta productos con precio estable continuo comparando la fecha de inserción
        con el último avistamiento.
        """
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

        with self.get_connection() as conn:
            cursor = conn.cursor()

            # 1. Buscar precios dentro del rango de días
            cursor.execute("""
                SELECT price, timestamp FROM price_history
                WHERE product_id = ? AND timestamp >= ?
                ORDER BY timestamp ASC;
            """, (product_id, cutoff_date))
            rows = cursor.fetchall()

            if rows and len(rows) >= 2:
                # Verificar profundidad temporal para no confundir ráfagas de escaneo con historial
                t_first = str(rows[0]["timestamp"])[:19]
                t_last = str(rows[-1]["timestamp"])[:19]
                try:
                    dt_first = datetime.strptime(t_first, "%Y-%m-%d %H:%M:%S")
                    dt_last = datetime.strptime(t_last, "%Y-%m-%d %H:%M:%S")
                    time_span_seconds = abs((dt_last - dt_first).total_seconds())
                except Exception:
                    time_span_seconds = 86400.0

                if time_span_seconds >= 3600 * BASELINE_MIN_HOURS:
                    prices = [price for price, _ in self._comparable_prices(conn, product_id, rows) if price > 0]
                    if len(prices) >= 2:
                        return round(float(statistics.median(prices)), 2)

            elif rows and len(rows) == 1:
                # Caso precio estable durante 30 días: verificar fecha en tabla products
                cursor.execute("SELECT last_updated FROM products WHERE id = ?;", (product_id,))
                prod_row = cursor.fetchone()
                if prod_row and prod_row["last_updated"]:
                    try:
                        t_first = str(rows[0]["timestamp"])[:19]
                        t_prod = str(prod_row["last_updated"])[:19]
                        dt_first = datetime.strptime(t_first, "%Y-%m-%d %H:%M:%S")
                        dt_prod = datetime.strptime(t_prod, "%Y-%m-%d %H:%M:%S")
                        if abs((dt_prod - dt_first).total_seconds()) >= 3600 * BASELINE_MIN_HOURS:
                            p_val = self._comparable_prices(conn, product_id, rows)[0][0]
                            if p_val > 0:
                                return round(p_val, 2)
                    except Exception:
                        pass

            return None

    def record_glitch_alert(self, alert: Union[GlitchAlert, Dict[str, Any]]) -> str:
        """
        Guarda o actualiza una alerta de glitch detectada en glitch_alerts.
        Retorna el ID de la alerta registrada.
        """
        if isinstance(alert, dict):
            alert_id = str(alert.get("id") or alert.get("alert_id") or f"ALT-{uuid.uuid4().hex[:8].upper()}")
            product_id = str(alert.get("product_id") or (alert.get("product", {}).get("id") if isinstance(alert.get("product"), dict) else ""))
            severity = _enum_value(alert.get("severity")) or "MODERADO"
            confidence_score = float(alert.get("confidence_score", 0.0))
            discount_pct = float(alert.get("discount_pct", alert.get("discount_percentage", 0.0)))
            savings_clp = float(alert.get("savings_clp", alert.get("absolute_savings_clp", 0.0)))
            reason = str(alert.get("reason", "Glitch sospechoso detectado"))
            ts = alert.get("timestamp") or alert.get("created_at")
            if isinstance(ts, datetime):
                timestamp = ts.strftime("%Y-%m-%d %H:%M:%S")
            elif ts:
                timestamp = str(ts)
            else:
                timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            telegram_sent = 1 if alert.get("telegram_sent") else 0
        else:
            # Es una instancia de GlitchAlert (Pydantic)
            alert_id = getattr(alert, "alert_id", None) or getattr(alert, "id", None) or f"ALT-{uuid.uuid4().hex[:8].upper()}"
            
            # Obtener product_id
            if hasattr(alert, "product") and hasattr(alert.product, "id"):
                product_id = alert.product.id
            else:
                product_id = getattr(alert, "product_id", "")

            # Obtener datos del veredicto
            if hasattr(alert, "verdict"):
                v = alert.verdict
                severity = v.severity.value if hasattr(v.severity, "value") else str(v.severity)
                confidence_score = float(v.confidence_score)
                discount_pct = float(v.discount_percentage)
                savings_clp = float(v.absolute_savings_clp)
                reason = str(v.reason)
            else:
                severity = _enum_value(getattr(alert, "severity", None)) or "MODERADO"
                confidence_score = float(getattr(alert, "confidence_score", 0.0))
                discount_pct = float(getattr(alert, "discount_pct", 0.0))
                savings_clp = float(getattr(alert, "savings_clp", 0.0))
                reason = str(getattr(alert, "reason", "Glitch detectado"))

            ts = getattr(alert, "created_at", None) or getattr(alert, "timestamp", None)
            if isinstance(ts, datetime):
                timestamp = ts.strftime("%Y-%m-%d %H:%M:%S")
            elif ts:
                timestamp = str(ts)
            else:
                timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

            telegram_sent = 1 if getattr(alert, "telegram_sent", False) else 0

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO glitch_alerts (
                    id, product_id, severity, confidence_score,
                    discount_pct, savings_clp, reason, timestamp, telegram_sent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    severity = excluded.severity,
                    confidence_score = excluded.confidence_score,
                    discount_pct = excluded.discount_pct,
                    savings_clp = excluded.savings_clp,
                    reason = excluded.reason,
                    timestamp = excluded.timestamp,
                    telegram_sent = excluded.telegram_sent;
            """, (
                alert_id, product_id, severity, confidence_score,
                discount_pct, savings_clp, reason, timestamp, telegram_sent
            ))

        return alert_id

    def register_or_update_deal(
        self,
        product: Union[ProductItem, Dict[str, Any]],
        verdict: Union[GlitchVerdict, Dict[str, Any]],
        alert_id: str,
        needs_dispatch: bool = True,
    ) -> tuple[bool, str]:
        """
        Registrador y Revisor Continuo de Estado de Ofertas (Motor de Excelencia).
        
        Garantiza la regla inquebrantable de los buscadores de ofertas profesionales:
        - Si la oferta es NUEVA: se inserta en tracked_deals y retorna (True, "NEW_DEAL").
        - Si la oferta YA ESTÁ ACTIVA al mismo precio: actualiza last_seen_at silenciosamente
          y retorna (False, "ALREADY_ACTIVE") -> CERO NOTIFICACIONES, CERO SPAM.
        - Si el precio baja significativamente más: actualiza y retorna (True, "PRICE_DROP").
        - Si la tienda corrigió el error: marca status='CORRECTED' y retorna (False, "CORRECTED").

        `needs_dispatch` indica si esta lectura debe avisar por push. Un despacho pendiente solo se
        reintenta cuando es True: una oferta sin evidencia (que nunca se envía al celular) no vuelve a
        alertar en cada lectura, pero sí avisa una vez si más adelante se verifica.
        """
        prod_data = self._extract_product_dict(product)
        prod_id = str(prod_data["id"])
        store_id = str(prod_data["store_id"])
        title = str(prod_data["title"])
        category = str(prod_data.get("category") or "General")
        url = str(prod_data.get("url") or "")
        image_url = prod_data.get("image_url")
        current_price = float(prod_data["current_price"])
        normal_price = float(prod_data.get("normal_price") or current_price)
        card_price = prod_data.get("card_price")

        # Determinar el precio efectivo de glitch (considerando precio exclusivo con tarjeta)
        card_price_val = float(card_price) if (card_price is not None and float(card_price) > 0) else None
        effective_glitch_price = current_price
        is_card_price = False
        if card_price_val is not None and card_price_val < current_price:
            effective_glitch_price = card_price_val
            is_card_price = True

        if hasattr(verdict, "model_dump"):
            v_data = verdict.model_dump()
        elif hasattr(verdict, "dict"):
            v_data = verdict.dict()
        elif isinstance(verdict, dict):
            v_data = verdict
        else:
            v_data = vars(verdict)

        severity = _enum_value(v_data.get("severity")) or "MODERADO"
        discount_pct = float(v_data.get("discount_percentage", 0.0))
        savings_clp = float(v_data.get("absolute_savings_clp", 0.0))
        confidence_score = float(v_data.get("confidence_score", 90.0))
        verif_raw = v_data.get("verification_level", "DETECTADO")
        verification_level = verif_raw.value if hasattr(verif_raw, "value") else str(verif_raw)
        reason = str(v_data.get("reason", "Glitch de precio detectado"))
        if is_card_price and "tarjeta" not in reason.lower():
            reason = f"{reason} (Exclusivo con Tarjeta Tienda)"

        mkt_median = v_data.get("market_median_price")
        mkt_normal = v_data.get("market_normal_median_price")
        mkt_discount = v_data.get("market_discount_pct")
        mkt_stores = int(v_data.get("market_stores_count") or 0)
        mkt_method = v_data.get("market_match_method")
        mkt_model = v_data.get("market_matched_model")

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        with self.get_connection() as conn:
            cursor = conn.cursor()
            self._begin_write(conn)
            cursor.execute("""
                SELECT product_id, glitch_price, normal_price, status, alert_dispatched
                FROM tracked_deals
                WHERE product_id = ?;
            """, (prod_id,))
            row = cursor.fetchone()

            if not row:
                # 🎯 Oferta genuinamente NUEVA: registrar con alert_dispatched=0 para confirmar despacho
                cursor.execute("""
                    INSERT INTO tracked_deals (
                        product_id, store_id, title, category,
                        normal_price, glitch_price, card_price, discount_pct, savings_clp,
                        confidence_score, verification_level,
                        market_median_price, market_normal_price, market_discount_pct,
                        market_stores_count, market_match_method, market_matched_model,
                        severity, reason, status, first_detected_at, last_seen_at,
                        alert_dispatched, alert_id, url, image_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, 0, ?, ?, ?);
                """, (
                    prod_id, store_id, title, category,
                    normal_price, effective_glitch_price, card_price_val, discount_pct, savings_clp,
                    confidence_score, verification_level,
                    mkt_median, mkt_normal, mkt_discount,
                    mkt_stores, mkt_method, mkt_model,
                    severity, reason, now_str, now_str,
                    alert_id, url, image_url
                ))
                return True, "NEW_DEAL"

            old_glitch_price = float(row["glitch_price"])
            old_status = str(row["status"])
            alert_dispatched = int(row["alert_dispatched"] or 0)

            # 1. CASO REACTIVACIÓN:
            if old_status in ("CORRECTED", "EXPIRED", "OUT_OF_STOCK"):
                cursor.execute("""
                    UPDATE tracked_deals
                    SET glitch_price = ?, card_price = ?, savings_clp = ?, discount_pct = ?,
                        confidence_score = ?, verification_level = ?,
                        market_median_price = COALESCE(?, market_median_price),
                        market_normal_price = COALESCE(?, market_normal_price),
                        market_discount_pct = COALESCE(?, market_discount_pct),
                        market_stores_count = CASE WHEN ? > 0 THEN ? ELSE market_stores_count END,
                        market_match_method = COALESCE(?, market_match_method),
                        market_matched_model = COALESCE(?, market_matched_model),
                        severity = ?, reason = ?, status = 'ACTIVE', last_seen_at = ?,
                        alert_id = ?, alert_dispatched = 0
                    WHERE product_id = ?;
                """, (
                    effective_glitch_price, card_price_val, savings_clp, discount_pct,
                    confidence_score, verification_level,
                    mkt_median, mkt_normal, mkt_discount,
                    mkt_stores, mkt_stores, mkt_method, mkt_model,
                    severity, reason, now_str, alert_id, prod_id
                ))
                return True, "REACTIVATED"

            # 2. CASO CAÍDA DE PRECIO AÚN MAYOR:
            if effective_glitch_price < old_glitch_price * 0.97:
                cursor.execute("""
                    UPDATE tracked_deals
                    SET glitch_price = ?, card_price = ?, savings_clp = ?, discount_pct = ?,
                        confidence_score = ?, verification_level = ?,
                        market_median_price = COALESCE(?, market_median_price),
                        market_normal_price = COALESCE(?, market_normal_price),
                        market_discount_pct = COALESCE(?, market_discount_pct),
                        market_stores_count = CASE WHEN ? > 0 THEN ? ELSE market_stores_count END,
                        market_match_method = COALESCE(?, market_match_method),
                        market_matched_model = COALESCE(?, market_matched_model),
                        severity = ?, reason = ?, status = 'ACTIVE', last_seen_at = ?,
                        alert_id = ?, alert_dispatched = 0
                    WHERE product_id = ?;
                """, (
                    effective_glitch_price, card_price_val, savings_clp, discount_pct,
                    confidence_score, verification_level,
                    mkt_median, mkt_normal, mkt_discount,
                    mkt_stores, mkt_stores, mkt_method, mkt_model,
                    severity, reason, now_str, alert_id, prod_id
                ))
                return True, "PRICE_DROP"

            # 3. CASO REINTENTO DE DESPACHO PENDIENTE O FALLIDO:
            # Si el deal está activo pero el despacho anterior no se confirmó, reintentar alertar
            if alert_dispatched == 0 and needs_dispatch:
                cursor.execute("""
                    UPDATE tracked_deals
                    SET last_seen_at = ?, glitch_price = ?, card_price = ?, status = 'ACTIVE'
                    WHERE product_id = ?;
                """, (now_str, effective_glitch_price, card_price_val, prod_id))
                return True, "RETRY_DISPATCH"

            # 4. CASO AJUSTE MENOR DE PRECIO (subió levemente pero el detector validó que SIGUE siendo un glitch masivo):
            if abs(effective_glitch_price - old_glitch_price) > 0.01:
                cursor.execute("""
                    UPDATE tracked_deals
                    SET glitch_price = ?, card_price = ?, savings_clp = ?, discount_pct = ?,
                        last_seen_at = ?, status = 'ACTIVE'
                    WHERE product_id = ?;
                """, (
                    effective_glitch_price, card_price_val, savings_clp, discount_pct,
                    now_str, prod_id
                ))
                return False, "PRICE_ADJUSTED"

            # 5. CASO OFERTA YA CONOCIDA Y NOTIFICADA AL MISMO PRECIO:
            # Actualizar last_seen_at silenciosamente (cero spam)
            cursor.execute("""
                UPDATE tracked_deals
                SET last_seen_at = ?, status = 'ACTIVE', card_price = COALESCE(?, card_price)
                WHERE product_id = ?;
            """, (now_str, card_price_val, prod_id))
            return False, "ALREADY_ACTIVE"

    def check_and_update_deal_status(
        self,
        product: Union[ProductItem, Dict[str, Any]]
    ) -> Optional[str]:
        """
        Inspecciona si el producto está en seguimiento en tracked_deals.
        Si está sin stock, actualiza su estado a 'OUT_OF_STOCK'.
        Si su precio actual subió de regreso al precio normal, actualiza su estado a 'CORRECTED'.
        Retorna el estado resultante ('OUT_OF_STOCK', 'CORRECTED', 'ACTIVE') o None si no estaba en seguimiento.
        """
        prod_data = self._extract_product_dict(product)
        prod_id = str(prod_data["id"])
        in_stock = bool(prod_data.get("in_stock", True))
        current_price = float(prod_data["current_price"])
        normal_price = float(prod_data.get("normal_price") or current_price)
        card_price = prod_data.get("card_price")
        best_price = float(card_price) if (card_price is not None and 0.0 < float(card_price) < current_price) else current_price
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT glitch_price, normal_price, status
                FROM tracked_deals
                WHERE product_id = ?;
            """, (prod_id,))
            row = cursor.fetchone()
            if not row:
                return None

            current_status = row["status"]
            old_glitch_price = float(row["glitch_price"])

            if not in_stock:
                if current_status == "ACTIVE":
                    cursor.execute("""
                        UPDATE tracked_deals
                        SET status = 'OUT_OF_STOCK', last_seen_at = ?
                        WHERE product_id = ?;
                    """, (now_str, prod_id))
                return "OUT_OF_STOCK"

            # Si el precio subió a >= 80% del precio de lista, volvió a la normalidad:
            if normal_price > 0 and best_price >= normal_price * 0.8:
                if current_status == "ACTIVE":
                    cursor.execute("""
                        UPDATE tracked_deals
                        SET status = 'CORRECTED', last_seen_at = ?
                        WHERE product_id = ?;
                    """, (now_str, prod_id))
                return "CORRECTED"

            return current_status

    def get_deal_status(self, product_id: str) -> Optional[str]:
        """Retorna el estado de seguimiento de una oferta ('ACTIVE', 'CORRECTED', 'OUT_OF_STOCK', 'EXPIRED', None)."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT status FROM tracked_deals WHERE product_id = ?;", (product_id,))
            row = cursor.fetchone()
            return row["status"] if row else None

    def mark_deal_corrected(self, product_id: str, new_price: Optional[float] = None) -> bool:
        """Marca una oferta activa como 'CORRECTED' al comprobar que el precio volvió a la normalidad."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE tracked_deals
                SET status = 'CORRECTED', last_seen_at = ?
                WHERE product_id = ? AND status = 'ACTIVE';
            """, (now_str, product_id))
            return cursor.rowcount > 0

    def mark_deal_out_of_stock(self, product_id: str) -> bool:
        """Marca una oferta activa como 'OUT_OF_STOCK' al comprobar que no tiene stock."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE tracked_deals
                SET status = 'OUT_OF_STOCK', last_seen_at = ?
                WHERE product_id = ? AND status = 'ACTIVE';
            """, (now_str, product_id))
            return cursor.rowcount > 0

    def mark_deal_dispatched(self, product_id: str) -> bool:
        """Marca una oferta en tracked_deals como despachada exitosamente por canales de alerta."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE tracked_deals
                SET alert_dispatched = 1
                WHERE product_id = ?;
            """, (product_id,))
            return cursor.rowcount > 0

    def expire_stale_deals(self, max_hours: int = 12) -> int:
        """
        Retira automáticamente del radar aquellas ofertas activas que no han sido
        re-observadas en los escaneos durante más de `max_hours` horas,
        transicionándolas a 'EXPIRED'.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE tracked_deals
                SET status = 'EXPIRED'
                WHERE status = 'ACTIVE'
                  AND datetime(last_seen_at) < datetime('now', ?);
            """, (f"-{max_hours} hours",))
            return cursor.rowcount

    def is_duplicate_alert(self, product_id: str, current_price: float, window_hours: int = 24) -> bool:
        """
        Verifica de forma ultrarrápida si el producto ya cuenta con una oferta activa
        a un precio igual o inferior al actual.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT glitch_price, status
                FROM tracked_deals
                WHERE product_id = ?;
            """, (product_id,))
            row = cursor.fetchone()

            if not row:
                return False

            old_price = float(row["glitch_price"])
            if current_price >= old_price * 0.97:
                return True

            return False

    def cleanup_duplicate_glitches(self) -> int:
        """
        Elimina alertas duplicadas de glitch_alerts, conservando únicamente
        el registro más reciente de cada product_id.
        Retorna la cantidad de registros duplicados eliminados.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                DELETE FROM glitch_alerts
                WHERE rowid NOT IN (
                    SELECT MAX(rowid)
                    FROM glitch_alerts
                    GROUP BY product_id
                );
            """)
            deleted_count = cursor.rowcount
            if deleted_count > 0:
                logger.info(f"🧹 Limpieza de alertas duplicadas: se removieron {deleted_count} registros redundantes.")
            return deleted_count

    def remove_legacy_unstable_products(self) -> int:
        """
        Borra productos con IDs de formatos antiguos ya reemplazados por IDs canónicos:
        - 'pcfactory_N': ahora 'pcfactory-N'; además traían un precio normal inflado ('referencia').
        - 'MLC-HTML-…': IDs de Mercado Libre basados en hash() de Python (cambiaban en cada reinicio).
        Sin esto, esas filas se seguirían publicando como ofertas hasta expirar.
        """
        patterns = ("pcfactory\\_%", "MLC-HTML-%")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            removed = 0
            for pattern in patterns:
                cursor.execute("DELETE FROM price_history WHERE product_id LIKE ? ESCAPE '\\';", (pattern,))
                cursor.execute("DELETE FROM products WHERE id LIKE ? ESCAPE '\\';", (pattern,))
                removed += cursor.rowcount
            if removed:
                conn.commit()
                logger.info(f"🧹 {removed} producto(s) con IDs de formato antiguo eliminados.")
            return removed

    def cleanup_duplicate_price_history(self) -> int:
        """
        Elimina únicamente registros con timestamp y precio exactamente duplicados
        (por ejemplo, por reintentos de red o escrituras concurrentes en el mismo segundo),
        preservando el 100% de la evolución histórica y de los ciclos de precio en el tiempo (Hallazgo A de Auditoría 4).
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                DELETE FROM price_history 
                WHERE id NOT IN (
                    SELECT MIN(id) FROM price_history 
                    GROUP BY product_id, price, timestamp
                );
            """)
            deleted_count = cursor.rowcount
            if deleted_count > 0:
                logger.info(f"🧹 Historial de precios saneado: {deleted_count} registros redundantes eliminados.")
            return deleted_count

    def get_recent_glitches(self, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Retorna la lista de ofertas activas no duplicadas para el radar web.
        Prioriza la tabla de estado continuo tracked_deals (con fallback a glitch_alerts si tracked_deals está vacía).
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Verificar si tracked_deals contiene registros
            cursor.execute("SELECT COUNT(*) AS total FROM tracked_deals;")
            has_tracked = cursor.fetchone()["total"] > 0

            if has_tracked:
                cursor.execute("""
                    SELECT 
                        t.alert_id AS id,
                        t.product_id,
                        t.severity,
                        COALESCE(t.confidence_score, 90.0) AS confidence_score,
                        t.discount_pct,
                        t.savings_clp,
                        t.reason,
                        t.first_detected_at AS timestamp,
                        t.alert_dispatched AS telegram_sent,
                        t.store_id,
                        t.title,
                        t.category,
                        t.url,
                        t.image_url,
                        t.glitch_price AS current_price,
                        COALESCE(t.card_price, p.card_price) AS card_price,
                        t.normal_price,
                        t.status,
                        t.last_seen_at,
                        COALESCE(t.verification_level, 'DETECTADO') AS verification_level,
                        t.market_median_price,
                        t.market_normal_price,
                        t.market_discount_pct,
                        t.market_stores_count,
                        t.market_match_method,
                        t.market_matched_model,
                        COALESCE(t.upvotes, 0) AS upvotes,
                        COALESCE(t.downvotes, 0) AS downvotes
                    FROM tracked_deals t
                    LEFT JOIN products p ON t.product_id = p.id
                    WHERE t.status = 'ACTIVE'
                    ORDER BY t.first_detected_at DESC
                    LIMIT ?;
                """, (limit,))
                rows = cursor.fetchall()
                results = []
                for row in rows:
                    item = dict(row)
                    item["telegram_sent"] = bool(item.get("telegram_sent", 0))
                    item["card_price"] = float(item["card_price"]) if item.get("card_price") is not None and float(item["card_price"]) > 0 else None
                    results.append(item)
                return results

            # Fallback exclusivamente en caso de base de datos donde tracked_deals nunca se pobló
            cursor.execute("""
                SELECT 
                    g.id,
                    g.product_id,
                    g.severity,
                    g.confidence_score,
                    g.discount_pct,
                    g.savings_clp,
                    g.reason,
                    g.timestamp,
                    g.telegram_sent,
                    p.store_id,
                    p.title,
                    p.category,
                    p.url,
                    p.image_url,
                    p.current_price,
                    p.card_price,
                    p.normal_price,
                    0 AS upvotes,
                    0 AS downvotes
                FROM glitch_alerts g
                INNER JOIN (
                    SELECT product_id, MAX(rowid) AS max_rowid
                    FROM glitch_alerts
                    GROUP BY product_id
                ) latest ON g.rowid = latest.max_rowid
                LEFT JOIN products p ON g.product_id = p.id
                ORDER BY g.timestamp DESC
                LIMIT ?;
            """, (limit,))
            rows = cursor.fetchall()

            results = []
            for row in rows:
                item = dict(row)
                item["telegram_sent"] = bool(item.get("telegram_sent", 0))
                item["card_price"] = float(item["card_price"]) if item.get("card_price") is not None and float(item["card_price"]) > 0 else None
                results.append(item)
            return results

    def get_stats(self) -> Dict[str, Any]:
        """
        Calcula estadísticas globales del sistema de forma fidedigna y desduplicada (Hallazgo 5):
          - total_products: productos únicos monitoreados
          - total_glitches / active_glitches: glitches únicos ACTIVOS en el radar (si todos expiraron o fueron corregidos, es 0)
          - historical_distinct_glitches / historical_alerts_total: métricas históricas de auditoría
          - accumulated_savings_clp: ahorro acumulado real de glitches activos
          - breakdown por severidad y tiendas monitoreadas
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Total de productos únicos
            cursor.execute("SELECT COUNT(*) AS cnt FROM products;")
            total_products = cursor.fetchone()["cnt"]

            # Total de ofertas verdaderamente ACTIVAS en el radar (Hallazgo B de Auditoría 4)
            cursor.execute("SELECT COUNT(*) AS cnt FROM tracked_deals WHERE status = 'ACTIVE';")
            active_cnt = cursor.fetchone()["cnt"]

            # total_glitches refleja ESTRICTAMENTE las ofertas vivas en este instante
            total_glitches = active_cnt

            if active_cnt > 0:
                cursor.execute("SELECT COALESCE(SUM(savings_clp), 0.0) AS total_savings FROM tracked_deals WHERE status = 'ACTIVE';")
                accumulated_savings = float(cursor.fetchone()["total_savings"])

                cursor.execute("SELECT COUNT(*) AS cnt FROM tracked_deals WHERE status = 'ACTIVE' AND severity = 'CRITICO';")
                critical_glitches = cursor.fetchone()["cnt"]

                cursor.execute("SELECT COUNT(*) AS cnt FROM tracked_deals WHERE status = 'ACTIVE' AND severity = 'ALTO';")
                high_glitches = cursor.fetchone()["cnt"]
            else:
                accumulated_savings = 0.0
                critical_glitches = 0
                high_glitches = 0

            # Conteo histórico all-time independiente
            cursor.execute("SELECT COUNT(*) AS cnt FROM glitch_alerts;")
            historical_alerts_total = cursor.fetchone()["cnt"]

            cursor.execute("SELECT COUNT(DISTINCT product_id) AS cnt FROM glitch_alerts;")
            historical_distinct_glitches = cursor.fetchone()["cnt"]

            # Tiendas monitoreadas
            cursor.execute("SELECT COUNT(DISTINCT store_id) AS cnt FROM products;")
            active_stores = cursor.fetchone()["cnt"]

            # Registros históricos totales
            cursor.execute("SELECT COUNT(*) AS cnt FROM price_history;")
            total_history_records = cursor.fetchone()["cnt"]

            # Conteo de ofertas comerciales moderadas (40% - 64%)
            cursor.execute("""
                SELECT COUNT(*) AS cnt FROM products
                WHERE normal_price > 0 AND current_price < normal_price
                  AND (((normal_price - current_price) / normal_price) * 100) >= 40.0
                  AND (((normal_price - current_price) / normal_price) * 100) < 65.0;
            """)
            moderate_deals = cursor.fetchone()["cnt"]

        return {
            "total_products": total_products,
            "total_glitches": total_glitches,
            "active_glitches": active_cnt,
            "historical_alerts_total": historical_alerts_total,
            "historical_distinct_glitches": historical_distinct_glitches,
            "moderate_deals": moderate_deals,
            "accumulated_savings_clp": accumulated_savings,
            "savings_clp": accumulated_savings,
            "critical_glitches": critical_glitches,
            "high_glitches": high_glitches,
            "active_stores": active_stores,
            "total_history_records": total_history_records,
        }

    def publish_feed_offer(
        self,
        kind: str,
        product_id: str,
        store_id: str,
        best_price: float,
        discount_pct: float,
        payload: Dict[str, Any],
    ) -> Optional[int]:
        """
        Publica una oferta en el canal si es nueva: el producto nunca se publicó, ahora está más barato que en
        sus publicaciones, o volvió a bajar después de haber subido. Retorna el id de la publicación, o None si
        ya estaba publicada a este precio (o a uno menor) y no corresponde repetirla.
        """
        # El mismo producto puede llegar con IDs distintos según la fuente o el formato de una
        # versión anterior: se identifica también por su URL sin parámetros.
        raw_url = payload.get("url") or (payload.get("product") or {}).get("url") or ""
        url_key = str(raw_url).split("?")[0].split("#")[0].rstrip("/").lower() or None
        # Las variantes de un producto (tallas, colores, tonos) llegan con IDs y URLs distintos
        # pero el mismo título: se publican una sola vez por tienda.
        raw_title = payload.get("title") or (payload.get("product") or {}).get("title") or ""
        title_norm = " ".join(str(raw_title).lower().split())
        title_key = f"{store_id}|{title_norm}" if title_norm else None
        with self.get_connection() as conn:
            cursor = conn.cursor()
            self._begin_write(conn)
            cursor.execute(
                "SELECT best_price, received_at, product_id, url_key, backing FROM offer_feed WHERE product_id = ? "
                "OR (url_key IS NOT NULL AND url_key = ?) OR (title_key IS NOT NULL AND title_key = ?);",
                (product_id, url_key, title_key),
            )
            rows = cursor.fetchall()
            backing = None
            if rows and all(r["product_id"] != product_id and not r["backing"] for r in rows):
                # Otra talla o color que quedó sin confirmar no tapa a esta si su propia baja está comprobada
                backing = self._backing_for_post(product_id, store_id, raw_title, best_price, kind)
                rows = [] if backing["source"] else rows
            previous = [(float(r["best_price"]), str(r["received_at"])) for r in rows]
            if previous:
                # Solo es una oferta nueva si baja al menos 2% y $1.000 respecto de sus publicaciones vigentes:
                # las anteriores a la última vez que el precio estuvo alto ya son otra baja
                since = self._last_high(conn, product_id, best_price)
                blocking = [p for p, at in previous if since is None or at >= since]
                if blocking and (best_price > min(blocking) * 0.98 or min(blocking) - best_price < 1000):
                    return None
                own = [p for p, r in zip(previous, rows) 
                       if r["product_id"] == product_id or (url_key and r["url_key"] == url_key)]
                lowest, lowest_at = min(own, default=(best_price, ""))
                if lowest < best_price * 0.98:
                    payload = dict(payload, previous_low={"price": lowest, "at": lowest_at})
            backing = backing or self._backing_for_post(product_id, store_id, raw_title, best_price, kind)
            if backing.get("since"):
                payload = dict(payload, dropped_at=backing["since"])   # pudo bajar días antes de que la publicáramos
            received_at = datetime.now(timezone.utc).isoformat()
            cursor.execute("""
                INSERT INTO offer_feed (kind, product_id, store_id, best_price, discount_pct, received_at, payload, url_key, title_key,
                                        shelf, backing, backing_price, backing_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (kind, product_id, store_id, float(best_price), float(discount_pct), received_at,
                  json.dumps(payload, ensure_ascii=False, default=str), url_key, title_key,
                  shelf_category(raw_title, store_id), *self._backing_columns(backing)))
            conn.commit()
            return int(cursor.lastrowid)

    def _backing_for_post(self, product_id: str, store_id: str, title: str, best_price: float, kind: str) -> Dict[str, Any]:
        try:
            return self.find_backing(product_id, store_id, title, float(best_price), kind=kind) or {"source": ""}
        except sqlite3.Error as exc:
            logger.warning("No se pudo revisar el respaldo de %s: %s", product_id, exc)
            return {"source": None}   # queda para review_missing_backing

    @staticmethod
    def _backing_columns(backing: Optional[Dict[str, Any]]) -> tuple:
        backing = backing or {"source": ""}
        return backing["source"], backing.get("price"), backing.get("count")

    @staticmethod
    def _last_high(conn: sqlite3.Connection, product_id: str, best_price: float) -> Optional[str]:
        """
        Desde cuándo una publicación cuenta como repetida: la última vez que el producto estuvo bastante más caro
        (REPOST_MIN_RISE). None si no lo vimos subir. Las de las últimas REPOST_COOLDOWN_HOURS cuentan siempre,
        para que un precio que sube y baja en el día no llene el canal.
        """
        from glitchhunter_ai.config import REPOST_COOLDOWN_HOURS, REPOST_MIN_RISE

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rows = conn.execute(
            "SELECT price, timestamp FROM price_history WHERE product_id = ? AND timestamp >= ? ORDER BY timestamp;",
            (product_id, history_start(now)),
        ).fetchall()
        high = last_sustained_high(PriceDatabase._comparable_prices(conn, product_id, rows), best_price * (1 + REPOST_MIN_RISE / 100.0))
        if high is None:
            return None
        cooldown = now - timedelta(hours=REPOST_COOLDOWN_HOURS)
        return min(high, cooldown).isoformat()

    def find_backing(
        self, product_id: str, store_id: str, title: str, best: float,
        published: Optional[datetime] = None, use_market: bool = True, kind: str = "deal",
    ) -> Optional[Dict[str, Any]]:
        """
        Respaldo real de un precio: {'source': 'historial'|'mercado', 'price', 'count'} o None.
        - historial: bastante bajo el precio habitual de los 30 días previos a la baja, visto al menos BACKED_MIN_DAYS
          (BACKED_NEW_MIN_DAYS si lo conocemos hace poco; un error de precio dura horas y su caída es enorme: le basta
          ERROR_BACKED_MIN_DAYS). `since` dice cuándo bajó;
        - mercado: bastante bajo la otra tienda más barata que tiene el mismo producto (mínimo 2 tiendas).
        """
        from glitchhunter_ai.config import BACKED_MIN_DAYS, BACKED_NEW_MIN_DAYS, ERROR_BACKED_MIN_DAYS
        from glitchhunter_ai.core.model_extractor import extract_model_code

        published = published or datetime.now(timezone.utc).replace(tzinfo=None)
        with self.get_connection() as conn:
            usual = self._usual_price(conn, product_id, published, best)
        min_days = ERROR_BACKED_MIN_DAYS if kind == "glitch" else BACKED_MIN_DAYS
        if usual and usual["days"] < min_days + 1:
            min_days = min(min_days, BACKED_NEW_MIN_DAYS)
        if usual and usual["seen"] >= min_days and is_backed(best, usual["price"]):
            found = {"source": "historial", "price": usual["price"], "count": int(usual["days"] + 0.5)}
            return {**found, "since": usual["since"].isoformat()} if usual["since"] else found
        if not use_market:
            return None
        from glitchhunter_ai.core.pipeline import PART_RE, REFURBISHED_RE

        code = extract_model_code(title)
        if not code or PART_RE.search(title) or REFURBISHED_RE.search(title):
            return None
        market = self.find_local_cross_store_reference(code, store_id, title=title)
        cheapest = float((market or {}).get("cheapest_price") or 0)
        # Mucho menos de la mitad que en cualquier otra tienda, sin haberlo visto bajar: suele ser otro producto
        if is_backed(best, cheapest) and best >= cheapest * 0.4:
            return {"source": "mercado", "price": cheapest, "count": int(market["stores_count"])}
        return None

    @staticmethod
    def _usual_price(conn: sqlite3.Connection, product_id: Any, published: datetime, best: float) -> Optional[Dict[str, Any]]:
        """Precio habitual del producto antes de que bajara a `best` (ver usual_before_drop)."""
        # La lectura que originó la publicación se guarda minutos antes: no es historial previo
        until = published - timedelta(minutes=15)
        rows = conn.execute(
            "SELECT price, timestamp FROM price_history WHERE product_id = ? AND timestamp >= ? AND timestamp < ? "
            "AND price > 0 ORDER BY timestamp;",
            # Hasta 30 días rebajado, más los 30 anteriores
            (product_id, history_start(published - timedelta(days=HISTORY_WINDOW_DAYS)), until.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchall()
        return usual_before_drop(PriceDatabase._comparable_prices(conn, product_id, rows), best, until)

    def recent_high(self, product_id: str) -> float:
        """El precio más alto de los últimos dos meses: sin él no hay baja que revisar."""
        start = history_start(datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=HISTORY_WINDOW_DAYS))
        with self.get_connection() as conn:
            row = conn.execute("SELECT MAX(price) FROM price_history WHERE product_id = ? AND timestamp >= ?;",
                               (product_id, start)).fetchone()
        return float(row[0] or 0)

    def confirm_feed_offer(self, product_id: str, best_price: float, backing: Dict[str, Any]) -> bool:
        """
        Pasa a la portada una publicación vigente que esperaba respaldo. True si el producto ya está publicado a este
        precio (con o sin cambios), así que no hay que volver a publicarlo.
        """
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT id, best_price, COALESCE(backing, '') FROM offer_feed WHERE product_id = ? AND status = 'active';",
                (product_id,)).fetchall()
            same = [r for r in rows if abs(float(r[1]) - best_price) <= best_price * 0.02]
            if same and not any(r[2] for r in same):
                conn.execute("UPDATE offer_feed SET backing = ?, backing_price = ?, backing_count = ?, "
                             "payload = json_set(payload, '$.dropped_at', ?) WHERE id = ?;",
                             (*self._backing_columns(backing), backing.get("since"), max(r[0] for r in same)))
                conn.commit()
        return bool(same)

    def _save_backing(self, results: List[tuple]) -> None:
        """results = [(id de publicación, respaldo o None)]"""
        with self.get_connection() as conn:
            conn.executemany(
                "UPDATE offer_feed SET backing = ?, backing_price = ?, backing_count = ? WHERE id = ?;",
                [(*self._backing_columns(b), i) for i, b in results],
            )
            conn.commit()

    def review_missing_backing(self, limit: int = 1000) -> int:
        """Revisa el respaldo de publicaciones vigentes de versiones anteriores, de la más nueva a la más antigua."""
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT id, kind, product_id, store_id, best_price, received_at, "
                "COALESCE(json_extract(payload, '$.title'), json_extract(payload, '$.product.title'), '') AS title FROM offer_feed "
                "WHERE backing IS NULL AND status = 'active' ORDER BY id DESC LIMIT ?;", (int(limit),),
            ).fetchall()
        recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
        results = []
        for r in rows:
            published = parse_utc(r["received_at"]) or recent
            # Los precios de otras tiendas son los de hoy: no sirven para juzgar una publicación antigua
            results.append((r["id"], self.find_backing(
                r["product_id"], r["store_id"], r["title"], float(r["best_price"]), published, use_market=published >= recent,
                kind=r["kind"],
            )))
        self._save_backing(results)
        return len(results)

    def _refresh_shelves(self) -> None:
        """Clasifica las publicaciones guardadas: todas si cambiaron las reglas de core/shelves.py, o las que falten."""
        current = self.get_state("shelf_version") == str(SHELF_VERSION)
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT id, store_id, COALESCE(json_extract(payload, '$.title'), json_extract(payload, '$.product.title'), '') "
                f"FROM offer_feed {'WHERE shelf IS NULL' if current else ''};").fetchall()
            if rows:
                shelves = [(shelf_category(title, store), i) for i, store, title in rows]
                self._begin_write(conn)
                conn.executemany("UPDATE offer_feed SET shelf = ? WHERE id = ?;", shelves)
                conn.commit()
        if not current:
            self.set_state("shelf_version", str(SHELF_VERSION))

    @staticmethod
    def _feed_filters(
        min_discount: float = 0.0, kind: Optional[str] = None, stores: Optional[List[str]] = None, verified_only: bool = False,
        active_only: bool = False, max_price: float = 0.0, category: Optional[str] = None,
    ) -> Tuple[List[str], List[Any]]:
        # Las retiradas (no eran rebajas reales) no se muestran en el canal
        where, params = ["COALESCE(expired_reason, '') != 'withdrawn'"], []
        if min_discount > 0:
            where.append("discount_pct >= ?")
            params.append(float(min_discount))
        if kind in ("glitch", "deal"):
            where.append("kind = ?")
            params.append(kind)
        if stores:
            where.append(f"store_id IN ({','.join('?' for _ in stores)})")
            params.extend(stores)
        if active_only:
            where.append("status = 'active'")
        if verified_only:
            where.append("backing > ''")
        if max_price > 0:
            where.append("best_price <= ?")
            params.append(float(max_price))
        if category:
            where.append("shelf = ?")
            params.append(category.lower())
        return where, params

    def get_feed_outline(self, scan: int = 30000, **filters: Any) -> List[Dict[str, Any]]:
        """Lo justo de cada publicación para ordenar la portada (core/home_rank.py). Filtros: los de `_feed_filters`."""
        where, params = self._feed_filters(**filters)

        def field(name: str) -> str:
            return f"COALESCE(json_extract(payload, '$.{name}'), json_extract(payload, '$.product.{name}'))"

        with self.get_connection() as conn:
            return [dict(r) for r in conn.execute(f"""
                SELECT id, kind, store_id, best_price, discount_pct, received_at, shelf, backing_price, {field('title')} AS title,
                       {field('brand')} AS brand, json_extract(payload, '$.dropped_at') AS dropped_at
                FROM offer_feed WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?;
            """, params + [int(scan)])]

    def get_feed(
        self,
        after_id: int = 0,
        limit: int = 300,
        min_discount: float = 0.0,
        kind: Optional[str] = None,
        stores: Optional[List[str]] = None,
        verified_only: bool = False,
        active_only: bool = False,
        before_id: int = 0,
        diversify_initial: bool = False,
        balanced: bool = False,
        max_price: float = 0.0,
        category: Optional[str] = None,
        ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Publicaciones del canal, de la más reciente a la más antigua; con after_id, solo las posteriores.
        Los filtros (descuento mínimo, tipo, tiendas, verified_only, active_only, before_id) permiten traer
        publicaciones específicas u ordenar la carga inicial con cuota garantizada de glitches activos.
        Con `balanced` el límite se reparte entre las tiendas (lo más nuevo y lo más rebajado de cada una): las que
        publican cientos de ofertas de una vez no dejan fuera a las demás. Con `ids`, solo esas.
        """
        where, params = self._feed_filters(min_discount, kind, stores, verified_only, active_only, max_price, category)
        where.append("id > ?")
        params.append(int(after_id))
        if before_id > 0:
            where.append("id < ?")
            params.append(int(before_id))
        if ids is not None:
            where.append("id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps([int(i) for i in ids]))
        base_sql = """
            SELECT id, kind, product_id, store_id, best_price, discount_pct, received_at, payload,
                   status, expired_reason, status_changed_at, price_now, backing, backing_price, backing_count, shelf
            FROM offer_feed
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if balanced:
                # Lo que bajó de verdad, no lo que dice la tienda
                drop = ("CASE WHEN backing_price > best_price THEN (backing_price - best_price) * 100.0 / backing_price "
                        "ELSE discount_pct END")
                cursor.execute(f"""
                    {base_sql} WHERE id IN (
                        SELECT id FROM (
                            SELECT id, ROW_NUMBER() OVER (PARTITION BY store_id ORDER BY id DESC) AS newest,
                                   ROW_NUMBER() OVER (PARTITION BY store_id ORDER BY {drop} DESC, id DESC) AS deepest
                            FROM offer_feed WHERE {' AND '.join(where)}
                        ) ORDER BY MIN(newest, deepest), id DESC LIMIT ?
                    ) ORDER BY id DESC;
                """, params + [int(limit)])
            else:
                cursor.execute(
                    f"{base_sql} WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?;",
                    params + [int(limit)],
                )
            main_rows = [dict(r) for r in cursor.fetchall()]

            if (
                diversify_initial
                and after_id == 0
                and before_id == 0
                and kind is None
                and not stores
                and limit >= 20
            ):
                glitch_quota = min(60, max(10, int(limit) // 5))
                g_where = where + ["kind = 'glitch'", "status = 'active'"]
                cursor.execute(
                    f"{base_sql} WHERE {' AND '.join(g_where)} ORDER BY id DESC LIMIT ?;",
                    params + [glitch_quota],
                )
                glitch_rows = [dict(r) for r in cursor.fetchall()]
                seen_ids = {r["id"] for r in main_rows}
                extra_glitches = [g for g in glitch_rows if g["id"] not in seen_ids]
                if extra_glitches:
                    keep_main = max(0, int(limit) - len(extra_glitches))
                    main_rows = main_rows[:keep_main] + extra_glitches
                    main_rows.sort(key=lambda r: int(r["id"]), reverse=True)

            posts = []
            for post in main_rows:
                post["payload"] = json.loads(post["payload"])
                posts.append(post)
            return posts

    def get_feed_counts(
        self, kind: Optional[str] = None, verified_only: bool = False, active_only: bool = False,
    ) -> Dict[str, Dict[str, int]]:
        """Publicaciones por tienda y por categoría con esos filtros."""
        where, params = ["COALESCE(expired_reason, '') != 'withdrawn'"], []
        if kind in ("glitch", "deal"):
            where.append("kind = ?")
            params.append(kind)
        if active_only:
            where.append("status = 'active'")
        if verified_only:
            where.append("backing > ''")
        stores: Dict[str, int] = {}
        categories: Dict[str, int] = {}
        with self.get_connection() as conn:
            for store, category, n in conn.execute(
                "SELECT store_id, shelf, COUNT(DISTINCT product_id) FROM offer_feed "
                f"WHERE {' AND '.join(where)} GROUP BY 1, 2;", params,
            ):
                stores[store] = stores.get(store, 0) + n
                if category:
                    categories[category] = categories.get(category, 0) + n
        return {"stores": stores, "categories": categories}

    def demote_feed_glitches(self, rows: List[Dict[str, Any]]) -> int:
        """Pasa a oferta publicaciones de error de precio: rows = [{id, discount_pct, payload (de oferta)}]."""
        with self.get_connection() as conn:
            conn.executemany(
                "UPDATE offer_feed SET kind = 'deal', discount_pct = ?, payload = ? WHERE id = ? AND kind = 'glitch';",
                [(r["discount_pct"], json.dumps(r["payload"], ensure_ascii=False, default=str), r["id"]) for r in rows],
            )
            conn.commit()
        return len(rows)

    def withdraw_feed_offers(self, feed_ids: List[int]) -> int:
        """Retira publicaciones que nunca fueron una rebaja real: dejan de mostrarse y no se reactivan."""
        ids = sorted({int(i) for i in feed_ids})
        if not ids:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany(
                "UPDATE offer_feed SET status = 'expired', expired_reason = 'withdrawn', status_changed_at = ? WHERE id = ?;",
                [(now_iso, i) for i in ids],
            )
            conn.commit()
        return len(ids)

    def refresh_feed_statuses(self, not_seen_hours: float = 24.0, max_age_days: float = 30.0) -> int:
        """
        Revisa la vigencia de las publicaciones del canal contra el último precio visto de cada producto:
        - 'price_up': ahora cuesta más que en la publicación (al menos 2% y $1.000);
        - 'out_of_stock': el último escaneo lo vio sin stock;
        - 'no_discount': (ofertas) la tienda ya no muestra precio tachado sobre el precio actual;
        - 'not_seen': ningún escaneo lo ha visto en `not_seen_hours` (puede seguir o no: sin confirmar);
        - 'stable_price': lleva más de `max_age_days` publicada a ese precio: ya es su precio normal.
        Si vuelve a estar al precio publicado (o menos) y con stock, la publicación vuelve a 'active'.
        Las publicaciones retiradas ('withdrawn': nunca fueron una rebaja real) no se revisan más.
        Retorna cuántas publicaciones cambiaron.
        """
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        stale_cutoff = (now - timedelta(hours=not_seen_hours)).strftime("%Y-%m-%d %H:%M:%S")
        oldest = (now - timedelta(days=max_age_days)).isoformat()
        changed = 0
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT f.id, f.kind, f.best_price, f.status, f.expired_reason, f.price_now, f.received_at,
                       p.current_price, p.card_price, p.normal_price, p.in_stock, p.last_updated,
                       CASE WHEN f.kind = 'deal' AND p.current_price >= p.normal_price * 0.98
                            THEN json_extract(f.payload, '$.evidence_source') END AS evidence
                FROM offer_feed f
                JOIN products p ON p.id = f.product_id
                WHERE COALESCE(f.expired_reason, '') != 'withdrawn';
            """)
            updates = []
            price_only_updates = []
            for r in cursor.fetchall():
                current = float(r["current_price"] or 0.0)
                card = r["card_price"]
                best_now = float(card) if card and 0 < float(card) < current else current
                posted = float(r["best_price"])
                if r["in_stock"] is not None and int(r["in_stock"]) == 0:
                    status, reason = "expired", "out_of_stock"
                elif best_now > posted * 1.02 and best_now - posted >= 1000:
                    status, reason = "expired", "price_up"
                elif (
                    r["kind"] == "deal" and float(r["normal_price"] or 0) > 0
                    and best_now >= float(r["normal_price"]) * 0.98
                    # Medida contra el historial o el mercado, la baja vale aunque la tienda no la anuncie
                    and r["evidence"] not in ("historial_30d", "mercado")
                ):
                    status, reason = "expired", "no_discount"
                elif str(r["last_updated"] or "") < stale_cutoff:
                    status, reason = "expired", "not_seen"
                elif str(r["received_at"]) < oldest:
                    status, reason = "expired", "stable_price"
                else:
                    status, reason = "active", None
                price_changed = r["price_now"] is None or abs(float(r["price_now"]) - best_now) >= 1
                if status != r["status"] or reason != r["expired_reason"] or (status == "expired" and price_changed):
                    updates.append((status, reason, now_iso, best_now, r["id"]))
                elif price_changed:
                    # Precio actual al día, sin marcar cambio de estado (en lote al final)
                    price_only_updates.append((best_now, r["id"]))
            if price_only_updates:
                cursor.executemany("UPDATE offer_feed SET price_now = ? WHERE id = ?;", price_only_updates)
            if updates:
                cursor.executemany("""
                    UPDATE offer_feed SET status = ?, expired_reason = ?, status_changed_at = ?, price_now = ?
                    WHERE id = ?;
                """, updates)
                changed = len(updates)
            conn.commit()
        return changed

    def offers_to_recheck(
        self, stores: Sequence[str], unseen_hours: float = 16.0, recover_days: float = 4.0, limit: int = 1000,
    ) -> List[Dict[str, Any]]:
        """
        Publicaciones de esas tiendas que hay que releer en su ficha: las vigentes que ninguna lectura ha visto en
        `unseen_hours` (vencerían a las 24 h) y las que vencieron por eso mismo hace poco. Van primero las vigentes, y
        entre ellas las de la portada (con respaldo).
        """
        stores = [str(s).lower() for s in stores]
        if not stores:
            return []
        now = datetime.now(timezone.utc)
        unseen = (now - timedelta(hours=unseen_hours)).strftime("%Y-%m-%d %H:%M:%S")
        oldest = (now - timedelta(days=recover_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            return [dict(r) for r in conn.execute(f"""
                SELECT f.product_id, f.store_id, p.url, MAX(f.status = 'active') AS is_active
                FROM offer_feed f JOIN products p ON p.id = f.product_id
                WHERE f.store_id IN ({','.join('?' for _ in stores)}) AND p.last_updated < ? AND p.url > ''
                  AND (f.status = 'active' OR (f.expired_reason = 'not_seen' AND p.last_updated >= ?))
                GROUP BY f.product_id ORDER BY is_active DESC, MAX(f.backing > '') DESC, MAX(f.id) DESC LIMIT ?;
            """, [*stores, unseen, oldest, int(limit)])]

    def mark_out_of_stock(self, product_ids: Sequence[str]) -> int:
        """Productos que la tienda confirmó sin stock (dejaron de estar entre los disponibles)."""
        with self.get_connection() as conn:
            conn.executemany("UPDATE products SET in_stock = 0 WHERE id = ?;", [(i,) for i in product_ids])
            conn.commit()
        return len(product_ids)

    def note_lap(self, store_id: str, sweep: str, now: Optional[datetime] = None) -> None:
        """
        Registra una vuelta completa a un recorrido por descuento. Desde la segunda seguida, el tramo está "cubierto": un
        producto que aparezca después no tenía esa rebaja. Tras LAP_MAX_GAP_HOURS sin vueltas se empieza de nuevo.
        """
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        previous = self.get_state(f"lap:{store_id}:{sweep}")
        lap = json.loads(previous) if previous else {}
        if not lap or now - datetime.strptime(lap["last"], "%Y-%m-%d %H:%M:%S") > timedelta(hours=LAP_MAX_GAP_HOURS):
            lap = {"since": None}
        elif not lap["since"]:
            lap["since"] = stamp
        lap["last"] = stamp
        self.set_state(f"lap:{store_id}:{sweep}", json.dumps(lap))

    @staticmethod
    def _covered_since(conn: sqlite3.Connection) -> Dict[Tuple[str, str], str]:
        """Desde cuándo está cubierto cada recorrido: {(tienda, recorrido): fecha}."""
        covered = {}
        for key, value in conn.execute("SELECT key, value FROM radar_state WHERE key LIKE 'lap:%';"):
            since = json.loads(value).get("since")
            if since:
                covered[tuple(key.split(":", 2)[1:])] = since
        return covered

    def last_read_by_store(self) -> Dict[str, str]:
        """Fecha (UTC) de la última lectura guardada de cada tienda."""
        with self.get_connection() as conn:
            return {r[0]: r[1] for r in conn.execute(
                "SELECT store_id, MAX(last_updated) FROM products GROUP BY store_id;") if r[1]}

    def get_feed_status_changes(self, since: Optional[str] = None) -> List[Dict[str, Any]]:
        """Publicaciones cuyo estado cambió después de `since` (ISO). Sin `since`, las expiradas."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if since:
                cursor.execute("""
                    SELECT id, status, expired_reason, status_changed_at, price_now FROM offer_feed
                    WHERE status_changed_at IS NOT NULL AND status_changed_at > ? ORDER BY status_changed_at;
                """, (since,))
            else:
                cursor.execute("""
                    SELECT id, status, expired_reason, status_changed_at, price_now FROM offer_feed
                    WHERE status = 'expired'
                    ORDER BY id DESC LIMIT 500;
                """)
            return [dict(r) for r in cursor.fetchall()]

    def get_feedback_counts(self, deal_ids: List[str]) -> Dict[str, Dict[str, int]]:
        """Votos 👍/👎 por id de oferta (alert_id o product_id)."""
        ids = [d for d in dict.fromkeys(deal_ids) if d]
        if not ids:
            return {}
        with self.get_connection() as conn:
            cursor = conn.cursor()
            marks = ",".join("?" for _ in ids)
            cursor.execute(f"""
                SELECT deal_id,
                       SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END) AS ups,
                       SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END) AS downs
                FROM deal_feedback WHERE deal_id IN ({marks}) GROUP BY deal_id;
            """, ids)
            return {r["deal_id"]: {"up": r["ups"] or 0, "down": r["downs"] or 0} for r in cursor.fetchall()}

    def offer_exists(self, deal_id: str) -> bool:
        """True si el id corresponde a una alerta, un producto del catálogo o una publicación del canal."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT 1 FROM tracked_deals WHERE alert_id = ? OR product_id = ?
                UNION SELECT 1 FROM products WHERE id = ?
                UNION SELECT 1 FROM offer_feed WHERE product_id = ?
                LIMIT 1;
            """, (deal_id, deal_id, deal_id, deal_id))
            return cursor.fetchone() is not None

    def get_commercial_deals(
        self,
        min_discount: float = 40.0,
        max_discount: float = 65.0,
        limit: int = 100,
        store_id: Optional[str] = None,
        max_age_hours: Optional[float] = None,
        min_savings: float = 0.0,
        unpublished_only: bool = False,
        title_terms: Optional[List[str]] = None,
        include_reposts: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Retorna ofertas comerciales moderadas (ej: 40% a 64% de descuento)
        provenientes del catálogo de productos monitoreados.
        Permite al usuario explorar descuentos atractivos pero no anómalos.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT 
                    p.id AS product_id,
                    p.store_id,
                    p.title,
                    p.brand,
                    p.seller,
                    p.category,
                    p.url,
                    p.image_url,
                    p.current_price,
                    p.card_price,
                    p.normal_price,
                    ROUND(((p.normal_price - (CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END)) / p.normal_price) * 100, 1) AS discount_pct,
                    ROUND(p.normal_price - (CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END), 0) AS savings_clp,
                    p.last_updated AS timestamp
                FROM products p
                WHERE p.normal_price > 0 
                  AND (CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END) < p.normal_price
                  AND (p.in_stock IS NULL OR p.in_stock = 1)
                  AND (((p.normal_price - (CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END)) / p.normal_price) * 100) >= ?
                  AND (((p.normal_price - (CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END)) / p.normal_price) * 100) < ?
            """
            params: list[Any] = [float(min_discount), float(max_discount)]
            if max_age_hours is not None:
                # Un producto que no aparece en los escaneos recientes puede ya no estar en oferta
                cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).strftime("%Y-%m-%d %H:%M:%S")
                query += " AND p.last_updated >= ?"
                params.append(cutoff)
            if store_id and store_id != "all":
                query += " AND LOWER(p.store_id) = ?"
                params.append(store_id.lower())
            if min_savings > 0:
                query += " AND (p.normal_price - (CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END)) >= ?"
                params.append(float(min_savings))
            if title_terms:
                # Solo productos cuyo título contiene alguno de los términos (Apple, watchlist)
                query += " AND (" + " OR ".join("LOWER(p.title) LIKE ?" for _ in title_terms) + ")"
                params.extend(f"%{t.lower()}%" for t in title_terms)
            if unpublished_only and not include_reposts:
                query += f""" AND NOT EXISTS (SELECT 1 FROM offer_feed f
                                             WHERE f.product_id = p.id AND f.best_price <= {self._BEST_SQL})"""
            elif unpublished_only:
                # Para el canal: solo productos sin publicación a este precio o a uno menor, salvo que después
                # de publicarlos el precio haya subido y vuelto a bajar (publish_feed_offer decide si corresponde)
                from glitchhunter_ai.config import REPOST_COOLDOWN_HOURS, REPOST_MIN_RISE

                recent = (datetime.now(timezone.utc) - timedelta(hours=REPOST_COOLDOWN_HOURS)).isoformat()
                # Basta mirar su última publicación: si el precio subió después de ella, también subió tras las anteriores
                posted = f"FROM offer_feed f WHERE f.product_id = p.id AND f.best_price <= {self._BEST_SQL}"
                query += f""" AND (NOT EXISTS (SELECT 1 {posted}) OR EXISTS (
                    SELECT 1 FROM (SELECT MAX(f.received_at) AS last_post {posted}) lp
                    WHERE lp.last_post < ? AND (
                        SELECT COUNT(*) FROM price_history h WHERE h.product_id = p.id
                        AND h.timestamp > REPLACE(SUBSTR(lp.last_post, 1, 19), 'T', ' ')
                        AND h.price >= {self._BEST_SQL} * ?) >= 2))"""
                params.extend([recent, 1 + REPOST_MIN_RISE / 100.0])
            query += " ORDER BY discount_pct DESC LIMIT ?;"
            params.append(int(limit))

            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()
            results = []
            for row in rows:
                item = dict(row)
                results.append(item)
            return results

    # El precio "antes" que muestra la tienda, también donde no sirve de referencia porque lo infla en todo el catálogo
    _ANNOUNCED_SQL = "MAX(p.normal_price, COALESCE(p.list_price, 0))"
    _BEST_SQL = "(CASE WHEN p.card_price > 0 AND p.card_price < p.current_price THEN p.card_price ELSE p.current_price END)"

    def get_store_offers(
        self, min_discount: float, stores: Optional[List[str]] = None, max_price: float = 0.0,
        limit: int = 1000, max_age_hours: float = 24.0,
    ) -> Dict[str, Any]:
        """
        Todo lo que las tiendas anuncian ahora con `min_discount` % o más, esté o no publicado en el canal.
        Retorna {'offers', 'by_store'}. Cada oferta trae `story`: qué dice nuestro historial de ese precio. Las
        rebajas ya comprobadas entran primero; el resto se reparte entre las tiendas, de mayor a menor descuento.
        `by_store` cuenta todo lo que hay en cada tienda, sin el límite ni el filtro de tiendas.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        off = f"(({self._ANNOUNCED_SQL} - {self._BEST_SQL}) * 100.0 / {self._ANNOUNCED_SQL})"
        where = ["p.last_updated >= ?", "p.normal_price > 0", "p.current_price > 0",
                 "(p.in_stock IS NULL OR p.in_stock = 1)", f"ROUND({off}) >= ?"]   # redondeado, como lo muestran las tiendas: 79,5% es -80%
        params: List[Any] = [(now - timedelta(hours=max_age_hours)).strftime("%Y-%m-%d %H:%M:%S"), float(min_discount)]
        if max_price > 0:
            where.append(f"{self._BEST_SQL} <= ?")
            params.append(float(max_price))
        with self.get_connection() as conn:
            by_store = {r[0]: r[1] for r in conn.execute(
                f"SELECT p.store_id, COUNT(*) FROM products p WHERE {' AND '.join(where)} GROUP BY p.store_id;", params)}
            if stores:
                where.append(f"p.store_id IN ({','.join('?' for _ in stores)})")
                params.extend(stores)
            rows = [dict(r) for r in conn.execute(f"""
                WITH backed AS (SELECT DISTINCT product_id FROM offer_feed WHERE backing > '' AND status = 'active'),
                offers AS (
                    SELECT p.rowid AS row_id, p.id AS product_id, p.store_id, p.title, p.brand, p.seller, p.category,
                           p.url, p.image_url, p.current_price, p.card_price, {self._ANNOUNCED_SQL} AS normal_price,
                           p.last_updated AS timestamp, {self._BEST_SQL} AS best_price, {off} AS discount_pct,
                           p.id IN (SELECT product_id FROM backed) AS is_backed
                    FROM products p WHERE {' AND '.join(where)}
                )
                SELECT *, ROW_NUMBER() OVER (PARTITION BY store_id ORDER BY discount_pct DESC, product_id) AS place
                FROM offers ORDER BY is_backed DESC, place, discount_pct DESC LIMIT ?;
            """, params + [int(limit)]).fetchall()]
            self._attach_stories(conn, rows, now)
        return {"offers": rows, "by_store": by_store}

    def _attach_stories(self, conn: sqlite3.Connection, rows: List[Dict[str, Any]], now: datetime) -> None:
        """Agrega a cada producto `story`: qué dice nuestro historial de su precio de hoy."""
        start = (now - timedelta(days=STORY_WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        covered = self._covered_since(conn)
        for row in rows:
            history = conn.execute(
                "SELECT price, timestamp FROM price_history WHERE product_id = ? AND timestamp >= ? AND price > 0 "
                "ORDER BY timestamp;", (row["product_id"], start),
            ).fetchall()
            samples = self._comparable_prices(conn, row["product_id"], history)
            row["story"] = price_story(samples, float(row["best_price"]), now)
            sweep = covered_sweep(row["store_id"], float(row["discount_pct"]), row["seller"])
            since = covered.get((row["store_id"], sweep)) if sweep else None
            if row["story"]["kind"] == "new" and since and history and str(history[0][1])[:19] > since:
                row["story"]["kind"] = "fresh"

    def outdated_ids(self, products: Sequence[ProductItem]) -> set:
        """IDs cuya lectura es más antigua que la guardada (p. ej. SoloTodo tras una lectura directa)."""
        seen_at = {p.id: self._normalize_utc_timestamp(p.timestamp) for p in products}
        ids, outdated = list(seen_at), set()
        with self.get_connection() as conn:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                rows = conn.execute(
                    f"SELECT id, last_updated FROM products WHERE id IN ({','.join('?' * len(chunk))})", chunk,
                ).fetchall()
                outdated.update(r[0] for r in rows if str(r[1] or "")[:19] > seen_at[r[0]])
        return outdated

    def get_best_prices(self, product_ids: List[str]) -> Dict[str, float]:
        """Mejor precio guardado (tarjeta o normal) de cada producto ya conocido."""
        out: Dict[str, float] = {}
        ids = list(dict.fromkeys(product_ids))
        with self.get_connection() as conn:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                rows = conn.execute(
                    f"SELECT p.id, {self._BEST_SQL} AS best FROM products p WHERE p.id IN ({','.join('?' * len(chunk))})",
                    chunk,
                ).fetchall()
                out.update({r[0]: float(r[1] or 0) for r in rows})
        return out

    def search_products(
        self, query: str, limit: int = 200, only_discounted: bool = False, sort: str = "deal",
    ) -> List[Dict[str, Any]]:
        """
        Busca en el catálogo guardado, sin importar mayúsculas, tildes ni plurales (ver core/search.py). Primero el
        producto y después sus accesorios; dentro de cada grupo, `sort`: 'deal' (lo que bajó de verdad y luego el %
        que anuncia la tienda) o 'price' (más barato). Cada resultado trae `relevance` y `story`.
        """
        asked = tokens(query)
        if len("".join(asked)) < 2:
            return []
        rows = self._search_rows(parse_query(query), asked, only_discounted)
        if not rows:
            rows = self._search_rows(parse_query(query, typing=True), asked, only_discounted)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        fresh = (now - timedelta(hours=SEARCH_FRESH_HOURS)).strftime("%Y-%m-%d %H:%M:%S")

        def order(r: Dict[str, Any]) -> tuple:
            place = (r["relevance"], str(r["last_updated"])[:19] < fresh)
            if sort == "price":
                return place + (r["best_price"], -r["discount_pct"])
            return place + (not r["is_backed"], -r["discount_pct"], r["best_price"])

        rows = sorted(rows, key=order)[:int(limit)]
        with self.get_connection() as conn:
            self._attach_stories(conn, rows, now)
        if sort != "price":   # sin rebaja no hay nada que confirmar
            rows.sort(key=lambda r: order(r)[:2] + (r["story"]["kind"] != "real",) + order(r)[2:])
        return rows

    def _search_rows(self, terms: List[Term], asked: List[str], only_discounted: bool) -> List[Dict[str, Any]]:
        best = self._BEST_SQL
        since = (datetime.now(timezone.utc) - timedelta(days=SEARCH_MAX_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        indexed = getattr(self, "_has_search_index", False)
        source = "product_search CROSS JOIN products p ON p.id = product_search.product_id" if indexed else "products p"
        where = ["product_search MATCH ?"] if indexed else []
        params: List[Any] = [fts_expression(terms)] if indexed else []
        where += ["(p.in_stock IS NULL OR p.in_stock = 1)", "p.current_price > 0", "p.last_updated >= ?"]
        params.append(since)
        if only_discounted:
            where.append(f"p.normal_price > {best}")
        with self.get_connection() as conn:
            found = conn.execute(f"""
                WITH backed AS (SELECT DISTINCT product_id FROM offer_feed WHERE backing > '' AND status = 'active')
                SELECT p.id AS product_id, p.store_id, p.title, p.category, p.url, p.image_url, p.seller,
                       p.current_price, p.card_price, p.normal_price, {best} AS best_price,
                       CASE WHEN p.normal_price > {best} AND p.normal_price > 0
                            THEN ROUND((p.normal_price - {best}) / p.normal_price * 100, 1) ELSE 0 END AS discount_pct,
                       p.last_updated, p.id IN (SELECT product_id FROM backed) AS is_backed
                FROM {source} WHERE {' AND '.join(where)};
            """, params).fetchall()
        rows = []
        for row in found:
            place = relevance(row["title"], terms, asked)
            if place is not None:
                rows.append({**dict(row), "relevance": place})
        return rows

    def mark_telegram_sent(self, alert_id: str) -> bool:
        """Marca una alerta como despachada por Telegram."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE glitch_alerts
                SET telegram_sent = 1
                WHERE id = ?;
            """, (alert_id,))
            return cursor.rowcount > 0

    def get_product(self, product_id: str) -> Optional[Dict[str, Any]]:
        """Obtiene un producto específico por su ID."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM products WHERE id = ?;", (product_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_price_history(self, product_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Retorna el historial cronológico de precios de un producto."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, product_id, price, timestamp
                FROM price_history
                WHERE product_id = ?
                ORDER BY timestamp DESC
                LIMIT ?;
            """, (product_id, limit))
            return [dict(row) for row in cursor.fetchall()]

    def attach_real_references(self, posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Agrega a cada publicación `real_reference`: el precio habitual que vimos en los 30 días
        anteriores a publicarla, o None si no hay al menos REAL_REFERENCE_MIN_DAYS de historial previo.
        """
        with self.get_connection() as conn:
            for post in posts:
                if "real_reference" in post:
                    continue
                post["real_reference"] = None
                published = parse_utc(post.get("received_at"))
                usual = self._usual_price(
                    conn, post.get("product_id"), published, float(post.get("best_price") or 0)) if published else None
                if usual and usual["days"] >= REAL_REFERENCE_MIN_DAYS:
                    post["real_reference"] = {"price": usual["price"], "days": int(usual["days"] + 0.5)}
        return posts

    def get_price_history_summary(self, product_id: str, days: int = 90) -> Dict[str, Any]:
        """
        Resume el historial de precios reales (medianas 30d/90d, mínimo 90d, MAD, días cubiertos
        y serie cronológica resumida para el dashboard).
        """
        from glitchhunter_ai.ai_detector.inflation_verifier import InflationVerifier

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT price, timestamp AS recorded_at
                FROM price_history
                WHERE product_id = ? AND timestamp >= ?
                ORDER BY timestamp ASC;
                """,
                (product_id, cutoff),
            )
            rows = [dict(r) for r in cursor.fetchall()]

        stats = InflationVerifier.compute_history_stats(rows)
        # Compactar puntos consecutivos con el mismo precio para no inflar payload JSON del gráfico
        points: List[Dict[str, Any]] = []
        for r in rows:
            p = float(r.get("price") or 0.0)
            if p <= 0.0:
                continue
            if not points or abs(points[-1]["price"] - p) >= 1.0 or r is rows[-1]:
                points.append({"price": p, "recorded_at": str(r.get("recorded_at") or "")})
        if len(points) > 120:
            step = max(1, len(points) // 120)
            points = points[::step] + ([points[-1]] if points[-1] != points[::step][-1] else [])
        stats["points"] = points
        return stats

    def get_store_inflation_stats(
        self,
        min_products: int = 25,
        threshold_ratio: float = 0.18,
        discount_cutoff: float = 65.0,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Mide empíricamente qué tiendas inflan precios de lista (MSRP) de forma crónica:
        proporción del catálogo con supuesto descuento >= 40%.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    LOWER(store_id) AS store_id,
                    COUNT(*) AS total,
                    SUM(
                        CASE
                            WHEN normal_price > 0 AND current_price > 0
                             AND (1.0 - (
                                    CASE WHEN card_price IS NOT NULL AND card_price > 0 AND card_price < current_price
                                         THEN card_price ELSE current_price END
                                 ) / normal_price) * 100.0 >= ?
                            THEN 1 ELSE 0
                        END
                    ) AS inflated_cnt
                FROM products
                GROUP BY LOWER(store_id);
                """,
                (float(discount_cutoff),),
            )
            out: Dict[str, Dict[str, Any]] = {}
            for r in cursor.fetchall():
                sid = str(r["store_id"] or "")
                total = int(r["total"] or 0)
                cnt = int(r["inflated_cnt"] or 0)
                ratio = round(cnt / total, 4) if total > 0 else 0.0
                out[sid] = {
                    "total": total,
                    "inflated_count": cnt,
                    "inflated_ratio": ratio,
                    "is_chronic_inflator": bool(total >= min_products and ratio >= threshold_ratio),
                }
            return out

    def get_inflated_sellers(self, min_products: int = 10, threshold_ratio: float = 0.8, discount_cutoff: float = 65.0) -> set:
        """
        Vendedores externos con casi todo a -65% o más: inflan el precio "antes" (un error de precio afecta a
        pocos productos). Retorna pares (tienda, vendedor) en minúsculas; la propia tienda no cuenta.
        """
        with self.get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT LOWER(p.store_id), LOWER(p.seller)
                FROM products p
                WHERE p.seller IS NOT NULL AND p.normal_price > 0 AND LOWER(p.seller) != LOWER(p.store_id)
                GROUP BY 1, 2
                HAVING COUNT(*) >= ?
                   AND AVG(CASE WHEN (1.0 - {self._BEST_SQL} / p.normal_price) * 100.0 >= ? THEN 1.0 ELSE 0.0 END) >= ?;
                """,
                (int(min_products), float(discount_cutoff), float(threshold_ratio)),
            ).fetchall()
        return {(r[0], r[1]) for r in rows}

    def clear_all(self) -> None:
        """Limpia todas las tablas (usado en tests y reseteos)."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM glitch_alerts;")
            cursor.execute("DELETE FROM price_history;")
            cursor.execute("DELETE FROM products;")

    # =========================================================================
    # MÉTODOS DE WATCHLIST (Seguimiento prioritario por palabras clave)
    # =========================================================================

    def get_state(self, key: str) -> Optional[str]:
        """Recupera un valor de estado persistente desde la tabla `radar_state`."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM radar_state WHERE key = ?;", (key,))
            row = cursor.fetchone()
            return str(row["value"]) if row else None

    def set_state(self, key: str, value: str) -> None:
        """Persiste un valor de estado en la tabla `radar_state`."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO radar_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at;
            """, (key, str(value), now_str))

    def add_watchlist_keyword(self, keyword: str, max_price: Optional[float] = None) -> bool:
        """Añade una palabra clave a la watchlist del usuario (opcionalmente con precio máximo)."""
        clean_kw = keyword.strip().lower()
        if not clean_kw:
            return False
        clean_max: Optional[float] = None
        if max_price is not None:
            try:
                val = float(max_price)
                if val > 0:
                    clean_max = val
            except (TypeError, ValueError):
                clean_max = None
        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "INSERT INTO watchlist (keyword, max_price) VALUES (?, ?);",
                    (clean_kw, clean_max),
                )
                return True
            except sqlite3.IntegrityError:
                if clean_max is not None:
                    cursor.execute(
                        "UPDATE watchlist SET max_price = ? WHERE keyword = ?;",
                        (clean_max, clean_kw),
                    )
                    return True
                return False

    def remove_watchlist_keyword(self, keyword: str) -> bool:
        """Elimina una palabra clave de la watchlist."""
        clean_kw = keyword.strip().lower()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM watchlist WHERE keyword = ?;", (clean_kw,))
            return cursor.rowcount > 0

    def get_watchlist_entries(self) -> List[Dict[str, Any]]:
        """Retorna las entradas de la watchlist con su `keyword` y `max_price` opcional."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT keyword, max_price FROM watchlist ORDER BY created_at ASC;")
            return [
                {
                    "keyword": row["keyword"],
                    "max_price": float(row["max_price"]) if row["max_price"] is not None else None,
                }
                for row in cursor.fetchall()
            ]

    def get_watchlist_keywords(self) -> List[str]:
        """Retorna todas las palabras clave activas en la watchlist."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT keyword FROM watchlist ORDER BY created_at ASC;")
            return [row["keyword"] for row in cursor.fetchall()]

    def get_scan_keywords(self) -> List[str]:
        """Lo que los lectores buscan en las tiendas: las últimas búsquedas hechas en la página y la watchlist."""
        try:
            searched = [str(r["q"]) for r in json.loads(self.get_state(RECENT_SEARCHES_STATE) or "[]")][:SCAN_SEARCHES]
        except (ValueError, KeyError, TypeError):
            searched = []
        return list(dict.fromkeys(searched + self.get_watchlist_keywords()))

    def is_in_watchlist(self, title: str, price: Optional[float] = None) -> bool:
        """Verifica si el producto coincide con la watchlist (y con `max_price` si fue configurado)."""
        if not title:
            return False
        text = watch_text(title)
        entries = self.get_watchlist_entries()
        for entry in entries:
            if watches(entry["keyword"], text):
                cap = entry["max_price"]
                if cap is None or price is None or price <= cap:
                    return True
        return False

    # =========================================================================
    # Referencias de Mercado Inter-Tiendas (Caché y Match Local)
    # =========================================================================
    def get_cached_market_reference(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """Obtiene una referencia de mercado en caché si aún no ha expirado."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT median_price, median_normal_price, stores_count, match_method, matched_model, cheapest_price
                FROM market_reference_cache
                WHERE cache_key = ? AND expires_at > ?;
            """, (cache_key, now_str))
            row = cursor.fetchone()
            if row:
                return dict(row)
        return None

    def save_cached_market_reference(
        self,
        cache_key: str,
        median_price: float,
        median_normal_price: Optional[float],
        stores_count: int,
        match_method: str,
        matched_model: Optional[str] = None,
        ttl_hours: float = 8.0,
        cheapest_price: Optional[float] = None,
    ) -> None:
        """Guarda una referencia de mercado en caché con tiempo de expiración."""
        now = datetime.now(timezone.utc)
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        exp_str = (now + timedelta(hours=ttl_hours)).strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO market_reference_cache (
                    cache_key, median_price, median_normal_price, stores_count,
                    match_method, matched_model, created_at, expires_at, cheapest_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                cache_key, median_price, median_normal_price, stores_count,
                match_method, matched_model, now_str, exp_str, cheapest_price
            ))

    def _model_candidates(self, target: str) -> Optional[List[str]]:
        """
        IDs de productos recientes con ese código de modelo, desde un índice en memoria. Buscar el código en los
        títulos recorre toda la tabla (0,2 s con 400.000 productos) y se hace para miles de productos.
        Retorna None con catálogos chicos, donde basta la búsqueda directa.
        """
        from glitchhunter_ai.core.model_extractor import extract_model_code, normalize_model_code

        index = self._model_index
        if index is None or time.monotonic() - self._model_index_at > MODEL_INDEX_SECONDS:
            with self.get_connection() as conn:
                last_row = conn.execute("SELECT MAX(rowid) FROM products;").fetchone()[0] or 0
            if last_row < MODEL_INDEX_MIN_PRODUCTS:
                return None
            # Un solo hilo lo rehace; los demás siguen con el anterior (o sin referencia si es el primero)
            if self._model_index_lock.acquire(blocking=False):
                try:
                    cutoff = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
                    with self.get_connection() as conn:
                        rows = conn.execute(
                            "SELECT id, title FROM products WHERE store_id != 'solotodo' AND in_stock = 1 AND last_updated >= ?;",
                            (cutoff,),
                        ).fetchall()
                    codes: Dict[str, str] = {}
                    index = {}
                    for r in rows:
                        title = r["title"]
                        code = codes.get(title)
                        if code is None:
                            code = self._model_codes.get(title)
                            if code is None:
                                code = normalize_model_code(extract_model_code(title) or "")
                            codes[title] = code
                        if code:
                            index.setdefault(code, []).append(r["id"])
                    self._model_codes, self._model_index = codes, index
                    self._model_index_at = time.monotonic()
                finally:
                    self._model_index_lock.release()
        return (index or {}).get(target, [])

    def find_local_cross_store_reference(
        self,
        model_code: str,
        exclude_store_id: str,
        max_age_hours: float = 48.0,
        title: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Busca en la tabla local de productos otras tiendas que tengan el mismo modelo.
        Excluye la tienda actual y exige al menos 2 tiendas distintas con stock.
        Solo considera precios vistos en las últimas `max_age_hours` y omite SoloTodo,
        cuyos precios ya provienen de otros retailers y se contarían dos veces.
        Con `title` descarta además las variantes de otro tamaño o capacidad, repuestos y servicios.
        """
        import statistics
        from glitchhunter_ai.core.model_extractor import comparable_products, extract_model_code, normalize_model_code

        target = normalize_model_code(model_code)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).strftime("%Y-%m-%d %H:%M:%S")
        ids = self._model_candidates(target)
        if ids is None:
            match_sql, match_params = "title LIKE ?", [f"%{model_code}%"]
        elif len(ids) < 2:
            return None
        else:
            ids = ids[:900]   # límite de variables de SQLite
            # Los '+' de la consulta impiden que SQLite prefiera el índice de stock o fecha al de id
            match_sql, match_params = f"id IN ({','.join('?' * len(ids))})", ids
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"""
                SELECT store_id, title, current_price, card_price, normal_price
                FROM products
                WHERE +store_id != ? AND +store_id != 'solotodo'
                  AND +in_stock = 1 AND current_price > 0
                  AND +last_updated >= ?
                  AND {match_sql};
            """, (exclude_store_id, cutoff, *match_params))
            rows = cursor.fetchall()

            store_prices: Dict[str, Dict[str, float]] = {}
            for r in rows:
                # El LIKE es solo un prefiltro: "iPhone 15" también calza con "iPhone 15 Pro Max".
                # Se exige que el título del otro producto produzca exactamente el mismo código.
                row_code = extract_model_code(r["title"])
                if not row_code or normalize_model_code(row_code) != target:
                    continue
                if title and not comparable_products(title, r["title"]):
                    continue
                sid = r["store_id"]
                cur_p = float(r["current_price"])
                card_raw = r["card_price"]
                best_p = float(card_raw) if card_raw is not None and 0 < float(card_raw) < cur_p else cur_p
                norm_p = float(r["normal_price"] or cur_p)
                if sid not in store_prices or best_p < store_prices[sid]["offer"]:
                    store_prices[sid] = {"offer": best_p, "normal": norm_p}

            if len(store_prices) < 2:
                return None

            offers = [v["offer"] for v in store_prices.values()]
            if len(offers) == 2 and max(offers) > 2 * min(offers):
                return None   # dos precios tan distintos no describen un mismo producto
            normals = [v["normal"] for v in store_prices.values()]

            from glitchhunter_ai.core.market_reference import reference_price

            return {
                "median_price": reference_price(offers),
                "cheapest_price": min(offers),
                "median_normal_price": statistics.median(normals) if normals else None,
                "stores_count": len(store_prices),
                "sample_stores": list(store_prices.keys()),
            }

    def record_deal_feedback(
        self,
        deal_id: str,
        vote: str,
        product_id: Optional[str] = None,
        store_id: Optional[str] = None,
        category: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Registra el voto del usuario ('up' para glitch real o 'down' para falso positivo).
        Actualiza el contador agregado en tracked_deals y persiste el log histórico.
        """
        clean_vote = vote.strip().lower()
        if clean_vote not in ("up", "down", "like", "dislike"):
            raise ValueError(f"Voto inválido '{vote}'. Se esperaba 'up' o 'down'.")
        normalized_vote = "up" if clean_vote in ("up", "like") else "down"

        with self.get_connection() as conn:
            cursor = conn.cursor()

            p_id = product_id
            s_id = store_id
            cat = category

            # Si faltan metadatos, intentar completarlos desde tracked_deals o products
            if not (p_id and s_id):
                cursor.execute("""
                    SELECT product_id, store_id, category
                    FROM tracked_deals
                    WHERE alert_id = ? OR product_id = ?;
                """, (deal_id, deal_id))
                row = cursor.fetchone()
                if row:
                    p_id = p_id or row["product_id"]
                    s_id = s_id or row["store_id"]
                    cat = cat or row["category"]
                else:
                    cursor.execute("""
                        SELECT id AS product_id, store_id, category
                        FROM products
                        WHERE id = ?;
                    """, (deal_id,))
                    p_row = cursor.fetchone()
                    if p_row:
                        p_id = p_id or p_row["product_id"]
                        s_id = s_id or p_row["store_id"]
                        cat = cat or p_row["category"]

            # Un voto por oferta: un nuevo voto reemplaza al anterior en vez de acumularse,
            # para que clics repetidos no distorsionen el modificador de confianza por categoría
            cursor.execute("DELETE FROM deal_feedback WHERE deal_id = ?;", (deal_id,))
            cursor.execute("""
                INSERT INTO deal_feedback (deal_id, product_id, store_id, category, vote, reason)
                VALUES (?, ?, ?, ?, ?, ?);
            """, (deal_id, p_id, s_id, cat, normalized_vote, reason))

            # Consultar totales para este deal y sincronizar contadores en tracked_deals
            cursor.execute("""
                SELECT 
                    SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END) AS ups,
                    SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END) AS downs
                FROM deal_feedback
                WHERE deal_id = ?;
            """, (deal_id,))
            totals = cursor.fetchone()
            cursor.execute("""
                UPDATE tracked_deals
                SET upvotes = ?, downvotes = ?
                WHERE alert_id = ? OR product_id = ?;
            """, (totals["ups"] or 0, totals["downs"] or 0, deal_id, deal_id))
            conn.commit()

            return {
                "deal_id": deal_id,
                "vote": normalized_vote,
                "upvotes": totals["ups"] or 0,
                "downvotes": totals["downs"] or 0,
            }

    def get_feedback_stats(self) -> Dict[str, Any]:
        """
        Retorna métricas agregadas de feedback del usuario y precisión del radar.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    COUNT(*) AS total_votes,
                    SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END) AS total_upvotes,
                    SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END) AS total_downvotes
                FROM deal_feedback;
            """)
            summary = cursor.fetchone()
            total = summary["total_votes"] or 0
            ups = summary["total_upvotes"] or 0
            downs = summary["total_downvotes"] or 0
            accuracy = round((ups / total) * 100.0, 1) if total > 0 else 100.0

            cursor.execute("""
                SELECT 
                    COALESCE(store_id, 'desconocida') AS store,
                    SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END) AS ups,
                    SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END) AS downs
                FROM deal_feedback
                GROUP BY store_id
                ORDER BY (ups + downs) DESC;
            """)
            by_store = {
                r["store"]: {"upvotes": r["ups"], "downvotes": r["downs"]}
                for r in cursor.fetchall()
            }

            cursor.execute("""
                SELECT 
                    COALESCE(category, 'general') AS cat,
                    SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END) AS ups,
                    SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END) AS downs
                FROM deal_feedback
                GROUP BY category
                ORDER BY (ups + downs) DESC;
            """)
            by_cat = {
                r["cat"]: {"upvotes": r["ups"], "downvotes": r["downs"]}
                for r in cursor.fetchall()
            }

            return {
                "total_votes": total,
                "total_upvotes": ups,
                "total_downvotes": downs,
                "accuracy_rate_pct": accuracy,
                "by_store": by_store,
                "by_category": by_cat,
            }

    def get_category_trust_modifier(
        self,
        store_id: str,
        category: str,
        min_samples: int = 3,
    ) -> float:
        """
        Calcula un modificador de certeza (-15 a +5 puntos) basado en el feedback histórico
        del usuario para la combinación (tienda, categoría).
        Si una categoría acumula muchos falsos positivos (downvotes), penaliza la confianza.
        Si acumula alta satisfacción (upvotes), bonifica la confianza.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT 
                    COUNT(*) AS total,
                    SUM(CASE WHEN vote = 'up' THEN 1 ELSE 0 END) AS ups,
                    SUM(CASE WHEN vote = 'down' THEN 1 ELSE 0 END) AS downs
                FROM deal_feedback
                WHERE store_id = ? AND category = ?;
            """, (store_id, category))
            row = cursor.fetchone()
            if not row:
                return 0.0

            total = row["total"] or 0
            if total < min_samples:
                return 0.0

            ups = row["ups"] or 0
            downs = row["downs"] or 0
            down_ratio = downs / total
            up_ratio = ups / total

            if down_ratio >= 0.75:
                return -15.0
            elif down_ratio >= 0.50:
                return -8.0
            elif up_ratio >= 0.85:
                return +5.0
            return 0.0

    def prune_old_price_history(self, keep_days: int = 120, batch_size: int = 25000) -> int:
        """
        Poda muestras antiguas de `price_history` (> `keep_days`) en lotes acotados,
        conservando siempre al menos el último registro histórico de cada producto.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(30, int(keep_days)))).strftime("%Y-%m-%d %H:%M:%S")
        limit = max(1, int(batch_size))
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                DELETE FROM price_history
                WHERE id IN (
                    SELECT ph.id
                    FROM price_history ph
                    WHERE ph.timestamp < ?
                      AND EXISTS (
                          SELECT 1 FROM price_history newer
                          WHERE newer.product_id = ph.product_id
                            AND (
                                newer.timestamp > ph.timestamp
                                OR (newer.timestamp = ph.timestamp AND newer.id > ph.id)
                            )
                      )
                    LIMIT ?
                );
            """, (cutoff, limit))
            conn.commit()
            return int(cursor.rowcount or 0)

    @staticmethod
    def _parse_utc_datetime(raw: Any) -> Optional[datetime]:
        """Parsea timestamps ISO/SQL con o sin 'Z' o '+HHMM' a datetime UTC aware."""
        if isinstance(raw, datetime):
            return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        s = str(raw or "").strip()
        if not s:
            return None
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
        try:
            dt = datetime.fromisoformat(s)
            return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
        try:
            return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    @staticmethod
    def _social_title_tokens(title: str) -> List[str]:
        stop = {
            "para", "con", "del", "los", "las", "una", "uno", "por", "negro", "blanco", "azul",
            "gris", "rojo", "verde", "cafe", "oferta", "descuento", "pagando", "tarjeta",
            "tienda", "web", "gratis", "despacho", "retiro", "liberado", "smart", "cupon",
            "bancos", "banco", "itau", "santander", "bci", "tenpo", "unisex", "zapatilla",
            "zapatillas", "urbana", "urbano",
        }
        cleaned = re.sub(r"\s+-\s+[A-Za-z0-9\s.&]{2,25}$", "", str(title or "").strip())
        cleaned = re.sub(r"\$\s*\d+(?:\.\d{3})+.*$", "", cleaned)
        norm = unicodedata.normalize("NFKD", cleaned.lower())
        norm = "".join(c for c in norm if not unicodedata.combining(c))
        tokens = [
            t for t in re.findall(r"[a-z0-9]+", norm)
            if t not in stop and ((any(c.isdigit() for c in t) and len(t) >= 2) or len(t) >= 3)
        ]
        # Priorizar códigos/números o palabras más distintivas
        tokens = list(dict.fromkeys(tokens))
        tokens.sort(key=lambda t: (any(c.isdigit() for c in t), len(t)), reverse=True)
        return tokens[:4]

    def evaluate_social_deal(
        self,
        external_id: str,
        channel: str,
        store_id: str,
        product_id: Optional[str],
        title: str,
        deal_price: float,
        normal_price: Optional[float],
        store_url: Optional[str],
        external_published_at: Any,
    ) -> Dict[str, Any]:
        """
        Evalúa si una oferta publicada en redes sociales (Descuentos Rata / Odum) ya había sido
        detectada antes por nuestro radar (`ahead`) o llegó después (`behind` / `captured`),
        registrando el resultado en `social_benchmark` una sola vez por `external_id`.
        """
        ext_id = str(external_id).strip()
        dt_ext = self._parse_utc_datetime(external_published_at) or datetime.now(timezone.utc)
        ext_str = dt_ext.strftime("%Y-%m-%d %H:%M:%S")
        price_ceil = float(deal_price) * 1.03
        norm_title = _search_norm(title)
        has_coupon_hint = bool(re.search(r"cup[oó]n|tarjeta|itau|bci|santander|tenpo|banco", norm_title))
        tol_ceil = float(deal_price) * (1.35 if has_coupon_hint else 1.15)

        with self.get_connection() as conn:
            conn.create_function("search_norm", 1, _search_norm, deterministic=True)
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM social_benchmark WHERE external_id = ? LIMIT 1;", (ext_id,))
            existing = cursor.fetchone()
            if existing:
                return dict(existing)

            seen_dts: List[datetime] = []
            matched_pid = (
                None
                if re.search(r"-(?:rata|odum)-\d+$", str(product_id or ""), re.IGNORECASE)
                else product_id
            )
            non_social_ph = (
                "NOT EXISTS (SELECT 1 FROM offer_feed sf WHERE sf.product_id = ph.product_id "
                "AND COALESCE(json_extract(sf.payload, '$.evidence_source'), '') IN ('descuentos_rata', 'odum', 'social') "
                "AND ABS(julianday(sf.received_at) - julianday(ph.timestamp)) * 86400 < 15)"
            )
            non_social_of = "COALESCE(json_extract(f.payload, '$.evidence_source'), '') NOT IN ('descuentos_rata', 'odum', 'social')"

            def _collect_ts(ts_val: Any) -> None:
                parsed = self._parse_utc_datetime(ts_val)
                if parsed is not None:
                    seen_dts.append(parsed)

            if matched_pid:
                cursor.execute(
                    f"SELECT MIN(ph.timestamp) AS ts FROM price_history ph WHERE ph.product_id = ? AND ph.price > 0 AND ph.price <= ? AND {non_social_ph};",
                    (matched_pid, price_ceil),
                )
                row_ph = cursor.fetchone()
                if row_ph and row_ph["ts"]:
                    _collect_ts(row_ph["ts"])
                cursor.execute(
                    f"SELECT MIN(f.received_at) AS ts FROM offer_feed f WHERE f.product_id = ? AND f.best_price > 0 AND f.best_price <= ? AND {non_social_of};",
                    (matched_pid, price_ceil),
                )
                row_of = cursor.fetchone()
                if row_of and row_of["ts"]:
                    _collect_ts(row_of["ts"])

                # Variantes de SKU con talla/color en Paris (ej. paris-357596005 vs paris-357596)
                m_paris = re.fullmatch(r"paris-(\d{6})\d{3}", str(matched_pid).lower())
                if not seen_dts and m_paris:
                    prefix_like = f"paris-{m_paris.group(1)}%"
                    cursor.execute(
                        f"""
                        SELECT ph.product_id, ph.timestamp AS ts
                        FROM price_history ph
                        WHERE ph.product_id LIKE ? AND ph.price > 0 AND ph.price <= ?
                          AND ph.product_id NOT LIKE '%-rata-%' AND ph.product_id NOT LIKE '%-odum-%'
                          AND {non_social_ph}
                        ORDER BY ph.timestamp ASC LIMIT 1;
                        """,
                        (prefix_like, tol_ceil),
                    )
                    rp = cursor.fetchone()
                    if rp:
                        matched_pid = rp["product_id"]
                        _collect_ts(rp["ts"])

            if not seen_dts and store_id:
                tokens = self._social_title_tokens(title)
                if len(tokens) >= 2:
                    min_req = len(tokens) if len(tokens) <= 2 else (len(tokens) - 1)
                    store_low = str(store_id).lower()
                    # Si Odum no resolvió la tienda y hay modelo distintivo, buscar en catálogo general
                    is_odum_unresolved = store_low == "odum" and len(tokens) >= 3 and any(c.isdigit() for c in tokens[0])
                    sum_expr = " + ".join("CASE WHEN search_norm(p.title) LIKE ? THEN 1 ELSE 0 END" for _ in tokens)
                    sum_params: List[Any] = [f"%{t}%" for t in tokens]
                    where_store = (
                        "LOWER(p.store_id) IN ('falabella', 'paris', 'ripley', 'lider', 'mercadolibre', 'pcfactory', 'sodimac', 'abc')"
                        if is_odum_unresolved
                        else "LOWER(p.store_id) = ?"
                    )
                    base_params: List[Any] = ([] if is_odum_unresolved else [store_low]) + [tol_ceil]
                    must_clause = (
                        " AND search_norm(p.title) LIKE ?"
                        if len(tokens) >= 3 and any(c.isdigit() for c in tokens[0])
                        else ""
                    )
                    must_params: List[Any] = [f"%{tokens[0]}%"] if must_clause else []
                    cursor.execute(
                        f"""
                        SELECT p.id, ph.timestamp AS ts
                        FROM products p
                        JOIN price_history ph ON ph.product_id = p.id
                        WHERE {where_store}
                          AND p.id NOT LIKE '%-rata-%' AND p.id NOT LIKE '%-odum-%'
                          AND ph.price > 0 AND ph.price <= ?
                          AND {non_social_ph}
                          {must_clause}
                          AND ({sum_expr}) >= ?
                        ORDER BY ph.timestamp ASC LIMIT 1;
                        """,
                        tuple(base_params + must_params + sum_params + [min_req]),
                    )
                    r_match = cursor.fetchone()
                    if r_match:
                        matched_pid = matched_pid or r_match["id"]
                        _collect_ts(r_match["ts"])
                    cursor.execute(
                        f"""
                        SELECT f.product_id, f.received_at AS ts
                        FROM offer_feed f
                        JOIN products p ON p.id = f.product_id
                        WHERE {where_store.replace('p.store_id', 'f.store_id')}
                          AND p.id NOT LIKE '%-rata-%' AND p.id NOT LIKE '%-odum-%'
                          AND f.best_price > 0 AND f.best_price <= ?
                          AND {non_social_of}
                          {must_clause}
                          AND ({sum_expr}) >= ?
                        ORDER BY f.received_at ASC LIMIT 1;
                        """,
                        tuple(base_params + must_params + sum_params + [min_req]),
                    )
                    r_feed = cursor.fetchone()
                    if r_feed:
                        matched_pid = matched_pid or r_feed["product_id"]
                        _collect_ts(r_feed["ts"])

            if not matched_pid:
                matched_pid = product_id

            our_dt = min(seen_dts) if seen_dts else None
            if our_dt is not None:
                our_str: Optional[str] = our_dt.strftime("%Y-%m-%d %H:%M:%S")
                lead_minutes: Optional[float] = round((dt_ext - our_dt).total_seconds() / 60.0, 1)
                outcome = "ahead" if lead_minutes >= 0 else "behind"
            else:
                our_str = None
                lead_minutes = None
                outcome = "captured"

            record = {
                "external_id": ext_id,
                "channel": str(channel),
                "store_id": str(store_id).lower(),
                "product_id": matched_pid,
                "title": str(title),
                "deal_price": float(deal_price),
                "normal_price": float(normal_price) if normal_price is not None else None,
                "store_url": store_url,
                "external_published_at": ext_str,
                "our_first_seen_at": our_str,
                "lead_minutes": lead_minutes,
                "outcome": outcome,
            }
            cursor.execute(
                """
                INSERT OR IGNORE INTO social_benchmark (
                    external_id, channel, store_id, product_id, title,
                    deal_price, normal_price, store_url,
                    external_published_at, our_first_seen_at, lead_minutes, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record["external_id"], record["channel"], record["store_id"], record["product_id"],
                    record["title"], record["deal_price"], record["normal_price"], record["store_url"],
                    record["external_published_at"], record["our_first_seen_at"],
                    record["lead_minutes"], record["outcome"],
                ),
            )
            conn.commit()
            return record

    def get_social_benchmark_summary(self, limit: int = 50) -> Dict[str, Any]:
        """Resumen de latencia y ventaja del radar frente a canales sociales externos."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT outcome, COUNT(*) AS cnt
                FROM social_benchmark
                GROUP BY outcome;
                """
            )
            counts = {"ahead": 0, "behind": 0, "captured": 0}
            for r in cursor.fetchall():
                out_key = str(r["outcome"] or "")
                if out_key in counts:
                    counts[out_key] = int(r["cnt"] or 0)
            total = sum(counts.values())
            compared = counts["ahead"] + counts["behind"]
            win_rate_pct = round((counts["ahead"] / compared) * 100.0, 1) if compared > 0 else None

            cursor.execute("SELECT AVG(lead_minutes) AS avg_lead FROM social_benchmark WHERE lead_minutes IS NOT NULL;")
            avg_row = cursor.fetchone()
            avg_lead = round(float(avg_row["avg_lead"]), 1) if avg_row and avg_row["avg_lead"] is not None else None

            cursor.execute(
                """
                SELECT external_id, channel, store_id, product_id, title,
                       deal_price, normal_price, store_url,
                       external_published_at, our_first_seen_at, lead_minutes, outcome, recorded_at
                FROM social_benchmark
                ORDER BY recorded_at DESC, external_published_at DESC
                LIMIT ?;
                """,
                (max(1, int(limit)),),
            )
            recent = [dict(r) for r in cursor.fetchall()]

            return {
                "total": total,
                "ahead": counts["ahead"],
                "behind": counts["behind"],
                "captured": counts["captured"],
                "compared": compared,
                "win_rate_pct": win_rate_pct,
                "avg_lead_minutes": avg_lead,
                "recent": recent,
            }


# =====================================================================
# Bloque de validación y pruebas autónomas
# =====================================================================
if __name__ == "__main__":
    print("=" * 70)
    print("🚀 Test de Validación: PriceDatabase (GlitchHunter AI)")
    print("=" * 70)

    # 1. Usar base de datos temporal en memoria o archivo temporal
    test_db_path = _PROJECT_DIR / "data" / "test_glitchhunter.db"
    if test_db_path.exists():
        test_db_path.unlink()

    db = PriceDatabase(db_path=test_db_path)
    print(f"✅ Base de datos inicializada en: {test_db_path}")

    # 2. Crear productos de prueba con ProductItem
    p1 = ProductItem(
        id="falabella-tv-lg-oled-55",
        store_id="falabella",
        store_name="Falabella",
        title="Smart TV LG OLED 55 Pulgadas 4K HDR",
        category="televisores",
        current_price=129990.0,  # Posible glitch (normalmente $899.990)
        normal_price=899990.0,
        card_price=119990.0,
        url="https://www.falabella.com/falabella-cl/product/12345/tv-lg-oled",
        image_url="https://images.falabella.com/tv-lg-oled.jpg",
        in_stock=True,
    )

    p2 = ProductItem(
        id="pcfactory-rtx-4080",
        store_id="pcfactory",
        store_name="PC Factory",
        title="Tarjeta de Video ASUS GeForce RTX 4080 16GB",
        category="componentes",
        current_price=1199990.0,
        normal_price=1299990.0,
        url="https://www.pcfactory.cl/producto/rtx-4080",
        in_stock=True,
    )

    print("\n📦 Insertando productos con upsert_product()...")
    db.upsert_product(p1)
    db.upsert_product(p2)
    print("✅ Productos insertados exitosamente.")

    # 3. Simular fluctuación histórica de precios para comprobar get_baseline_price
    print("\n📈 Registrando historial histórico de precios (simulando 30 días atrás)...")
    with db.get_connection() as conn:
        cursor = conn.cursor()
        # Insertar precios históricos para la TV simulando días anteriores
        for day_offset, hist_price in [(25, 899990.0), (20, 879990.0), (15, 899990.0), (5, 949990.0)]:
            ts = (datetime.now(timezone.utc) - timedelta(days=day_offset)).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute(
                "INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?);",
                (p1.id, hist_price, ts)
            )

    baseline = db.get_baseline_price(p1.id, days=30)
    print(f"✅ Baseline price calculado para {p1.id}: ${baseline:,.0f} CLP (Mediana de 30 días)")
    assert baseline is not None and baseline > 800000.0, "El baseline price debería rondar los $899.990"

    # 4. Registrar una alerta de Glitch detectada
    print("\n🚨 Registrando alerta de Glitch...")
    alert_payload = {
        "id": "ALT-TEST-001",
        "product_id": p1.id,
        "severity": "CRITICO",
        "confidence_score": 96.5,
        "discount_pct": 85.5,
        "savings_clp": 770000.0,
        "reason": "Caída de ceros detectada (ratio ~7.5x) y descuento masivo de 85.5% vs mediana histórica.",
        "telegram_sent": False,
    }
    alert_id = db.record_glitch_alert(alert_payload)
    print(f"✅ Alerta registrada con ID: {alert_id}")

    # También registrar con modelo GlitchAlert de Pydantic
    from glitchhunter_ai.core.models import GlitchVerdict, GlitchSeverity, SemanticClassificationResult
    verdict = GlitchVerdict(
        is_glitch=True,
        severity=GlitchSeverity.CRITICO,
        confidence_score=98.0,
        discount_percentage=85.5,
        absolute_savings_clp=770000.0,
        is_missing_zero=True,
        semantic_check=SemanticClassificationResult(
            is_accessory=False,
            is_main_device=True,
            detected_item_type="televisor_oled",
            explanation="Televisor OLED confirmado como dispositivo principal.",
            confidence=0.99
        ),
        reason="Glitch crítico confirmado por motor semántico y matemático."
    )
    alert_obj = GlitchAlert(
        alert_id="ALT-PYDANTIC-002",
        product=p1,
        verdict=verdict,
        alert_url=p1.url,
        telegram_sent=False
    )
    alert_id_2 = db.record_glitch_alert(alert_obj)
    print(f"✅ Alerta registrada vía objeto Pydantic GlitchAlert con ID: {alert_id_2}")

    # 5. Consultar glitches recientes
    print("\n📋 Consultando get_recent_glitches()...")
    recent = db.get_recent_glitches(limit=10)
    print(f"✅ Se recuperaron {len(recent)} glitches recientes:")
    for g in recent:
        print(f"   - [{g['severity']}] {g['title']} | Oferta: ${g['current_price']:,.0f} CLP | Ahorro: ${g['savings_clp']:,.0f} CLP")

    # 6. Estadísticas globales
    print("\n📊 Consultando get_stats()...")
    stats = db.get_stats()
    print(f"   • Total productos monitoreados: {stats['total_products']}")
    print(f"   • Total glitches registrados: {stats['total_glitches']}")
    print(f"   • Ahorro acumulado detectado: ${stats['accumulated_savings_clp']:,.0f} CLP")
    print(f"   • Glitches críticos: {stats['critical_glitches']}")
    print(f"   • Tiendas activas: {stats['active_stores']}")
    print(f"   • Entradas en historial: {stats['total_history_records']}")

    # 7. Marcar telegram sent
    marked = db.mark_telegram_sent(alert_id)
    print(f"\n📲 Marcar despacho Telegram ({alert_id}): {marked}")
    updated_glitches = db.get_recent_glitches(limit=10)
    assert any(g["id"] == alert_id and g["telegram_sent"] is True for g in updated_glitches)

    # Limpiar archivos de prueba
    for p in [test_db_path, test_db_path.with_name(test_db_path.name + "-wal"), test_db_path.with_name(test_db_path.name + "-shm")]:
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    print("\n🎉 Todas las pruebas pasaron exitosamente. Módulo database.py verificado al 100%!")
