"""Buscador del catálogo, watchlist por palabras completas y portada repartida entre las tiendas."""

from datetime import datetime, timedelta, timezone
import re
import sqlite3
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.live_search import LiveSearch, matches_query
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.search import (
    ACCESSORY, MENTION, PRODUCT, loosely_matches, parse_query, relevance, tokens, watch_pattern, watch_text, watches,
)
from glitchhunter_ai.scrapers.direct_reader import DirectStoreReader, supports_live_search


def _item(pid, title, price=10000, normal=20000, store="paris", hours_ago=0.0, category="otros"):
    seen = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return ProductItem(
        id=pid, store_id=store, store_name=store, title=title, category=category, current_price=price,
        normal_price=normal, url=f"https://www.{store}.cl/{pid}", timestamp=seen.isoformat())


@pytest.fixture()
def db(tmp_path):
    database = PriceDatabase(db_path=tmp_path / "b.db")
    database.init_db()
    return database


def _place(title, query):
    return relevance(title, parse_query(query), tokens(query))


@pytest.mark.parametrize("query,title,expected", [
    ("playstation 5", "Consola Sony PlayStation 5 Slim", PRODUCT),
    ("playstation 5", "JUEGO PS5 EA SPORTS FC26", PRODUCT),
    ("ps5", "Consola Playstation 5", PRODUCT),
    ("playstation 5", "Astro Bot Rescue Mission Playstation VR PS4", None),
    ("playstation 5", "Gamepad Análogo PC Modelo PlayStation 2", None),
    ("playstation 5", "Audífonos Gamer Hs65 Surround 7.1 PC PS5 Xbox", MENTION),
    ("notebook lenovo", "Notebook Lenovo IdeaPad Slim 3", PRODUCT),
    ("notebook lenovo", "bateria para notebook lenovo p/n 40y6797", ACCESSORY),
    ("bateria notebook lenovo", "bateria para notebook lenovo p/n 40y6797", ACCESSORY),   # "para" sigue sin escribirse
    ("batería para notebook", "Bateria para notebook Lenovo", PRODUCT),
    ("iphone 16", "Apple iPhone16 128GB", PRODUCT),
    ("iphone 16", "iPhone 16e 128GB", None),
    ("iphone 16", "iPhone 15 16GB", None),
    ("zapatillas nike", "Zapatilla Nike Hombre", PRODUCT),
    ("ssd 512gb", "SSD Kingston 512 GB", PRODUCT),
    ("rtx 4070", "Tarjeta RTX 4070Ti Super", PRODUCT),
    ("wh1000xm5", "Audífonos Sony WH-1000XM5", PRODUCT),
    ("tv 55", "Televisor LG 55 pulgadas", PRODUCT),
])
def test_relevance(query, title, expected):
    assert _place(title, query) == expected


def test_search_puts_products_before_accessories_and_drops_old_prices(db):
    db.upsert_products_batch([
        _item("a", "Bateria para Notebook Lenovo", 5000, 50000),
        _item("b", "Notebook Lenovo IdeaPad", 400000, 500000),
        _item("c", "Notebook Lenovo ThinkPad", 300000, 330000),
        _item("viejo", "Notebook Lenovo Legion", 100000, 900000, hours_ago=24 * 9),
        _item("antes", "Notebook Lenovo Yoga", 100000, 900000, hours_ago=72),
    ])
    assert [r["product_id"] for r in db.search_products("notebook lenovo")] == ["b", "c", "antes", "a"]
    assert [r["product_id"] for r in db.search_products("notebooks LENOVO", sort="price")] == ["c", "b", "antes", "a"]
    assert [r["product_id"] for r in db.search_products("notebook lenovo", limit=1)] == ["b"]


def test_search_puts_first_what_really_dropped(db):
    db.upsert_products_batch([_item("falsa", "Freidora Oster", 30000, 100000), _item("real", "Freidora Philips", 70000, 100000)])
    with db.get_connection() as conn:
        conn.executemany("INSERT INTO price_history (product_id, price, timestamp) VALUES ('real', 100000, datetime('now', ?));",
                         [("-6 days",), ("-4 days",), ("-2 days",)])
    rows = db.search_products("freidora")
    assert [(r["product_id"], r["story"]["kind"]) for r in rows] == [("real", "real"), ("falsa", "new")]


def test_search_finds_the_word_being_typed(db):
    db.upsert_product(_item("a", "Tablet iPad Air"))
    assert [r["product_id"] for r in db.search_products("ip")] == ["a"]
    assert db.search_products("i") == []
    assert db.search_products('"; DROP') == []


def test_search_index_follows_the_catalog(db, tmp_path):
    assert db._has_search_index
    db.upsert_products_batch([_item("a", "Parlante JBL"), _item("b", "Parlante Sony")])
    db.upsert_product(_item("a", "Audífonos JBL"))
    assert [r["product_id"] for r in db.search_products("jbl")] == ["a"]
    assert [r["product_id"] for r in db.search_products("parlante")] == ["b"]
    with db.get_connection() as conn:
        conn.execute("DELETE FROM products WHERE id = 'b';")
        assert conn.execute("SELECT COUNT(*) FROM product_search;").fetchone()[0] == 1
        # Un índice que dejó de calzar (base restaurada, VACUUM) se rehace al partir
        conn.execute("DELETE FROM product_search;")
    assert db.search_products("audifonos") == []
    again = PriceDatabase(db_path=tmp_path / "b.db")
    again.init_db()
    assert [r["product_id"] for r in again.search_products("audifonos")] == ["a"]


def test_search_works_without_the_index(db):
    db.upsert_product(_item("a", "Refrigerador Samsung"))
    db._has_search_index = False
    assert [r["product_id"] for r in db.search_products("refrigeradores samsung")] == ["a"]


def test_index_failure_does_not_stop_the_radar(db, monkeypatch):
    monkeypatch.setattr(db, "_begin_write", MagicMock(side_effect=sqlite3.OperationalError("no such module: fts5")))
    with db.get_connection() as conn:
        conn.execute("DELETE FROM product_search;")
    db.upsert_product(_item("z", "Lavadora LG"))
    with db.get_connection() as conn:
        conn.execute("DELETE FROM product_search;")
    db._prepare_search_index()
    assert db._has_search_index is False
    assert [r["product_id"] for r in db.search_products("lavadora")] == ["z"]


# ---------------------------------------------------------------- búsqueda en vivo
def test_live_results_respect_the_number():
    assert not matches_query("EA FC 26 PlayStation 4", ["playstation", "5"])
    assert matches_query("Juego PS5 God of War", ["playstation", "5"])
    assert not loosely_matches("Cualquier cosa", parse_query("--"))


def test_live_search_orders_accessories_last(db):
    reader = MagicMock()
    reader.search.side_effect = lambda store, q: [
        _item("funda", "Funda iPhone 16", 1000, 10000, store), _item("tel", "iPhone 16 128GB", 700000, 800000, store)]
    live = LiveSearch(MagicMock(direct_reader=reader), workers=2)
    live.stores = ["sony"]
    job = live.start("iphone 16")
    for _ in range(200):
        snap = live.snapshot(job["id"])
        if snap["finished"]:
            break
        import time
        time.sleep(0.01)
    assert [r["product_id"] for r in snap["results"]] == ["tel", "funda"]


def test_live_search_never_asks_falabella():
    """Su buscador responde 403 y la pausa de 10 minutos detenía la lectura de toda la tienda."""
    reader = DirectStoreReader()
    reader._get_html = MagicMock(side_effect=AssertionError("no debe pedir nada"))
    assert not supports_live_search("falabella")
    assert reader.search("falabella", "ps5") == []


# ---------------------------------------------------------------- watchlist
@pytest.mark.parametrize("keyword,title,expected", [
    ("ps5", "Eucerin Sun Loción FPS50+", False), ("ps5", "Control DualSense PS5", True),
    ("levis", "Soporte para televisores", False), ("levis", "Jeans Hombre Levi's 512", True), ("levis", "Polera LEVIS", True),
    ("cat", "Cable de red Cat6 3 m", False), ("cat", "Botín Cuero CAT", True),
    ("oled", "Moledora de carne Orion", False), ("oled", "Smartwatch AMOLED", False), ("oled", 'TV LG OLED 55"', True),
    ("nike", "Teclado Machenike", False), ("nike", "Zapatilla Nike", True),
    ("iphone 16 pro", "Apple iPhone16 Pro 256GB", True), ("iphone 16 pro", "iPhone 16 128GB", False),
    ("rtx 4070", "RTX 4070Ti", True), ("ssd 2tb", "SSD Kingston 2TB", True), ("ssd 2tb", "SSD Kingston 512GB", False),
    ("macbook pro", 'MacBook Neo 13" Chip A18 Pro', False), ("sony wh-1000xm5", "AUDÍFONOS SONY WH 1000XM5", True),
])
def test_watchlist_matches_whole_words(keyword, title, expected):
    assert watches(keyword, watch_text(title)) is expected


def test_watch_pattern_is_plain_enough_for_the_page():
    for keyword in ("ps5", "sony wh-1000xm5", "a+b (c)", "***"):
        assert "(?<" not in watch_pattern(keyword) and "(?P" not in watch_pattern(keyword)
        re.compile(watch_pattern(keyword))
    assert not watches("***", "cualquier cosa")


# ---------------------------------------------------------------- portada
def _publish(db, store, n, name="Producto", start=0, price=5000, discount=40.0):
    for i in range(start, start + n):
        pid = f"{store}-{i}"
        db.publish_feed_offer(
            kind="deal", product_id=pid, store_id=store, best_price=price, discount_pct=discount,
            payload={"product_id": pid, "store_id": store, "title": f"{name} {store} {i}", "category": "otros",
                     "current_price": price, "normal_price": price * 2})


def test_balanced_feed_shows_every_store(db, monkeypatch):
    import glitchhunter_ai.web.server as server
    monkeypatch.setattr(server, "db", db)
    _publish(db, "falabella", 3, name="Televisor", price=300000)
    _publish(db, "paris", 1, discount=90.0)
    _publish(db, "paris", 4, start=1)
    _publish(db, "weplay", 40)
    client = TestClient(server.app)

    def stores(**params):
        cards = client.get("/api/feed", params={"limit": 12, **params}).json()
        assert [c["feed_id"] for c in cards] == sorted((c["feed_id"] for c in cards), reverse=True)
        return [c["product"]["store_id"] for c in cards], [c["product"]["id"] for c in cards]

    assert set(stores()[0]) == {"weplay"}
    names, ids = stores(balanced=True)
    assert {s: names.count(s) for s in set(names)} == {"falabella": 3, "paris": 5, "weplay": 4}
    assert "paris-0" in ids                                    # la de mayor descuento, aunque no sea la más nueva
    assert set(stores(balanced=True, max_price=10000)[0]) == {"paris", "weplay"}
    assert set(stores(category="televisores")[0]) == {"falabella"}
    assert set(stores(category="juguetes", limit=100)[0]) == {"weplay"}   # lo dice la tienda: el título no

    assert client.get("/api/feed/counts").json() == {
        "stores": {"falabella": 3, "paris": 5, "weplay": 40}, "categories": {"televisores": 3, "juguetes": 40, "otros": 5}}
    db.add_watchlist_keyword("televisor falabella 1")
    assert stores(watchlist=True)[1] == ["falabella-1"]


def test_search_endpoint_explains_each_price(db, monkeypatch):
    import glitchhunter_ai.web.server as server
    monkeypatch.setattr(server, "db", db)
    db.upsert_product(_item("a", "Cafetera Oster", hours_ago=3))
    client = TestClient(server.app)
    row = client.get("/api/search", params={"q": "cafetera"}).json()["results"][0]
    assert row["story"] == "new" and row["relevance"] == PRODUCT and row["seen_at"].endswith("+00:00")
    assert client.get("/api/search", params={"q": "cafetera", "sort": "otro"}).status_code == 422
    db.add_watchlist_keyword("oster")
    entry = client.get("/api/watchlist").json()["entries"][0]
    assert re.search(entry["pattern"], watch_text("Cafetera Oster"))
