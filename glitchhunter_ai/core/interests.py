"""
Lo que se ha buscado en la página.

Buscar "odyssey" o "ps5" dice mejor que ningún formulario qué interesa. Las búsquedas recientes suben en la portada lo que
calza, se leen con más frecuencia en las tiendas y arman la sección "De lo que has buscado", que muestra también las
rebajas que aún no tienen historial para confirmarse.
"""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from glitchhunter_ai.core import home_rank
from glitchhunter_ai.core.backing import is_backed
from glitchhunter_ai.core.database import RECENT_SEARCHES_STATE as STATE_KEY
from glitchhunter_ai.core.pipeline import REFURBISHED_RE
from glitchhunter_ai.core.search import PRODUCT, tokens
from glitchhunter_ai.core.shelves import shelf_category

MAX_SAVED = 30
KEEP_DAYS = 45
TYPING_SECONDS = 120       # "odys" y luego "odyssey" es una sola búsqueda
ACTIVE_QUERIES = 12        # las que ordenan la portada
SECTION_QUERIES, PER_QUERY, SECTION_LIMIT = 8, 3, 18
SECTION_CACHE_SECONDS = 600
MIN_ANNOUNCED_PCT = 25.0   # rebaja de la tienda sin historial: desde aquí vale la pena mostrarla


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Interests:
    def __init__(self, db: Any) -> None:
        self.db = db
        self._lock = threading.Lock()
        self._section: Optional[Dict[str, Any]] = None

    def _load(self) -> List[Dict[str, Any]]:
        try:
            saved = json.loads(self.db.get_state(STATE_KEY) or "[]")
        except ValueError:
            return []
        oldest = (_utc_now() - timedelta(days=KEEP_DAYS)).isoformat()
        return [s for s in saved if s.get("q") and str(s.get("at") or "") >= oldest]

    def _save(self, searches: List[Dict[str, Any]]) -> None:
        self.db.set_state(STATE_KEY, json.dumps(searches[:MAX_SAVED], ensure_ascii=False))
        self._section = None

    def recent(self) -> List[Dict[str, Any]]:
        """[{'q', 'n': veces, 'at'}], de la más reciente a la más antigua."""
        return self._load()

    def queries(self, limit: int = ACTIVE_QUERIES) -> List[str]:
        return [s["q"] for s in self._load()[:limit]]

    def remember(self, query: str) -> bool:
        """Anota una búsqueda. Una palabra a medio escribir se reemplaza por la completa."""
        words = tokens(query)[:8]
        text = " ".join(words)
        if len(text) < 3 or len(text) > 60:
            return False
        now = _utc_now()
        with self._lock:
            searches = self._load()
            if searches:
                last = searches[0]
                typing = (now - datetime.fromisoformat(last["at"])).total_seconds() <= TYPING_SECONDS
                if typing and last["q"] != text and last["q"].startswith(text):
                    return False   # está borrando lo que escribió
                if typing and last["q"] != text and text.startswith(last["q"]):
                    searches.pop(0)
            known = next((s for s in searches if s["q"] == text), None)
            searches = [s for s in searches if s["q"] != text]
            self._save([{"q": text, "n": int((known or {}).get("n") or 0) + 1, "at": now.isoformat()}] + searches)
        return True

    def forget(self, query: str) -> None:
        text = " ".join(tokens(query)[:8])
        with self._lock:
            self._save([s for s in self._load() if s["q"] != text])

    def offers(self) -> List[Dict[str, Any]]:
        """
        Las mejores rebajas de hoy para cada búsqueda reciente, comprobadas o por confirmar (`story` lo dice). Quedan fuera
        las que llevan días al mismo precio, los accesorios y los reacondicionados que no bajaron contra su propio precio.
        """
        cached = self._section
        if cached and time.monotonic() - cached["at"] < SECTION_CACHE_SECONDS:
            return cached["offers"]
        queries = self.queries(SECTION_QUERIES)
        now = _utc_now().replace(tzinfo=None)
        fresh = (now - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
        groups, seen = [], set()
        for query in queries:
            found = []
            for row in self.db.search_products(query, limit=80):
                best, story = float(row["best_price"]), row["story"]
                real = story["kind"] == "real" and is_backed(best, story["usual"])
                title, shelf = str(row["title"]), shelf_category(str(row["title"]), str(row["store_id"]))
                if (
                    row["relevance"] != PRODUCT or row["product_id"] in seen or shelf == "accesorios"
                    or str(row["last_updated"])[:19] < fresh
                    or not real and (
                        story["kind"] == "flat" or REFURBISHED_RE.search(title)
                        or float(row["discount_pct"]) < MIN_ANNOUNCED_PCT or not is_backed(best, row["normal_price"]))
                ):
                    continue
                points = home_rank.score(
                    best, story["usual"] if real else None, story["since"], now, shelf, announced_pct=float(row["discount_pct"]), store_id=row["store_id"])
                found.append((points, home_rank.line_key(row["store_id"], title, shelf=shelf), {**row, "asked": query}))
            picked, lines = [], set()
            for _, line, row in sorted(found, key=lambda f: -f[0]):
                if line not in lines and len(picked) < PER_QUERY:
                    lines.add(line)
                    picked.append(row)
            seen.update(r["product_id"] for r in picked)
            groups.append(picked)
        offers = [g[i] for i in range(PER_QUERY) for g in groups if i < len(g)][:SECTION_LIMIT]
        self._section = {"at": time.monotonic(), "offers": offers}
        return offers
