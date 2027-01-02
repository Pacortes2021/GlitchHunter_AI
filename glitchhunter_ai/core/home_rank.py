"""
Orden de la portada ("Mejores primero").

La portada mostraba lo último que se publicó: cuando una tienda rebajaba su colección, cientos de poleras tapaban un
notebook. Aquí cada oferta recibe un puntaje y las mejores van primero, sin que una tienda o un rubro se tomen la lista:

- cuánto bajó de verdad, en % y en pesos (contra el precio habitual que vimos u otra tienda, no el "antes" de la tienda);
- si es algo que se ha buscado (core/interests.py) o está en la watchlist;
- hace cuánto bajó: un precio de hace tres semanas ya no es novedad;
- si es algo que compra una persona: un repuesto de camión con $800.000 de rebaja no le gana a un notebook.
"""

import math
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from glitchhunter_ai.core.backing import parse_utc
from glitchhunter_ai.core.pipeline import MAJOR_RETAIL_STORES
from glitchhunter_ai.core.search import PRODUCT, parse_query, relevance, tokens, watch_pattern, watch_text
from glitchhunter_ai.core.shelves import shelf_category, store_shelf

MAX_DROP_PCT = 65.0            # más que esto suele ser un saldo o un dato raro: no suma más
MIN_SAVINGS_CLP = 5000.0       # el ahorro desde el que una baja cuenta como respaldada
MAX_SAVINGS_POINTS = 30.0
HIGH_PRICE_CLP = 1_000_000.0   # sobre esto casi todo es maquinaria, repuestos o equipos profesionales
WATCH_BONUS = 15.0
SEARCH_BONUS = 25.0
ERROR_BONUS = 15.0
ERROR_BONUS_DAYS = 3.0         # un error de precio dura horas: si lleva días igual, es una liquidación
STALE_PER_DAY, STALE_MAX = 1.0, 20.0
CACHE_SECONDS = 45.0
UNCONFIRMED_WEIGHT = 0.2       # lo que anuncia la tienda y no comprobamos queda siempre detrás de una baja real
# Lo que se compra por su precio y se compara entre tiendas, y lo que solo le sirve a un rubro
_TECH = "smartphones notebooks tablets televisores monitores audio gaming consolas smartwatch tecnologia componentes linea_blanca"
TECH_SHELVES = frozenset(_TECH.split())
SHELF_POINTS = {**{s: 8.0 for s in TECH_SHELVES}, "automotriz": -12.0, "construccion": -10.0, "herramientas": -5.0, "accesorios": -12.0}
TRADE_SHELVES = frozenset(("automotriz", "construccion", "herramientas"))
TRADE_STORE_POINTS = -25.0     # tiendas para talleres y obras: sus machos y electroválvulas no son para una casa
# Lo que pierde cada oferta por cada otra mejor de su misma línea de productos, tienda o rubro
REPEAT_LINE, REPEAT_STORE, REPEAT_SHELF = 6.0, 1.5, 0.35


def line_key(store_id: str, title: str, brand: Optional[str] = None, shelf: Optional[str] = None) -> str:
    """
    Publicaciones que la portada junta en una: la misma línea de productos en una tienda grande (marca, o las dos
    primeras palabras del título) y el mismo rubro en una tienda chica. Una tienda de ropa suele rebajar su colección
    completa de una vez; una de computación tiene un monitor, un mouse y una silla que no se parecen en nada.
    """
    if store_id not in MAJOR_RETAIL_STORES:
        return f"{store_id}|{shelf or shelf_category(title or '', store_id)}"
    line = brand or " ".join(re.findall(r"\w+", title or "")[:2])
    return f"{store_id}|{str(line).lower()}"


def shelf_points(shelf: str, store_id: str) -> float:
    if shelf not in TECH_SHELVES and store_shelf(store_id) in TRADE_SHELVES:
        return TRADE_STORE_POINTS
    return SHELF_POINTS.get(shelf, 0.0)


def score(
    best: float, reference: Optional[float], dropped_at: Optional[datetime], now: datetime, shelf: str = "",
    searched: bool = False, watched: bool = False, is_error: bool = False, announced_pct: float = 0.0, store_id: str = "",
) -> float:
    """Puntaje de una oferta. Sin precio de referencia propio solo cuenta una parte del % que anuncia la tienda."""
    if reference and reference > best > 0:
        savings = reference - best
        points = min(savings / reference * 100.0, MAX_DROP_PCT) * 0.8
        points += min(MAX_SAVINGS_POINTS, 20.0 * math.log10(max(savings, MIN_SAVINGS_CLP) / MIN_SAVINGS_CLP))
    else:
        points = min(max(announced_pct, 0.0), MAX_DROP_PCT) * UNCONFIRMED_WEIGHT - MAX_SAVINGS_POINTS
    if best > HIGH_PRICE_CLP:
        points -= 10.0 * math.log2(best / HIGH_PRICE_CLP)
    if dropped_at is not None:
        points -= min(STALE_MAX, max(0.0, (now - dropped_at).total_seconds() / 86400.0) * STALE_PER_DAY)
    points += shelf_points(shelf, store_id)
    if is_error and (dropped_at is None or now - dropped_at <= timedelta(days=ERROR_BONUS_DAYS)):
        points += ERROR_BONUS
    return points + (SEARCH_BONUS if searched else WATCH_BONUS if watched else 0.0)


def spread(rows: Iterable[Dict[str, Any]]) -> List[Tuple[float, Dict[str, Any]]]:
    """
    Reparte la lista: [(puntaje final, fila)] de mayor a menor. Cada fila trae `score`, `store_id`, `shelf` y `line`.
    La segunda polera de una tienda vale menos que la primera.
    """
    lines: Counter = Counter()
    stores: Counter = Counter()
    shelves: Counter = Counter()
    out = []
    for row in sorted(rows, key=lambda r: -r["score"]):
        line, store, shelf = row["line"], row["store_id"], row["shelf"]
        repeated = REPEAT_LINE * lines[line] + REPEAT_STORE * stores[store] + REPEAT_SHELF * shelves[shelf]
        out.append((row["score"] - repeated, row))
        lines[line] += 1
        stores[store] += 1
        shelves[shelf] += 1
    return sorted(out, key=lambda pair: -pair[0])


class TermMatcher:
    """Si un título es el producto que nombra alguna de las palabras (no su funda ni algo que solo la menciona)."""

    def __init__(self, terms: Sequence[str]) -> None:
        self.terms = [(re.compile(watch_pattern(t)), parse_query(t), tokens(t)) for t in terms if tokens(t)]
        self._any = re.compile("|".join(f"(?:{p.pattern})" for p, _, _ in self.terms)) if self.terms else None
        self._known: Dict[str, bool] = {}

    def __call__(self, title: str) -> bool:
        if self._any is None:
            return False
        known = self._known.get(title)
        if known is None:
            text = watch_text(title)
            known = bool(self._any.search(text)) and any(
                p.search(text) and relevance(title, parsed, asked) == PRODUCT for p, parsed, asked in self.terms)
            if len(self._known) > 50000:
                self._known.clear()
            self._known[title] = known
        return known


class HomeRanker:
    """Puntajes de las publicaciones según lo que interesa ahora (búsquedas recientes y watchlist)."""

    def __init__(self, db: Any, interests: Any) -> None:
        self.db = db
        self.interests = interests
        self._terms: Tuple[Tuple[str, ...], Tuple[str, ...]] = ((), ())
        # filtros -> (cuándo, {id: (puntaje, línea)}, {línea: cuántas hay en total})
        self._ranked: Dict[str, Tuple[float, Dict[int, Tuple[float, str]], Dict[str, int]]] = {}
        self._searched, self._watched = TermMatcher(()), TermMatcher(())

    def _refresh_terms(self) -> None:
        terms = (tuple(self.interests.queries()), tuple(self.db.get_watchlist_keywords()))
        if terms != self._terms:
            self._searched, self._watched = TermMatcher(terms[0]), TermMatcher(terms[1])
            self._terms = terms
            self._ranked.clear()

    def score_row(self, row: Dict[str, Any], now: datetime) -> float:
        title, shelf = str(row["title"] or ""), str(row["shelf"] or "")
        wanted = shelf != "accesorios"   # quien busca un iPhone no busca su carcasa
        return score(
            float(row["best_price"]), row["backing_price"], parse_utc(row["dropped_at"] or row["received_at"]), now, shelf,
            searched=self._is_searched(row), watched=wanted and self._watched(title),
            is_error=row["kind"] == "glitch", announced_pct=float(row["discount_pct"] or 0), store_id=row["store_id"],
        )

    def _is_searched(self, row: Dict[str, Any]) -> bool:
        return row["shelf"] != "accesorios" and self._searched(str(row["title"] or ""))

    def add_scores(self, posts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Agrega `rank_score` y `searched` a publicaciones sueltas (lo que llega en vivo), sin descontar lo repetido."""
        self._refresh_terms()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for post in posts:
            row = self._as_row(post)
            post["rank_score"] = round(self.score_row(row, now), 2)
            post["searched"] = self._is_searched(row)
        return posts

    @staticmethod
    def _as_row(post: Dict[str, Any]) -> Dict[str, Any]:
        product = post["payload"].get("product") or post["payload"]
        return {**post, "title": product.get("title"), "dropped_at": post["payload"].get("dropped_at")}

    def top(self, limit: int, group: str = "", **filters: Any) -> List[Dict[str, Any]]:
        """
        Las mejores publicaciones que calzan con los filtros de `get_feed`, de mayor a menor, con `rank_score` y
        `group_total`: cuántas hay de su misma línea (`line_key`), aunque no quepan. Con `group`, solo las de esa línea.
        """
        self._refresh_terms()
        key = repr((limit, group, sorted(filters.items())))
        ranked = self._ranked.get(key)
        if ranked is None or time.monotonic() - ranked[0] > CACHE_SECONDS:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            rows = self.db.get_feed_outline(**filters)
            for row in rows:
                row["line"] = line_key(row["store_id"], row["title"], row["brand"], shelf=row["shelf"])
            rows = [row for row in rows if not group or row["line"] == group]
            for row in rows:
                row["score"] = self.score_row(row, now)
            ranked = (
                time.monotonic(), {row["id"]: (round(value, 2), row["line"]) for value, row in spread(rows)[:limit]},
                Counter(row["line"] for row in rows),
            )
            if len(self._ranked) > 50:
                self._ranked.clear()
            self._ranked[key] = ranked
        _, points, totals = ranked
        # Se vuelven a leer con los filtros: alguna pudo vencer desde que se ordenaron
        posts = self.db.get_feed(ids=list(points), limit=limit, **filters)
        for post in posts:
            post["rank_score"], line = points[post["id"]]
            post["group_total"] = totals[line]
            post["searched"] = self._is_searched(self._as_row(post))
        return sorted(posts, key=lambda p: -p["rank_score"])
