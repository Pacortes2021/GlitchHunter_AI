"""
Tests de los lectores por tienda (ritmo propio y carriles rápido/recorrido), del carril rápido de
Shopify y del buscador (catálogo guardado y búsqueda en vivo en las tiendas).
"""

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.live_search import LiveSearch, matches_query
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline
from glitchhunter_ai.core.scheduler import DEEP, HOT, StoreScheduler, parse_interval_overrides
from glitchhunter_ai.scrapers.direct_reader import (
    BIG_HOT_MAX_PAGES,
    CATEGORY_MAX_PAGES,
    HOT_LANE_STORES,
    SHOPIFY_STORES,
    DirectStoreReader,
    StoreBackoff,
    magento_has_sale_section,
    pick_shopify_sale_collection,
)

FIXTURES = Path(__file__).parent / "fixtures"


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _product(pid, store="sony", price=50000, normal=100000, title="Audífonos Sony WH-1000XM5"):
    return ProductItem(id=pid, store_id=store, store_name=store, title=title, category="audio",
                       current_price=price, normal_price=normal, url=f"https://x.cl/{pid}", source="direct")


# ---------------------------------------------------------------- planificador
def test_scheduler_hot_lane_fixed_and_deep_lane_adapts():
    clock = _Clock()
    sched = StoreScheduler(hot_interval=60, deep_interval=180, deep_min=60, deep_max=900, clock=clock)
    sched.add("gap", HOT)
    sched.add("gap", DEEP)
    clock.t += 31   # las primeras lecturas se reparten dentro de los primeros 30 s
    assert set(sched.due()) == {("gap", HOT), ("gap", DEEP)}
    assert sched.due() == []          # en lectura: no se vuelven a entregar
    sched.done("gap", DEEP, count=100, fresh=5)
    sched.done("gap", HOT, count=50, fresh=0)
    lanes = {(r["store_id"], r["lane"]): r for r in sched.snapshot()}
    assert lanes[("gap", DEEP)]["interval_s"] == 90      # trajo ofertas nuevas: la mitad
    assert lanes[("gap", HOT)]["interval_s"] == 60       # el carril rápido no cambia
    clock.t += 61
    assert sched.due() == [("gap", HOT)]
    sched.done("gap", HOT, 50, 0)
    clock.t += 30
    assert sched.due() == [("gap", DEEP)]                 # 91 s después del inicio de su lectura
    sched.done("gap", DEEP, count=0, fresh=0, ok=False)   # no respondió: el doble
    assert {(r["lane"]): r["interval_s"] for r in sched.snapshot()}[DEEP] == 180


def test_scheduler_deep_interval_bounds_and_speed():
    clock = _Clock()
    sched = StoreScheduler(hot_interval=60, deep_interval=180, deep_min=60, deep_max=900, clock=clock)
    sched.add("weplay", DEEP)
    for _ in range(6):
        clock.t += 1000
        sched.due()
        sched.done("weplay", DEEP, count=40, fresh=3)
    assert sched.lanes[("weplay", DEEP)].interval == 60
    for _ in range(8):
        clock.t += 1000
        sched.due()
        sched.done("weplay", DEEP, count=0, fresh=0)
    assert sched.lanes[("weplay", DEEP)].interval == 900
    sched.speed = 0.5   # modo evento
    clock.t += 1000
    sched.due()
    sched.done("weplay", DEEP, count=0, fresh=0)
    assert sched.lanes[("weplay", DEEP)].next_at == clock.t + 450


def test_parse_interval_overrides():
    assert parse_interval_overrides("gap=60, falabella = 90,bad,x=-1,y=abc") == {"gap": 60.0, "falabella": 90.0}


# ---------------------------------------------------------------- carriles del lector
def _vtex_response(products, total, status=206):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = products
    resp.headers = {"resources": f"0-49/{total}"}
    return resp


def test_vtex_hot_and_deep_lanes_are_separate():
    products = json.loads((FIXTURES / "vtex_sony.json").read_text(encoding="utf-8"))
    client = MagicMock()
    client.get.return_value = _vtex_response(products, total=120)
    reader = DirectStoreReader(client=client, backoff=StoreBackoff(clock=_Clock()))
    assert len(reader.fetch_hot("sony")) == 3
    assert [c.kwargs["params"]["O"] for c in client.get.call_args_list] == ["OrderByBestDiscountDESC"]
    client.get.reset_mock()
    reader.fetch_deep("sony", pages=2)
    assert [c.kwargs["params"]["O"] for c in client.get.call_args_list] == ["OrderByReleaseDateDESC"] * 2


def test_magento_hot_lane_only_for_sale_sections():
    assert magento_has_sale_section("dbs") and magento_has_sale_section("weplay")
    assert not magento_has_sale_section("stoked")
    assert "dbs" in HOT_LANE_STORES and "stoked" not in HOT_LANE_STORES and "sony" in HOT_LANE_STORES
    client = MagicMock()
    reader = DirectStoreReader(client=client, backoff=StoreBackoff(clock=_Clock()))
    assert reader.fetch_hot("stoked") == []
    client.get.assert_not_called()


def test_pick_shopify_sale_collection():
    cols = [
        {"handle": "hombre", "title": "Hombre", "products_count": 300},
        {"handle": "cyber-day", "title": "Cyber Day", "products_count": 0},
        {"handle": "zapatillas-en-oferta", "title": "Zapatillas en oferta", "products_count": 40},
        {"handle": "sale", "title": "Sale", "products_count": 12},
    ]
    assert pick_shopify_sale_collection(cols) == "sale"                  # nombre exacto primero
    assert pick_shopify_sale_collection(cols[:3]) == "zapatillas-en-oferta"
    assert pick_shopify_sale_collection(cols[:2]) is None                 # vacía o sin coincidencia


def test_shopify_turns_alternate_sale_collection_and_catalog():
    products = json.loads((FIXTURES / "shopify_columbia.json").read_text(encoding="utf-8"))["products"]

    def fake_get(url, params=None, timeout=None):
        resp = MagicMock()
        resp.status_code = 200
        if url.endswith("/collections.json"):
            resp.json.return_value = {"collections": [{"handle": "outlet", "title": "Outlet", "products_count": 9}]}
        else:
            resp.json.return_value = {"products": products}
        return resp

    client = MagicMock()
    client.get.side_effect = fake_get
    clock = _Clock()
    reader = DirectStoreReader(client=client, backoff=StoreBackoff(clock=clock))
    reader.clock = clock
    first = list(SHOPIFY_STORES)[0]

    store, lane, items = reader.fetch_shopify_next()          # 1) carril rápido: descubre la colección
    assert (store, lane, items) == (first, "hot", []) and reader._shopify_sale[first] == "outlet"
    assert reader.fetch_shopify_next() is None                  # respeta el espaciado global
    clock.t += 91
    store, lane, items = reader.fetch_shopify_next()          # 2) recorrido del catálogo
    assert (store, lane, len(items)) == (first, "deep", 3)
    assert client.get.call_args.args[0].endswith("/products.json")
    clock.t += 91
    reader.fetch_shopify_next()                                # 3) descubre la siguiente tienda
    for s in SHOPIFY_STORES:
        reader._shopify_sale.setdefault(s, None)
    reader._shopify_hot_turn = 0
    clock.t += 91
    reader.fetch_shopify_next()                                # 4) recorrido
    clock.t += 91
    store, lane, items = reader.fetch_shopify_next()          # 5) colección de ofertas de la primera
    assert (store, lane, len(items)) == (first, "hot", 3)
    assert client.get.call_args.args[0].endswith("/collections/outlet/products.json")


# ---------------------------------------------------------------- ofertas frescas y procesamiento por tienda
def test_count_fresh_deals_and_process_store_products(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "r.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())
    pipeline.telegram_dispatcher.send_alert = MagicMock(return_value=True)
    a = _product("sony-a", price=50000)
    b = _product("sony-b", price=90000)       # 10%: no es oferta
    alerts, fresh = pipeline.process_store_products("sony", [a, b, a], send_notifications=False)
    assert fresh == 1
    assert pipeline.count_fresh_deals([a]) == 0                             # ya conocido al mismo precio
    assert pipeline.count_fresh_deals([_product("sony-a", price=45000)]) == 1   # bajó de precio
    assert not pipeline._scan_lock.locked()


# ---------------------------------------------------------------- buscador
def test_search_products_ignores_accents_and_case(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "s.db")
    db.init_db()
    db.upsert_product(_product("x-1", title="Cafetera Oster Café Expreso", price=40000, normal=80000))
    db.upsert_product(_product("x-2", title="Cafe molido 250g", price=5000, normal=5000))
    db.upsert_product(_product("x-3", title="Hervidor eléctrico", price=10000, normal=20000))
    rows = db.search_products("CAFÉ")
    assert [r["product_id"] for r in rows] == ["x-1", "x-2"]               # ordenado por descuento
    assert rows[0]["discount_pct"] == 50.0 and rows[0]["best_price"] == 40000
    assert [r["product_id"] for r in db.search_products("cafe", only_discounted=True)] == ["x-1"]
    assert db.search_products("electrico oster") == []                      # todas las palabras
    assert db.search_products(" ") == []


def test_matches_query_requires_half_the_words():
    assert matches_query("Audífonos Sony WH-1000XM5", ["audifonos", "bluetooth"])
    assert not matches_query("Parlante JBL", ["audifonos", "bluetooth"])
    assert not matches_query("Audífonos Sony", ["audifonos", "bluetooth", "jbl"])


def test_live_search_runs_all_stores_and_saves_results(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "l.db")
    db.init_db()
    reader = MagicMock()
    reader.search.side_effect = lambda store, q: (
        [_product(f"{store}-1", store=store, title="Audífonos Sony")] if store in ("sony", "ripley") else []
    )
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=reader)
    pipeline.telegram_dispatcher.send_alert = MagicMock(return_value=True)
    search = LiveSearch(pipeline, workers=4)
    job = search.start("  audífonos   ")
    assert search.start("AUDIFONOS")["id"] == job["id"]          # misma búsqueda: se reutiliza
    for _ in range(100):
        snap = search.snapshot(job["id"])
        if snap["finished"]:
            break
        time.sleep(0.05)
    assert snap["finished"] and snap["done_stores"] == snap["total_stores"] == len(search.stores)
    assert {r["product_id"] for r in snap["results"]} == {"sony-1", "ripley-1"}
    assert snap["results"][0]["source"] == "live" and snap["results"][0]["discount_pct"] == 50.0
    for _ in range(100):   # lo encontrado queda guardado en el catálogo
        if db.get_product("sony-1"):
            break
        time.sleep(0.05)
    assert db.get_product("sony-1") is not None


def test_search_endpoints(monkeypatch):
    from fastapi.testclient import TestClient
    import glitchhunter_ai.web.server as server

    client = TestClient(server.app)
    monkeypatch.setattr(server.db, "search_products", MagicMock(return_value=[
        {"product_id": "sony-a", "store_id": "sony", "title": "Audífonos", "best_price": 1, "discount_pct": 10,
         "last_updated": "2026-01-01 00:00:00",
         "story": {"kind": "new", "since": datetime(2026, 1, 1), "days": 1.0, "usual": None, "drop_pct": None}}
    ]))
    res = client.get("/api/search", params={"q": "audifonos"})
    assert res.status_code == 200 and res.json()["results"][0]["source"] == "radar"
    assert client.get("/api/search", params={"q": "a"}).status_code == 422
    monkeypatch.setattr(server.live_search, "start", MagicMock(return_value=None))
    assert client.post("/api/search/live", json={"q": "audifonos"}).status_code == 429
    assert client.get("/api/search/live/nope").status_code == 404
    assert client.get("/api/readers").json()["active"] in (True, False)


def test_search_without_results_does_not_pause_store():
    def page(text, status=200):
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        return resp

    client = MagicMock()
    reader = DirectStoreReader(client=client, backoff=StoreBackoff(clock=_Clock()))
    client.get.return_value = page("<html><p>Tu búsqueda no obtuvo resultados.</p></html>")
    assert reader.search("weplay", "freidora") == []
    assert reader.search("ripley", "zzzz") == []
    assert not reader.backoff.is_paused("weplay") and not reader.backoff.is_paused("ripley")
    # Una verificación anti-bot o un 403 sí pausan la tienda
    client.get.return_value = page("<html>Please complete the captcha</html>")
    reader.search("weplay", "freidora")
    assert reader.backoff.is_paused("weplay")
    client.get.return_value = page("", status=403)
    reader.search("ripley", "tv")
    assert reader.backoff.is_paused("ripley")


# ---------------------------------------------------------------- alertas sin descuento
def test_magento_view_urls_use_product_number_not_category():
    from glitchhunter_ai.scrapers.product_ids import canonical_product_id

    a = "https://volcom.cl/catalog/product/view/id/472043/s/hombre-calzado-zapatillas-gris-7z210/category/4742/"
    b = "https://volcom.cl/catalog/product/view/id/519395/s/hombre-accesorios-calcetines/category/4742/"
    assert canonical_product_id("volcom", a) == "volcom-472043"
    assert canonical_product_id("volcom", b) == "volcom-519395"
    assert canonical_product_id("volcom", "https://volcom.cl/zapatillas-fusion.html") == "volcom-zapatillas-fusion"


def test_drop_only_vs_history_reports_history_discount():
    from glitchhunter_ai.ai_detector.math_detector import MathAnomalyDetector

    item = _product("marsella-x", store="marsella", price=85944, normal=85944, title="Equilibrador de carga A5298")
    ev = MathAnomalyDetector().evaluate(item, baseline_price=447992)
    assert ev["is_glitch_candidate"] and ev["reference_is_baseline"]
    assert round(ev["discount_percentage"]) == 81 and ev["reference_price"] == 447992
    # Con rebaja visible en la tienda la referencia sigue siendo el precio tachado
    ev2 = MathAnomalyDetector().evaluate(_product("m-2", price=20000, normal=100000), baseline_price=100000)
    assert not ev2["reference_is_baseline"] and ev2["discount_percentage"] == 80


def test_no_price_error_alert_with_zero_discount(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "z.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock(), confirm_with_store=False)
    pipeline.telegram_dispatcher.send_alert = MagicMock(return_value=True)
    pipeline.math_detector.evaluate = MagicMock(return_value={
        "is_glitch_candidate": True, "is_suspicious": True, "is_math_glitch": True, "is_missing_zero": False,
        "discount_percentage": 0.0, "absolute_savings_clp": 0.0, "confidence_score": 60.0,
    })
    item = _product("volcom-1", store="volcom", price=14990, normal=14990, title="Calcetines Full Stone 3 pack")
    assert pipeline.process_product(item, send_notifications=False) is None
    assert db.get_feed(limit=10) == []


def test_store_split_between_radars(monkeypatch):
    """RADAR_ONLY_STORES / RADAR_SKIP_STORES reparten las tiendas entre dos radares sin solaparse."""
    from glitchhunter_ai import config
    from glitchhunter_ai.core.continuous_reader import RECHECK_KEY, SHOPIFY_KEY, ContinuousReader

    blocked = {"ripley", "paris", "sodimac", list(SHOPIFY_STORES)[0]}
    pipeline = MagicMock()
    pipeline.direct_reader = DirectStoreReader(client=MagicMock())

    monkeypatch.setattr(config, "RADAR_ONLY_STORES", set())
    monkeypatch.setattr(config, "RADAR_SKIP_STORES", blocked)
    server = ContinuousReader(pipeline, workers=2, hot_interval=60, deep_interval=180, deep_min=60, deep_max=900)
    server_stores = {s for (s, _) in server.scheduler.lanes if s != RECHECK_KEY} | set(pipeline.direct_reader.shopify_stores)
    assert not (server_stores & blocked)
    assert (SHOPIFY_KEY, "turno") in server.scheduler.lanes
    server.pool.shutdown(wait=False)

    monkeypatch.setattr(config, "RADAR_ONLY_STORES", blocked)
    monkeypatch.setattr(config, "RADAR_SKIP_STORES", set())
    home_reader = DirectStoreReader(client=MagicMock())
    pipeline.direct_reader = home_reader
    home = ContinuousReader(pipeline, workers=2, hot_interval=60, deep_interval=180, deep_min=60, deep_max=900)
    home_stores = {s for (s, _) in home.scheduler.lanes if s not in (SHOPIFY_KEY, RECHECK_KEY)} | set(home_reader.shopify_stores)
    assert home_stores == blocked
    assert home_reader.shopify_stores == [list(SHOPIFY_STORES)[0]]
    home.pool.shutdown(wait=False)

    live = LiveSearch(pipeline, workers=2)
    assert set(live.stores) <= blocked and "ripley" in live.stores


def test_hot_only_store_reads_offers_but_nothing_else(monkeypatch):
    """Con RADAR_HOT_ONLY_STORES el servidor lee las ofertas de Paris, sin buscador, recorrido ni fichas."""
    from glitchhunter_ai import config
    from glitchhunter_ai.core.continuous_reader import ContinuousReader

    monkeypatch.setattr(config, "RADAR_ONLY_STORES", set())
    monkeypatch.setattr(config, "RADAR_SKIP_STORES", {"paris", "ripley"})
    monkeypatch.setattr(config, "RADAR_HOT_ONLY_STORES", {"paris"})
    pipeline = MagicMock()
    pipeline.direct_reader = DirectStoreReader(client=MagicMock())
    server = ContinuousReader(pipeline, workers=2, hot_interval=60, deep_interval=180, deep_min=60, deep_max=900)
    server.pool.shutdown(wait=False)
    assert [lane for (s, lane) in server.scheduler.lanes if s == "paris"] == ["hot"]
    assert not [lane for (s, lane) in server.scheduler.lanes if s == "ripley"]
    assert "paris" not in LiveSearch(pipeline, workers=2).stores
    assert not config.store_enabled("paris")   # la confirmación por ficha también queda fuera


def test_shopify_rotation_with_no_enabled_shops_does_nothing():
    reader = DirectStoreReader(client=MagicMock())
    reader.shopify_stores = []
    assert reader.fetch_shopify_next() is None
    reader.client.get.assert_not_called()


def test_shopify_alias_covers_all_shopify_stores(monkeypatch):
    from glitchhunter_ai import config
    first = list(SHOPIFY_STORES)[0]
    monkeypatch.setattr(config, "RADAR_ONLY_STORES", set())
    monkeypatch.setattr(config, "RADAR_SKIP_STORES", {"shopify", "ripley"})
    assert not config.store_enabled(first) and not config.store_enabled("ripley")
    assert config.store_enabled("pcfactory")
    monkeypatch.setattr(config, "RADAR_ONLY_STORES", {"shopify", "ripley"})
    monkeypatch.setattr(config, "RADAR_SKIP_STORES", set())
    assert config.store_enabled(first) and config.store_enabled("ripley")
    assert not config.store_enabled("pcfactory")


def test_shopify_uses_plain_identified_client():
    from glitchhunter_ai.scrapers.direct_reader import SHOPIFY_USER_AGENT

    reader = DirectStoreReader()
    assert reader.shopify_client is not reader.client                 # no la imitación de navegador
    assert reader.shopify_client.headers["User-Agent"] == SHOPIFY_USER_AGENT
    injected = MagicMock()
    assert DirectStoreReader(client=injected).shopify_client is injected


def test_shopify_sale_collection_ignores_product_lines_named_black():
    cols = [{"handle": "black-hole", "title": "Black Hole", "products_count": 40},
            {"handle": "black-friday", "title": "Black Friday", "products_count": 12}]
    assert pick_shopify_sale_collection(cols) == "black-friday"
    assert pick_shopify_sale_collection(cols[:1]) is None


def test_category_pagination_rotates_pages_and_wraps():
    seen_urls = []
    empty_on_call = set()
    duplicate_three = False
    calls = 0
    reader = DirectStoreReader(client=MagicMock(), backoff=StoreBackoff(clock=_Clock()))

    def _make_item(store_id, category_hint, idx=1):
        return ProductItem(
            id=f"{store_id}-item-{idx}", store_id=store_id, store_name=store_id.title(),
            title=f"Smartphone Pro 5G {idx}", category=category_hint,
            current_price=199990, normal_price=299990,
            url=f"https://example.com/{store_id}/{idx}", source="direct",
        )

    def fake_listing(store_id, url, category_hint, tolerant=False):
        nonlocal calls
        calls += 1
        seen_urls.append(url)
        if calls in empty_on_call:
            return []
        if duplicate_three:
            return [_make_item(store_id, category_hint, idx) for idx in (1, 2, 3)]
        return [_make_item(store_id, category_hint, 1)]

    reader._listing = fake_listing
    seller_q = "?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS"
    base_fal = f"https://www.falabella.com/falabella-cl/category/cat720161/Smartphones{seller_q}"
    for _ in range(CATEGORY_MAX_PAGES + 1):
        reader.fetch_category("falabella", "smartphones")
    assert seen_urls == [base_fal] + [f"{base_fal}&page={p}" for p in range(2, CATEGORY_MAX_PAGES + 1)] + [base_fal]

    # Si una página intermedia devuelve [], vuelve de inmediato a la página 1 en la siguiente llamada.
    seen_urls.clear()
    empty_on_call.add(calls + 2)
    reader.fetch_category("ripley", "smartphones")
    reader.fetch_category("ripley", "smartphones")
    reader.fetch_category("ripley", "smartphones")
    assert seen_urls == [
        "https://simple.ripley.cl/tecno/celulares",
        "https://simple.ripley.cl/tecno/celulares?page=2",
        "https://simple.ripley.cl/tecno/celulares",
    ]

    # Si page=2 repite los mismos >=3 IDs que page=1, corta el recorrido y vuelve a página 1.
    seen_urls.clear()
    duplicate_three = True
    reader.fetch_category("falabella", "notebooks")
    reader.fetch_category("falabella", "notebooks")
    reader.fetch_category("falabella", "notebooks")
    assert seen_urls == [
        f"https://www.falabella.com/falabella-cl/category/cat70057/Notebooks{seller_q}",
        f"https://www.falabella.com/falabella-cl/category/cat70057/Notebooks{seller_q}&page=2",
        f"https://www.falabella.com/falabella-cl/category/cat70057/Notebooks{seller_q}",
    ]

    # Paris alterna entre orden por defecto y mejor descuento (?sortby=best-discount+desc).
    seen_urls.clear()
    duplicate_three = False
    for _ in range(3):
        reader.fetch_category("paris", "smartphones")
    assert seen_urls == [
        "https://www.paris.cl/tecnologia/celulares/",
        "https://www.paris.cl/tecnologia/celulares/?sortby=best-discount+desc",
        "https://www.paris.cl/tecnologia/celulares/",
    ]

    seen_urls.clear()
    reader.fetch_category("abc", "smartphones")
    reader.fetch_category("abc", "smartphones")
    assert seen_urls[0] == "https://www.abc.cl/tecnologia/celulares/?sz=48"
    assert seen_urls[1] == "https://www.abc.cl/tecnologia/celulares/?sz=48&start=48"


def test_vtex_hot_lane_rotates_offsets_when_full_page():
    reader = DirectStoreReader(client=MagicMock(), backoff=StoreBackoff(clock=_Clock()))
    full_page = [
        ProductItem(
            id=f"sony-{i}", store_id="sony", store_name="Sony",
            title=f"Audífono Sony {i}", category="audio",
            current_price=49990, normal_price=99990,
            url=f"https://store.sony.cl/item-{i}/p", source="direct",
        )
        for i in range(50)
    ]
    offsets = []

    def fake_vtex_query(store_id, params):
        offsets.append(params["_from"])
        return list(full_page), 250

    reader._vtex_query = fake_vtex_query
    for _ in range(5):
        items = reader.fetch_hot("sony")
        assert len(items) == 50
    assert offsets == [0, 50, 100, 150, 200]   # siguen los descuentos grandes: continúa más atrás


def test_continuous_reader_batches_large_watchlist(tmp_path):
    from glitchhunter_ai.core.continuous_reader import ContinuousReader, WATCHLIST_BATCH_SIZE

    db = PriceDatabase(db_path=tmp_path / "wl_batch.db")
    db.init_db()
    reader = MagicMock()
    searched = []
    reader.search.side_effect = lambda sid, kw: searched.append((sid, kw)) or []
    reader.fetch_category.return_value = []
    pipe = GlitchHuntingPipeline(db=db, direct_reader=reader)
    kws = [f"kw{i:02d}" for i in range(12)]
    cr = ContinuousReader(
        pipe, workers=2, hot_interval=30.0, deep_interval=60.0, deep_min=20.0, deep_max=120.0,
        categories=[], watchlist_provider=lambda: kws,
    )

    _, calls1 = cr._fetch_with_calls("ripley", "recorrido")
    _, calls2 = cr._fetch_with_calls("ripley", "recorrido")
    cr.pool.shutdown(wait=False)
    assert WATCHLIST_BATCH_SIZE == 8
    assert len(searched) == 16
    assert [kw for _, kw in searched[:8]] == kws[:8]
    assert [kw for _, kw in searched[8:]] == kws[8:] + kws[:4]
    assert calls1 == 8 + len(cr.categories) and calls2 == 8 + len(cr.categories)


def test_publish_new_deals_includes_25pct_tech_with_30k_savings(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "tech25.db")
    db.init_db()
    pipe = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())
    pipe.telegram_dispatcher.send_alert = MagicMock(return_value=True)

    tech_item = ProductItem(
        id="rip-nb-4060", store_id="ripley", store_name="Ripley",
        title="Notebook Gamer Lenovo RTX 4060", category="notebooks",
        current_price=350000, normal_price=500000,
        url="https://simple.ripley.cl/nb-4060", source="direct",
    )
    cloth_item = ProductItem(
        id="rip-chaqueta", store_id="ripley", store_name="Ripley",
        title="Chaqueta Outdoor Impermeable Negra", category="ropa",
        current_price=84000, normal_price=120000,
        url="https://simple.ripley.cl/chaqueta", source="direct",
    )
    pipe.process_store_products("ripley", [tech_item, cloth_item], send_notifications=False)
    published = pipe.publish_new_deals()
    assert published == 1
    feed_pids = {p["product_id"] for p in db.get_feed(limit=10)}
    assert "rip-nb-4060" in feed_pids
    assert "rip-chaqueta" not in feed_pids


def test_live_search_pending_and_external_ingest(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "live_ext.db")
    db.init_db()
    reader = MagicMock()
    reader.search.return_value = []
    pipe = GlitchHuntingPipeline(db=db, direct_reader=reader)
    pipe.telegram_dispatcher.send_alert = MagicMock(return_value=True)

    ls = LiveSearch(pipe, workers=2)
    snap = ls.start("rtx 4070")
    assert snap is not None
    pending = ls.pending_jobs()
    assert any(j["id"] == snap["id"] and j["query"] == "rtx 4070" for j in pending)

    ext_item = ProductItem(
        id="rip-rtx-4070", store_id="ripley", store_name="Ripley",
        title="Tarjeta de Video MSI RTX 4070", category="componentes",
        current_price=499990, normal_price=699990,
        url="https://simple.ripley.cl/rtx-4070", source="direct",
    )
    added = ls.ingest_external_results(snap["id"], "ripley", [ext_item])
    assert added == 1
    updated = ls.snapshot(snap["id"])
    assert updated["count"] == 1
    assert updated["results"][0]["product_id"] == "rip-rtx-4070"


def test_best_deals_cheap_outlet_bulk_not_boosted():
    from glitchhunter_ai.core.best_deals import score_post

    outlet_post = {
        "kind": "glitch",
        "best_price": 5000,
        "discount_pct": 70.6,
        "payload": {
            "bulk_price_count": 5,
            "product": {"normal_price": 16990},
            "verdict": {"is_missing_zero": False, "absolute_savings_clp": 11990},
        },
    }
    score, reasons = score_post(outlet_post)
    assert "Error de precio verificado" not in reasons
    assert score < 70.0  # no recibe +15 (glitch) ni +4 (bulk_price_count)


def test_big_store_hot_lane_rotates_discount_sections():
    for big_store in ("falabella", "ripley", "paris", "sodimac", "abc"):
        assert big_store in HOT_LANE_STORES

    seen = []
    reader = DirectStoreReader(client=MagicMock(), backoff=StoreBackoff(clock=_Clock()))

    def fake_listing(store_id, url, category_hint, tolerant=False):
        seen.append((store_id, url, category_hint, tolerant))
        return [ProductItem(
            id=f"{store_id}-hot-{len(seen)}", store_id=store_id, store_name=store_id.title(),
            title="Smart TV OLED 55", category=category_hint,
            current_price=399990, normal_price=899990,
            url=f"https://example.com/{store_id}/hot/{len(seen)}", source="direct",
        )]

    reader._listing = fake_listing

    # Falabella: un turno lee los mayores descuentos y sus secciones (o lo más barato); el siguiente recorre todos los
    # departamentos: 50% o más de la tienda y marcas oficiales, y 70% o más de cualquier vendedor. Siempre dos peticiones.
    for _ in range(4):
        reader.fetch_hot("falabella")
    fal_urls = [u for s, u, _, _ in seen if s == "falabella"]
    assert len(fal_urls) == 8
    assert "/Tecnologia?" in fal_urls[0] and "discount=70%25" in fal_urls[0]
    assert "/Smartphones?" in fal_urls[1] and "discount=30%25" in fal_urls[1]
    assert "/Mujer?" in fal_urls[2] and "discount=50%25" in fal_urls[2] and "sellerId" in fal_urls[2]
    assert "/Mujer?" in fal_urls[3] and "discount=70%25" in fal_urls[3] and "sellerId" not in fal_urls[3]
    assert "/Electrohogar?" in fal_urls[4]   # la página anterior venía incompleta: pasa a la sección siguiente
    assert "/Smart-TV?" in fal_urls[5] and "asc" in fal_urls[5]
    assert "/Hombre?" in fal_urls[6] and "/Hombre?" in fal_urls[7]

    seen.clear()
    for _ in range(12):
        reader.fetch_hot("sodimac")
    assert not any("sortBy=" in u for _, u, _, _ in seen)   # excluido por su robots.txt

    seen.clear()
    for _ in range(BIG_HOT_MAX_PAGES + 1):
        reader.fetch_hot("ripley")
    rip_urls = [u for s, u, _, _ in seen if s == "ripley"]
    assert rip_urls[0].endswith("/outlet/tecno")
    assert rip_urls[1].endswith("/outlet/tecno?page=2")
    assert rip_urls[2].endswith(f"/outlet/tecno?page={BIG_HOT_MAX_PAGES}")
    assert rip_urls[3].endswith("/outlet/tecno/telefonia")

    seen.clear()
    reader.fetch_hot("paris")
    reader.fetch_hot("paris")
    paris_urls = [u for s, u, _, _ in seen if s == "paris"]
    assert all("?sortby=best-discount+desc" in u and "page=" not in u for u in paris_urls)
    assert paris_urls[0] != paris_urls[1]


def test_generic_marketplace_trap_filtering(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "trap.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())
    pipeline.telegram_dispatcher.send_alert = MagicMock(return_value=True)

    assert pipeline.is_generic_marketplace_trap("Smartwatch HK80 Negro AMOLED Bluetooth", brand="GENERICO")
    assert pipeline.is_generic_marketplace_trap("Audífonos Inalámbricos BT Modelo M1 Cat Gato", brand="Otro")
    assert pipeline.is_generic_marketplace_trap("Calculadora Solar de Escritorio Teclas Redondas Rosa Pastel")
    assert not pipeline.is_generic_marketplace_trap("Smartwatch Forerunner 165", brand="GARMIN")
    assert not pipeline.is_generic_marketplace_trap("Celular Galaxy S25 FE 256GB", brand="SAMSUNG")

    assert not pipeline._is_publishable_deal(
        {"product_id": "fal-hk80", "store_id": "falabella", "title": "Smartwatch HK80 Negro AMOLED",
         "brand": "GENERICO", "normal_price": 99990, "category": "tecnologia"},
        best_price=49990,
    )
    assert pipeline._is_publishable_deal(
        {"product_id": "fal-garmin", "store_id": "falabella", "title": "Smartwatch Forerunner 165",
         "brand": "GARMIN", "normal_price": 329990, "category": "tecnologia"},
        best_price=169990,
    )


def test_forwarder_coalesces_same_store_batches_when_queued(tmp_path):
    from glitchhunter_ai.core.forwarder import Forwarder

    qdir = tmp_path / "q_coalesce"
    posted = []

    def fake_post(url, body, headers, timeout):
        posted.append(json.loads(body))
        return 200

    fw = Forwarder("http://127.0.0.1:8090/", "clave", post=fake_post, sleep=lambda s: None, queue_dir=qdir)
    for idx in range(4):
        fw.submit("falabella", [ProductItem(
            id=f"fal-p-{idx}", store_id="falabella", store_name="Falabella",
            title=f"Monitor LG {idx}", category="monitores",
            current_price=199990, normal_price=299990, url=f"https://www.falabella.com/falabella-cl/product/{idx}",
        )], latency_ms=100.0 + idx)
    fw.submit("paris", [ProductItem(
        id="par-p-0", store_id="paris", store_name="Paris",
        title="Control PS5", category="consolas",
        current_price=69990, normal_price=99990, url="https://www.paris.cl/control-1.html",
    )])

    assert fw.send_one() is True
    assert len(posted) == 1
    assert posted[0]["store_id"] == "falabella"
    assert {p["id"] for p in posted[0]["products"]} == {"fal-p-0", "fal-p-1", "fal-p-2", "fal-p-3"}
    assert fw.pending() == 1
    assert fw.sent == 4
    assert fw.send_one() is True
    assert posted[1]["store_id"] == "paris"
    assert fw.pending() == 0
    assert list(qdir.glob("*.json")) == []


def test_database_persists_brand_and_seller(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "brand_seller.db")
    db.init_db()

    p1 = ProductItem(
        id="fal-tv-1", store_id="falabella", store_name="Falabella",
        title="Smart TV LG 55 OLED C4", category="televisores",
        current_price=699990, normal_price=1299990,
        url="https://www.falabella.com/falabella-cl/product/1",
        brand="LG", seller="FALABELLA",
    )
    p2 = ProductItem(
        id="par-ps5-1", store_id="paris", store_name="Paris",
        title="Consola PlayStation 5 Slim", category="consolas",
        current_price=429990, normal_price=699990,
        url="https://www.paris.cl/ps5-1.html",
        brand="Sony", seller="Cencosud",
    )
    db.upsert_product(p1)
    db.upsert_products_batch([p2])

    deals = {d["product_id"]: d for d in db.get_commercial_deals(min_discount=30, max_discount=90)}
    assert deals["fal-tv-1"]["brand"] == "LG"
    assert deals["fal-tv-1"]["seller"] == "FALABELLA"
    assert deals["par-ps5-1"]["brand"] == "Sony"
    assert deals["par-ps5-1"]["seller"] == "Cencosud"


def test_camouflaged_refurb_cat_noise_and_low_discount_games_filtered(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "quality2.db")
    db.init_db()
    db.add_watchlist_keyword("cat")
    db.add_watchlist_keyword("ps5")
    db.add_watchlist_keyword("playstation 5")
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())

    terms = pipeline._priority_terms()
    assert pipeline._priority_match("Cat Scratcher Onda con Bola Sisal – Juguete Rascador", terms) is None
    assert pipeline._priority_match("Audífonos EW45 In Ear TWS Bluetooth Forest Cat Verde", terms) is None
    assert pipeline._priority_match("Botín Intruder Hombre Cat Negro", terms) == "cat"
    assert pipeline._priority_match("Juego NBA2 K24 Kbryant Edision PS5", terms) is None
    assert pipeline._priority_match("Videojuego Nfs Unbound Video Juego Consola Playstation 5 Ps5", terms) is None
    assert pipeline._priority_match("Consola PlayStation 5 Slim 1TB", terms) == "playstation 5"
    assert pipeline._priority_match("Consola PS5 Slim Digital 1TB", terms) == "ps5"

    items = [
        ProductItem(id="fal-t490s", store_id="falabella", store_name="Falabella",
                    title="Notebook t490s i7 8va gen 8gb de ram SSD de 512gb",
                    category="notebooks", current_price=429990, normal_price=999990, url="https://x.cl/1"),
        ProductItem(id="fal-g4", store_id="falabella", store_name="Falabella",
                    title="NOTEBOOK ELITEBOOK 840 G4 INTEL CORE I5 3,10GHZ 8GB RAM 256GB",
                    category="notebooks", current_price=349990, normal_price=879990, url="https://x.cl/2"),
        ProductItem(id="fal-generic-nb", store_id="falabella", store_name="Falabella",
                    title="NOTEBOOK INTEL CORE I5 8 GB DE RAM Y DISCO SOLIDO",
                    category="notebooks", current_price=489990, normal_price=990000, url="https://x.cl/3"),
        ProductItem(id="fal-game18", store_id="falabella", store_name="Falabella",
                    title="Juego NBA2 K24 Kbryant Edision PS5",
                    category="consolas", current_price=59990, normal_price=72990, url="https://x.cl/4"),
        ProductItem(id="fal-argb", store_id="falabella", store_name="Falabella",
                    title="Controlador ARGB para Ventiladores PC, 3 Pines 5V",
                    category="componentes", current_price=7490, normal_price=15990, url="https://x.cl/5"),
        ProductItem(id="par-ps5-ok", store_id="paris", store_name="Paris",
                    title="Consola PlayStation 5 Slim Digital 1TB",
                    category="consolas", current_price=399990, normal_price=549990, url="https://x.cl/6"),
    ]
    db.upsert_products_batch(items)
    assert pipeline.publish_new_deals() == 1
    assert [p["product_id"] for p in db.get_feed()] == ["par-ps5-ok"]


def test_publish_new_deals_dedups_color_variants_and_interleaves_stores(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "variety.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())

    products = [
        ProductItem(id=f"fal-aud-{idx}", store_id="falabella", store_name="Falabella",
                    title=f"Audífonos Inalámbricos Sony WH-CH520 {color}",
                    category="audio", current_price=24990, normal_price=59990,
                    url=f"https://www.falabella.com/falabella-cl/product/aud-{idx}")
        for idx, color in enumerate(("Verde", "Negro", "Café", "Lila"))
    ]
    products.extend([
        ProductItem(id="fal-tv", store_id="falabella", store_name="Falabella",
                    title="Smart TV Samsung 50 4K", category="televisores",
                    current_price=249990, normal_price=499990, url="https://x.cl/f-tv"),
        ProductItem(id="sod-tal", store_id="sodimac", store_name="Sodimac",
                    title="Taladro Percutor DeWalt 20V", category="herramientas",
                    current_price=69990, normal_price=139990, url="https://x.cl/s-tal"),
        ProductItem(id="rip-cel", store_id="ripley", store_name="Ripley",
                    title="Celular Xiaomi Redmi Note 14", category="smartphones",
                    current_price=149990, normal_price=299990, url="https://x.cl/r-cel"),
    ])
    db.upsert_products_batch(products)
    published = pipeline.publish_new_deals()
    assert published == 4
    feed_titles = [p["payload"]["title"] for p in db.get_feed()]
    aud_count = sum(1 for t in feed_titles if "WH-CH520" in t)
    assert aud_count == 1
    stores_in_feed = {p["store_id"] for p in db.get_feed()}
    assert stores_in_feed == {"falabella", "sodimac", "ripley"}


def test_store_inflation_stats_does_not_flag_sale_stores_with_65_cutoff(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "infl65.db")
    db.init_db()
    now = datetime.now(timezone.utc)
    rows = [
        ProductItem(
            id=f"sod-{i}", store_id="sodimac", store_name="Sodimac",
            title=f"Herramienta Marca {i}", category="herramientas",
            current_price=49990 if i < 15 else 99990,
            normal_price=99990,   # 50% en el 50% de las filas (típico carril de ofertas, no >=65%)
            url=f"https://www.sodimac.cl/sodimac-cl/articulo/{100 + i}/item",
            timestamp=now,
        )
        for i in range(30)
    ]
    db.upsert_products_batch(rows)
    stats = db.get_store_inflation_stats()
    assert stats["sodimac"]["is_chronic_inflator"] is False


def test_parse_paris_cnstrc_products_extracts_brand_seller_and_discount():
    from glitchhunter_ai.scrapers.direct_reader import parse_paris_cnstrc_products

    payload = {
        "response": {
            "results": [
                {
                    "value": "Simulador de Conducción Driving Force Racing G29 Negro",
                    "data": {
                        "id": "999888",
                        "url": "https://beta.paris.cl/simulador-g29-MK1234ABCD.html",
                        "brand": "Logitech",
                        "sellers": ["Paris"],
                        "displayedPrice": 219990,
                        "discountPercentage": 37,
                        "image_url": "https://img.paris.cl/g29.jpg",
                    },
                },
                {
                    "value": "Audífonos Sin Link",
                    "data": {"id": "777", "slug": "audifonos-test-777999", "displayedPrice": 19990, "discountPercentage": 50},
                },
            ]
        }
    }
    items = parse_paris_cnstrc_products(payload, category_hint="gaming")
    assert len(items) == 2
    g29 = items[0]
    assert g29.id == "paris-mk1234abcd"
    assert g29.url == "https://www.paris.cl/simulador-g29-MK1234ABCD.html"
    assert g29.current_price == 219990.0
    assert g29.normal_price >= 340000.0
    assert g29.brand == "Logitech"
    assert g29.seller == "Paris"
    assert items[1].url == "https://www.paris.cl/audifonos-test-777999.html"


def test_apple_overpriced_duplicates_suppressed_and_tier1_prioritized(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "apple_tier.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())

    # Múltiples AirPods 4 y AirPods Max con variantes/sobreprecio + exceso de ropa tier2
    items = [
        ProductItem(id="par-ap4", store_id="paris", store_name="Paris", title="Apple AirPods 4",
                    category="audio", current_price=119990, normal_price=199990, url="https://x.cl/p-ap4"),
        ProductItem(id="fal-ap4-hi", store_id="falabella", store_name="Falabella", title="AirPods 4 2024 con USB-C",
                    category="audio", current_price=154990, normal_price=199990, url="https://x.cl/f-ap4-hi"),
        ProductItem(id="rip-ap4-hi", store_id="ripley", store_name="Ripley", title="APPLE AIRPODS 4",
                    category="audio", current_price=189990, normal_price=249990, url="https://x.cl/r-ap4-hi"),
        ProductItem(id="fal-max1", store_id="falabella", store_name="Falabella",
                    title="AirPods Max 2 MHWN4 Inalámbricos", category="audio",
                    current_price=697669, normal_price=907990, url="https://x.cl/f-m1"),
        ProductItem(id="fal-max2", store_id="falabella", store_name="Falabella",
                    title="AirPods Max 2 MHWM4 Inalámbricos", category="audio",
                    current_price=697669, normal_price=907990, url="https://x.cl/f-m2"),
        ProductItem(id="par-max-ok", store_id="paris", store_name="Paris",
                    title="Apple AirPods Max Naranja", category="audio",
                    current_price=449990, normal_price=649990, url="https://x.cl/p-max"),
    ]
    for i in range(18):
        items.append(ProductItem(
            id=f"col-ropa-{i}", store_id="colloky", store_name="Colloky",
            title=f"Polera Niño Algodón Diseño {i}", category="ropa_calzado",
            current_price=4990, normal_price=12990, url=f"https://www.colloky.cl/p-{i}",
        ))
    for i in range(6):
        items.append(ProductItem(
            id=f"fal-tv-{i}", store_id="falabella", store_name="Falabella",
            title=f"Smart TV LG 55 OLED Modelo {i}", category="televisores",
            current_price=599990, normal_price=1199990, url=f"https://www.falabella.com/tv-{i}",
        ))
    db.upsert_products_batch(items)
    pipeline.publish_new_deals()

    feed_ids = [p["product_id"] for p in db.get_feed()]
    assert "par-ap4" in feed_ids
    assert "fal-ap4-hi" not in feed_ids
    assert "rip-ap4-hi" not in feed_ids
    assert "par-max-ok" in feed_ids
    assert "fal-max1" not in feed_ids and "fal-max2" not in feed_ids
    assert sum(1 for pid in feed_ids if pid.startswith("col-ropa-")) <= 2


def test_knasta_opportunity_and_baseline_normal_price_backfill(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "knasta_opp.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())
    pipeline.telegram_dispatcher.send_alert = MagicMock(return_value=True)

    # Producto sin precio tachado (tipo PC Factory / ABC), con historial 30d previo más caro
    old_ts = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    mid_ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO products (id, store_id, title, category, url, current_price, normal_price, last_updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
            ("pcf-57363", "pcfactory", "SSD NVMe 2TB Kingston", "componentes", "https://www.pcfactory.cl/producto/57363", 199990, 199990, mid_ts),
        )
        conn.execute(
            "INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?);",
            ("pcf-57363", 199990, old_ts),
        )
        conn.execute(
            "INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?);",
            ("pcf-57363", 199990, mid_ts),
        )
    dropped = ProductItem(
        id="pcf-57363", store_id="pcfactory", store_name="PC Factory",
        title="SSD NVMe 2TB Kingston", category="componentes",
        current_price=119990, normal_price=119990,
        url="https://www.pcfactory.cl/producto/57363", source="direct",
    )
    pipeline.process_store_products("pcfactory", [dropped], send_notifications=False)
    row_after = db.get_product("pcf-57363")
    assert row_after["normal_price"] == 199990.0

    # Oportunidad Knasta (-15%, >=$20k ahorro, is_best_price): entra directo al feed
    kn_item = ProductItem(
        id="mercadolibre-mlc999111", store_id="mercadolibre", store_name="Mercado Libre Chile",
        title="Samsung Galaxy S25 128GB Dual Sim", category="smartphones",
        current_price=503991, normal_price=599990,
        url="https://www.mercadolibre.cl/p/MLC999111",
        source="knasta", knasta_state="OPPORTUNITY_BEST", knasta_has_habitual=True,
    )
    pipeline.process_product(kn_item, send_notifications=False)
    feed = db.get_feed()
    assert any(p["product_id"] == "mercadolibre-mlc999111" and p["payload"].get("evidence_source") == "knasta" for p in feed)


def test_social_radar_parsing_and_latency_benchmark(tmp_path):
    from glitchhunter_ai.scrapers.social_radar import (
        SocialChannelRadar,
        extract_store_url_from_rata_link,
        parse_descuentos_rata_html,
        parse_odum_html,
    )

    now = datetime(2026, 11, 17, 14, 0, 0, tzinfo=timezone.utc)
    rata_html = """
    <html><body>
      <a href="/oferta/52443/smart-tv-lg-c6-42-oled">
        <div class="card"><h6>Paris</h6><small>15min</small>
        <div class="font-weight-bold line-clamp--3">Smart TV LG C6 42" 4K UHD OLED</div>
        <span class="rata-font-poppins">$689.990</span>
        <small class="oferta-precio-anterior"><small>$1.099.990</small></small>
        </div>
      </a>
    </body></html>
    """
    rata_deals = parse_descuentos_rata_html(rata_html, now=now)
    assert len(rata_deals) == 1
    assert rata_deals[0]["external_id"] == "rata-52443"
    assert rata_deals[0]["store_id"] == "paris"
    assert rata_deals[0]["current_price"] == 689990.0
    assert rata_deals[0]["normal_price"] == 1099990.0
    assert rata_deals[0]["external_published_at"] == "2026-11-17 13:45:00"

    rata_link_html = '<a href="https://www.paris.cl/tv-lg-c6-42-MKC6OLED.html">Ir</a>'
    assert extract_store_url_from_rata_link(rata_link_html) == "https://www.paris.cl/tv-lg-c6-42-MKC6OLED.html"

    odum_html = """
    <div class="structItem">
      <div class="structItem-title">
        <span class="mercadolibre">MERCADO LIBRE📦</span>
        <a href="/tema/tv-55-4k-rokutv-239-990.67307/">TV 55" 4K con RokuTV $239.990</a>
      </div>
      <time datetime="2026-11-17T10:30:00-0300">Hoy</time>
    </div>
    """
    odum_deals = parse_odum_html(odum_html, now=now)
    assert len(odum_deals) == 1
    assert odum_deals[0]["external_id"] == "odum-67307"
    assert odum_deals[0]["store_id"] == "mercadolibre"
    assert odum_deals[0]["current_price"] == 239990.0

    # Benchmark: nosotros detectamos el LG C6 30 min ANTES que Descuentos Rata
    db = PriceDatabase(db_path=tmp_path / "bench.db")
    db.init_db()
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())
    early_ts = (now - timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO products (id, store_id, title, category, url, current_price, normal_price, last_updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
            ("paris-mkc6oled", "paris", 'Smart TV LG C6 42" 4K UHD OLED', "televisores",
             "https://www.paris.cl/tv-lg-c6-42-MKC6OLED.html", 689990, 1099990, early_ts),
        )
        conn.execute(
            "INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?);",
            ("paris-mkc6oled", 689990, early_ts),
        )

    radar = SocialChannelRadar(client=MagicMock())
    ingest_deals = [
        dict(rata_deals[0], store_url="https://www.paris.cl/tv-lg-c6-42-MKC6OLED.html", product_id="paris-mkc6oled"),
        dict(odum_deals[0], store_url="https://www.mercadolibre.cl/p/MLC777888", product_id="mercadolibre-mlc777888"),
    ]
    res = radar.ingest_social_deals(pipeline, ingest_deals)
    assert res["evaluated"] == 2
    assert res["ahead"] == 1
    assert res["captured"] == 1

    summary = db.get_social_benchmark_summary()
    assert summary["ahead"] == 1 and summary["captured"] == 1
    assert summary["avg_lead_minutes"] == 30.0
    assert summary["win_rate_pct"] == 100.0
