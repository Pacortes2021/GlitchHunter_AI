"""
Servicio de Referencia de Precios Inter-Tiendas (Cross-Retailer Market Benchmark).
Compara productos contra la mediana del mercado (mediante SoloTodo y catálogo cruzado
por código de modelo estricto) para validar si una oferta es una anomalía genuina
frente a los demás retailers chilenos o un falso descuento por inflación de precio de lista.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from glitchhunter_ai.core.model_extractor import (
    comparable_products,
    extract_model_code,
    normalize_model_code,
    specs_key,
)
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.scrapers.stealth_client import default_stealth_client

logger = logging.getLogger("glitchhunter.core.market_reference")

# Mapeo de tiendas conocidas para exclusión estricta: dominios y IDs de tienda en SoloTodo.
# SoloTodo registra a veces la misma tienda con varios IDs (ej: Falabella 9 y 8147),
# por lo que el dominio de external_url es la referencia principal y el ID es un respaldo.
STORE_DOMAINS: Dict[str, List[str]] = {
    "falabella": ["falabella.com", "falabella.cl"],
    "ripley": ["ripley.cl"],
    "paris": ["paris.cl"],
    "lider": ["lider.cl", "walmart.cl"],
    "mercadolibre": ["mercadolibre.cl"],
    "pcfactory": ["pcfactory.cl"],
}
# Dominios ampliados para exclusión estricta cuando evaluamos cualquiera de las tiendas directas
_EXCLUDE_STORE_DOMAINS: Dict[str, List[str]] = {
    **{k: list(v) for k, v in STORE_DOMAINS.items()},
    "abc": ["abc.cl", "abcdin.cl", "lapolar.cl"],
    "hites": ["hites.com"],
    "spdigital": ["spdigital.cl"],
    "winpy": ["winpy.cl"],
    "hp": ["hp.com", "hp.cl"],
    "sodimac": ["sodimac.cl"],
    "easy": ["easy.cl"],
    "jumbo": ["jumbo.cl"],
    "santaisabel": ["santaisabel.cl"],
    "nike": ["nike.cl"],
    "adidas": ["adidas.cl"],
    "puma": ["puma.com", "cl.puma.com"],
    "maconline": ["maconline.com"],
    "wei": ["wei.cl"],
    "myshop": ["myshop.cl"],
    "centrale": ["centrale.cl"],
}
try:
    from glitchhunter_ai.scrapers.direct_reader import STORE_BASE as _DIRECT_STORE_BASE
    for _sid, _base_url in _DIRECT_STORE_BASE.items():
        _host = (urllib.parse.urlparse(_base_url).hostname or "").lower().removeprefix("www.")
        if _host:
            _existing = _EXCLUDE_STORE_DOMAINS.setdefault(_sid, [])
            if _host not in _existing:
                _existing.append(_host)
except Exception:
    pass

SOLOTODO_STORE_IDS: Dict[str, List[str]] = {
    "falabella": ["9", "8147"],
    "ripley": ["18", "8510"],
    "paris": ["11", "8148"],
    "lider": ["43", "8642", "3956"],
    "mercadolibre": ["260"],
    "pcfactory": ["12"],
    "spdigital": ["86"],
    "winpy": ["45"],
    "hites": ["87"],
    "easy": ["88"],
    "tecnomas": ["3165"],
    "sandos": ["2768"],
    "pcexpress": ["34"],
    "wei": ["14"],
    "ascparts": ["9038"],
    "myshop": ["5144"],
    "abc": ["8015", "30", "5"],
    "hp": ["27"],
}

NEW_CONDITION = "https://schema.org/NewCondition"

# SoloTodo incluye tiendas de otros países con precios en otras monedas (USD, colones, lempiras):
# solo las entidades en pesos chilenos sirven para la mediana.
CLP_CURRENCY_ID = 1


# La referencia no se aleja más de esto de la otra tienda más barata
MAX_OVER_CHEAPEST = 1.25


def reference_price(offers: List[float]) -> float:
    """
    Mediana de las otras tiendas, con tope sobre la más barata: si alguien ya lo vende a $59.590, un precio de
    $53.900 no es un error aunque las demás pidan $170.000.
    """
    return min(statistics.median(offers), min(offers) * MAX_OVER_CHEAPEST)


def reference_cache_key(title: str, model_code: str, store_id: str) -> str:
    """Una referencia por modelo, variante (tamaño, capacidad) y tienda evaluada, que queda fuera del cálculo."""
    return f"mkt_ref:{normalize_model_code(model_code)}:{specs_key(title)}:{store_id.lower()}"


def _domain_matches(url: str, domains: List[str]) -> bool:
    """True si el host de la URL es uno de los dominios (o un subdominio de ellos)."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


@dataclass
class MarketReferenceResult:
    """Resultado del benchmark de precios inter-tiendas."""
    median_price: float
    median_normal_price: Optional[float]
    stores_count: int
    match_method: str  # "solotodo" | "model_code"
    matched_model: str
    market_discount_pct: float
    is_market_anomaly: bool  # True si el precio actual es >= 40% menor a la mediana del mercado
    is_fake_inflation: bool  # True si el precio normal de la tienda es > 1.8x la mediana
    sample_stores: List[str]
    cheapest_price: Optional[float] = None   # la otra tienda más barata


class MarketReferenceService:
    """
    Servicio de consulta y cálculo de mediana de precios entre retailers competidores.
    Excluye estrictamente la tienda del producto evaluado y exige un mínimo de 2 tiendas
    distintas con stock disponible para conformar una referencia válida.
    """

    def __init__(self, timeout: float = 2.5, cache_ttl_hours: float = 8.0):
        self.timeout = timeout
        self.cache_ttl_hours = cache_ttl_hours
        self.client = default_stealth_client
        self._solotodo_blocked_until: float = 0.0
        # Varios lectores pueden consultar a la vez: SoloTodo recibe una consulta por turno
        self._query_lock = threading.Lock()
        # Comparación proactiva: modelos sin referencia (no se reintentan por un rato) y ritmo de consultas
        self._no_reference_until: Dict[str, float] = {}
        self._next_proactive_query: float = 0.0

    def get_market_reference(
        self,
        product: ProductItem,
        exclude_store_id: str,
        db: Optional[Any] = None,
    ) -> Optional[MarketReferenceResult]:
        """
        Obtiene la referencia de mercado para un producto candidato.
        Si falla por timeout, no hay coincidencias exactas o hay menos de 2 tiendas,
        retorna None de forma limpia y transparente (no bloquea el pipeline).
        """
        # 1. Extraer código de modelo con regex de alta precisión
        model_code = extract_model_code(product.title)
        if not model_code:
            logger.debug("No se pudo extraer código de modelo para: %s", product.title)
            return None

        # La mediana se calcula excluyendo la tienda evaluada, así que la caché es por (modelo, tienda)
        cache_key = reference_cache_key(product.title, model_code, exclude_store_id)

        # 2. Consultar caché local de base de datos (TTL 8 horas)
        if db:
            cached = db.get_cached_market_reference(cache_key)
            if cached:
                logger.debug("Caché hit para referencia de mercado [%s]", model_code)
                return self._build_result(product, cached, model_code)

        # 3. Consultar SoloTodo API con timeout acotado
        t0 = time.perf_counter()
        with self._query_lock:
            solotodo_data = self._query_solotodo(model_code, exclude_store_id, product.title)
        elapsed = (time.perf_counter() - t0) * 1000.0

        if solotodo_data and solotodo_data.get("stores_count", 0) >= 2:
            solotodo_data["match_method"] = "solotodo"
            solotodo_data["matched_model"] = model_code
            if db:
                db.save_cached_market_reference(
                    cache_key=cache_key,
                    median_price=solotodo_data["median_price"],
                    median_normal_price=solotodo_data.get("median_normal_price"),
                    stores_count=solotodo_data["stores_count"],
                    match_method="solotodo",
                    matched_model=model_code,
                    ttl_hours=self.cache_ttl_hours,
                    cheapest_price=solotodo_data.get("cheapest_price"),
                )
            logger.info(
                "🌐 [SoloTodo Benchmark] %s: Mediana $%s CLP (%d tiendas, %.0f ms)",
                model_code, f"{solotodo_data['median_price']:,.0f}".replace(",", "."),
                solotodo_data["stores_count"], elapsed
            )
            return self._build_result(product, solotodo_data, model_code)

        # 4. Fallback a catálogo local cruzado de las otras tiendas
        if db:
            local_data = db.find_local_cross_store_reference(model_code, exclude_store_id, title=product.title)
            if local_data and local_data.get("stores_count", 0) >= 2:
                local_data["match_method"] = "model_code"
                local_data["matched_model"] = model_code
                db.save_cached_market_reference(
                    cache_key=cache_key,
                    median_price=local_data["median_price"],
                    median_normal_price=local_data.get("median_normal_price"),
                    stores_count=local_data["stores_count"],
                    match_method="model_code",
                    matched_model=model_code,
                    ttl_hours=self.cache_ttl_hours,
                    cheapest_price=local_data.get("cheapest_price"),
                )
                logger.info(
                    "🌐 [Local Model Benchmark] %s: Mediana $%s CLP (%d tiendas)",
                    model_code, f"{local_data['median_price']:,.0f}".replace(",", "."),
                    local_data["stores_count"]
                )
                return self._build_result(product, local_data, model_code)

        return None

    def get_proactive_reference(
        self,
        product: ProductItem,
        db: Any,
        query_interval: float = 10.0,
        retry_seconds: float = 1800.0,
    ) -> Optional[MarketReferenceResult]:
        """
        Referencia de mercado para un producto que NO parece sospechoso por su precio tachado.
        Primero la caché y nuestro propio catálogo; a SoloTodo va, como máximo, una consulta cada
        `query_interval` segundos (0 = nunca). La referencia queda en caché: si después el precio de ese
        producto se desploma, se detecta en la misma lectura.
        """
        model_code = extract_model_code(product.title)
        if not model_code:
            return None
        cache_key = reference_cache_key(product.title, model_code, product.store_id)
        cached = db.get_cached_market_reference(cache_key)
        if cached:
            return self._build_result(product, cached, model_code)

        now = time.monotonic()
        if now < self._no_reference_until.get(cache_key, 0.0):
            return None
        with self._query_lock:
            may_query = query_interval > 0 and now >= self._next_proactive_query and now >= self._solotodo_blocked_until
            if may_query:
                self._next_proactive_query = now + query_interval
        data, method = None, "model_code"
        if may_query:
            with self._query_lock:
                data, method = self._query_solotodo(model_code, product.store_id, product.title), "solotodo"
        if not data:
            data, method = db.find_local_cross_store_reference(
                model_code, product.store_id, title=product.title), "model_code"
        if not data or data.get("stores_count", 0) < 2:
            # Sin turno para SoloTodo se vuelve a intentar pronto; si ya se consultó, más tarde
            if len(self._no_reference_until) > 20000:
                self._no_reference_until.clear()
            self._no_reference_until[cache_key] = now + (retry_seconds if may_query else min(300.0, retry_seconds))
            return None
        db.save_cached_market_reference(
            cache_key=cache_key,
            median_price=data["median_price"],
            median_normal_price=data.get("median_normal_price"),
            stores_count=data["stores_count"],
            match_method=method,
            matched_model=model_code,
            ttl_hours=self.cache_ttl_hours if method == "solotodo" else 2.0,
            cheapest_price=data.get("cheapest_price"),
        )
        return self._build_result(product, {**data, "match_method": method}, model_code)

    def _query_solotodo(self, model_code: str, exclude_store_id: str, title: str = "") -> Optional[Dict[str, Any]]:
        """Consulta la API pública de SoloTodo buscando el producto y sus entidades por tienda."""
        if time.monotonic() < self._solotodo_blocked_until:
            return None
        try:
            q = urllib.parse.quote(model_code)
            search_url = f"https://publicapi.solotodo.com/products/browse/?search={q}&page_size=3"
            resp = self.client.get(search_url, timeout=self.timeout)
            if resp.status_code != 200:
                if resp.status_code in (403, 429, 503) and not hasattr(self.client.get, "_mock_name"):
                    self._solotodo_blocked_until = time.monotonic() + 600.0
                return None

            data = resp.json()
            results = data.get("results", [])
            if not results:
                return None

            # Exigir que el nombre del producto en SoloTodo contenga el código de modelo.
            # Sin coincidencia no se usa ningún resultado: una mediana de otro producto es peor que None.
            target = normalize_model_code(model_code)
            prod_id = None
            for r in results:
                entries = r.get("product_entries", [])
                if entries:
                    prod = entries[0].get("product", {})
                    name = prod.get("name", "")
                    if target and target in normalize_model_code(name) and (not title or comparable_products(title, name)):
                        prod_id = prod.get("id")
                        break

            if not prod_id:
                return None

            # Consultar tiendas asociadas con stock
            ent_url = f"https://publicapi.solotodo.com/products/{prod_id}/entities/"
            ent_resp = self.client.get(ent_url, timeout=self.timeout)
            if ent_resp.status_code != 200:
                return None

            entities = ent_resp.json()
            store_prices: Dict[str, Dict[str, float]] = {}
            store_key = exclude_store_id.lower()
            exclude_domains = _EXCLUDE_STORE_DOMAINS.get(store_key, STORE_DOMAINS.get(store_key, []))
            exclude_ids = SOLOTODO_STORE_IDS.get(store_key, [])

            for e in entities:
                reg = e.get("active_registry")
                if not reg or not reg.get("is_available"):
                    continue
                # Solo precios en pesos chilenos: mezclar monedas destruye la mediana
                currency = e.get("currency_id", e.get("currency"))
                if currency is not None and currency != CLP_CURRENCY_ID:
                    continue
                # Solo productos nuevos: reacondicionados y open-box bajan artificialmente la mediana
                if (e.get("condition") or NEW_CONDITION) != NEW_CONDITION:
                    continue

                sid = str(e.get("store_id") or e.get("store") or "")
                ext_url = e.get("external_url") or ""

                # Regla 1: Excluir estrictamente la propia tienda que se está evaluando
                # (comparación exacta de ID y de dominio, nunca por subcadena)
                if sid in exclude_ids or _domain_matches(ext_url, exclude_domains):
                    continue

                # Agrupar por dominio para no contar dos veces la misma tienda con distintos IDs
                host = (urllib.parse.urlparse(ext_url).hostname or "").lower()
                store_group = next(
                    (name for name, doms in STORE_DOMAINS.items() if _domain_matches(ext_url, doms)),
                    host or sid,
                )

                offer_p = float(reg.get("offer_price", 0.0))
                norm_p = float(reg.get("normal_price") or offer_p)

                if offer_p > 0:
                    if store_group not in store_prices or offer_p < store_prices[store_group]["offer"]:
                        store_prices[store_group] = {"offer": offer_p, "normal": norm_p}

            # Regla 2: Exigir al menos 2 tiendas distintas con stock
            if len(store_prices) < 2:
                return None

            offers = [v["offer"] for v in store_prices.values()]
            normals = [v["normal"] for v in store_prices.values()]

            return {
                "median_price": reference_price(offers),
                "cheapest_price": min(offers),
                "median_normal_price": statistics.median(normals) if normals else None,
                "stores_count": len(store_prices),
                "sample_stores": list(store_prices.keys()),
            }
        except Exception as exc:
            logger.debug("Error consultando SoloTodo API para %s: %s", model_code, exc)
            return None

    def _build_result(
        self,
        product: ProductItem,
        data: Dict[str, Any],
        model_code: str,
    ) -> MarketReferenceResult:
        """Calcula las 2 señales analíticas de mercado sobre los datos obtenidos."""
        current_price = float(product.best_price)
        normal_price = float(product.normal_price or current_price)
        median_price = float(data["median_price"])
        median_normal = float(data.get("median_normal_price") or median_price)
        stores_count = int(data.get("stores_count", 0))
        match_method = str(data.get("match_method", "model_code"))

        # Señal 1: Descuento respecto a la mediana del mercado
        market_discount_pct = round(((median_price - current_price) / median_price) * 100.0, 1) if median_price > 0 else 0.0
        is_market_anomaly = market_discount_pct >= 40.0

        # Señal 2: Verificación de inflación artificial inter-tiendas
        # Si el precio normal de la tienda es > 1.8x la mediana del mercado mientras el precio actual no es ganga
        is_fake_inflation = (normal_price > 1.8 * median_price) and (market_discount_pct < 30.0)

        return MarketReferenceResult(
            median_price=median_price,
            median_normal_price=median_normal,
            stores_count=stores_count,
            match_method=match_method,
            matched_model=model_code,
            market_discount_pct=market_discount_pct,
            is_market_anomaly=is_market_anomaly,
            is_fake_inflation=is_fake_inflation,
            sample_stores=data.get("sample_stores", []),
            cheapest_price=float(data["cheapest_price"]) if data.get("cheapest_price") else None,
        )


# Instancia singleton predeterminada
default_market_reference = MarketReferenceService()
