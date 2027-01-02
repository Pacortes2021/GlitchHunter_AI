"""Portada: publicar toda baja comprobada, mostrar las mejores primero y recordar lo que se ha buscado."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from glitchhunter_ai.core import home_rank
from glitchhunter_ai.core.backing import usual_before_drop
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.home_rank import HomeRanker, TermMatcher, line_key, score, spread
from glitchhunter_ai.core.interests import Interests
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def db(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "home.db")
    db.init_db()
    return db


@pytest.fixture
def pipeline(db):
    return GlitchHuntingPipeline(db=db, direct_reader=MagicMock())


def _item(pid, price, title, store="falabella", normal=None, **extra):
    return ProductItem(
        id=pid, store_id=store, store_name=store, title=title, category="tecnologia", current_price=price,
        normal_price=normal or price, url=f"https://x.cl/{pid}", source="direct", **extra)


def _stamp(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _seen(db, item, *points):
    """El producto tal como lo conocíamos: points = (días atrás, precio)."""
    db.upsert_product(item)
    with db.get_connection() as conn:
        conn.execute("DELETE FROM price_history WHERE product_id = ?;", (item.id,))
        conn.executemany("INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?);",
                         [(item.id, p, _stamp(d)) for d, p in sorted(points, reverse=True)])


def _days(start, end, price):
    return [(d / 2, price) for d in range(int(end * 2), int(start * 2) + 1)]


def _home(db):
    return {p["product_id"]: p for p in db.get_feed(verified_only=True, active_only=True)}


# --- publicar toda baja comprobada ---------------------------------------------------------------------------------

def test_days_already_on_sale_do_not_count_as_the_usual_price():
    samples = [(p, _stamp(d)) for d, p in sorted(_days(30, 11, 200000) + _days(10, 0.5, 100000), reverse=True)]
    usual = usual_before_drop(samples, 100000, NOW)
    assert usual["price"] == 200000
    assert abs((NOW - usual["since"]).total_seconds() / 86400 - 10) < 0.1
    # Siempre valió lo mismo: no hay baja ni fecha de baja
    flat = usual_before_drop([(100000, _stamp(d)) for d in range(20, 0, -1)], 100000, NOW)
    assert flat["price"] == 100000 and flat["since"] is None


@pytest.mark.parametrize("title,usual,price", [
    ("Freidora de Aire Thomas 13 L", 192990, 139990),            # baja de 27%: bajo los mínimos de antes
    ("Polerón Hombre Canguro Negro", 29990, 22990),              # ahorro de $7.000
    ("Silla Gamer ASUS ROG con Soporte Lumbar", 349990, 199990), # "soporte" la hacía parecer un accesorio
    ("iPhone 15 Pro 256GB Reacondicionado", 1249990, 709990),
])
def test_every_confirmed_drop_reaches_the_home_page(db, pipeline, title, usual, price):
    _seen(db, _item("p1", usual, title), *_days(20, 1, usual))
    pipeline.process_store_products("falabella", [_item("p1", price, title)], send_notifications=False)
    post = _home(db)["p1"]
    assert post["backing"] == "historial" and post["backing_price"] == usual
    assert post["discount_pct"] == pytest.approx((usual - price) / usual * 100, abs=0.1)


def test_a_drop_found_days_later_is_published_with_its_date(db, pipeline):
    title = "Volante Thrustmaster T598"
    _seen(db, _item("p1", 449990, title), *_days(30, 6, 739990), *_days(5.5, 0.5, 449990))
    pipeline.process_store_products("falabella", [_item("p1", 449990, title)], send_notifications=False)
    dropped = datetime.fromisoformat(_home(db)["p1"]["payload"]["dropped_at"])
    assert 5 < (NOW - dropped).total_seconds() / 86400 < 6


@pytest.mark.parametrize("points,price,extra", [
    (_days(20, 1, 100000), 100000, {"normal": 200000}),                 # la tienda dice -50% y siempre valió lo mismo
    (_days(20, 1, 100000), 90000, {}),                                  # baja de 10%
    (_days(20, 3, 100000) + _days(2, 1, 150000), 100000, {}),           # subió dos días y volvió a su precio
    (_days(20, 1, 200000), 100000, {"in_stock": False}),
])
def test_what_did_not_really_drop_stays_out(db, pipeline, points, price, extra):
    _seen(db, _item("p1", price, "Parlante JBL Flip 6"), *points)
    pipeline.process_store_products("falabella", [_item("p1", price, "Parlante JBL Flip 6", **extra)], send_notifications=False)
    assert "p1" not in _home(db)


def test_products_known_for_a_few_days_need_three_of_them(db):
    _seen(db, _item("nuevo", 100000, "Tablet A"), *_days(4, 0.5, 200000))
    _seen(db, _item("conocido", 100000, "Tablet B"), *_days(25, 24, 200000), *_days(23.5, 5, 100000), *_days(4.5, 1, 200000))
    _seen(db, _item("recien", 100000, "Tablet C"), *_days(2, 0.5, 200000))
    assert db.find_backing("nuevo", "falabella", "Tablet A", 100000)
    assert not db.find_backing("conocido", "falabella", "Tablet B", 100000)
    assert not db.find_backing("recien", "falabella", "Tablet C", 100000)


def test_a_hidden_post_is_confirmed_instead_of_published_again(db, pipeline):
    title = "Notebook Lenovo Ideapad Slim 3"
    _seen(db, _item("p1", 399990, title), (0.5, 399990))
    first = db.publish_feed_offer("deal", "p1", "falabella", 399990, 40, {"title": title, "url": "https://x.cl/p1"})
    assert first and "p1" not in _home(db)
    _seen(db, _item("p1", 399990, title), *_days(20, 1, 599990))   # más adelante sí hay historial
    pipeline.process_store_products("falabella", [_item("p1", 399990, title)], send_notifications=False)
    posts = db.get_feed()
    assert [p["id"] for p in posts] == [first] and posts[0]["backing_price"] == 599990


def test_an_unconfirmed_variant_does_not_hide_a_confirmed_one(db, pipeline):
    title = "Zapatilla Nike Pegasus 41"
    _seen(db, _item("talla-40", 59990, title), (0.5, 59990))
    assert db.publish_feed_offer("deal", "talla-40", "falabella", 59990, 40, {"title": title, "url": "https://x.cl/40"})
    _seen(db, _item("talla-41", 119990, title), *_days(20, 1, 119990))
    pipeline.process_store_products("falabella", [_item("talla-41", 59990, title)], send_notifications=False)
    assert set(_home(db)) == {"talla-41"}


# --- mejores primero -----------------------------------------------------------------------------------------------

def test_score_prefers_real_savings_recent_drops_and_what_is_wanted():
    notebook = score(599990, 899990, NOW, NOW, "notebooks")
    tshirt = score(5990, 11990, NOW, NOW, "ropa_calzado")
    assert notebook > tshirt
    assert score(599990, 899990, NOW - timedelta(days=15), NOW, "notebooks") < notebook
    assert score(5990, 11990, NOW, NOW, "ropa_calzado", searched=True) > tshirt
    # Lo que solo anuncia la tienda va detrás de cualquier baja comprobada, y un repuesto caro no gana por su precio
    assert score(5990, None, NOW, NOW, "ropa_calzado", announced_pct=90) < tshirt
    assert score(1200000, 2400000, NOW, NOW, "automotriz") < notebook
    assert score(15000, 70000, NOW, NOW, "herramientas", store_id="marsella") < score(15000, 30000, NOW, NOW, "hogar")


def test_one_store_cannot_fill_the_top():
    rows = [{"score": 60.0 - i * 0.1, "store_id": "gap", "shelf": "ropa_calzado", "line": "gap", "id": i} for i in range(20)]
    rows.append({"score": 45.0, "store_id": "abc", "shelf": "notebooks", "line": "abc|hp", "id": 99})
    assert [r["id"] for _, r in spread(rows)].index(99) < 5


def test_line_key_joins_small_stores_and_product_lines():
    assert line_key("gap", "Polera Blanca") == line_key("gap", "Jeans Azul")
    assert line_key("pcexpress", "Monitor Gamer LG 27") != line_key("pcexpress", "Audífonos Logitech G535")
    assert line_key("falabella", "Polera Blanca Basement", "Basement") == line_key("falabella", "Jeans Basement", "basement")
    assert line_key("falabella", "Notebook HP 15") != line_key("falabella", "Smart TV LG")
    assert line_key("falabella", "Notebook HP 15 8GB") == line_key("falabella", "Notebook HP Victus")


def test_terms_match_the_product_and_not_its_accessories():
    wanted = TermMatcher(["iphone", "ps5"])
    assert wanted("Apple iPhone 16 128GB Negro") and wanted("Consola PS5 Slim")
    assert not wanted("Funda para iPhone 16") and not wanted("Notebook HP 15")
    assert not TermMatcher([])("Apple iPhone 16")


def test_feed_can_be_asked_best_first(db, monkeypatch):
    from fastapi.testclient import TestClient

    from glitchhunter_ai.web import server

    for pid, title, usual, price in (
        ("polera", "Polera Hombre Basica", 19990, 9990),
        ("notebook", "Notebook Lenovo Ideapad 5 16GB", 899990, 549990),
        ("buscado", "Zapatilla Mujer Snoopy", 39990, 19990),
        ("calza", "Calza Mujer Deportiva", 19990, 9990),
    ):
        _seen(db, _item(pid, price, title), *_days(20, 1, usual))
        db.publish_feed_offer("deal", pid, "falabella", price, 50, {
            "product_id": pid, "store_id": "falabella", "title": title, "url": f"https://x.cl/{pid}", "current_price": price})
    interests = Interests(db)
    interests.remember("snoopy")
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "home_ranker", HomeRanker(db, interests))
    client = TestClient(server.app)
    posts = client.get("/api/feed?order=best&verified_only=true&active_only=true").json()
    assert {p["product"]["id"] for p in posts[:2]} == {"notebook", "buscado"}
    assert [p["rank_score"] for p in posts] == sorted((p["rank_score"] for p in posts), reverse=True)
    assert [p["product"]["id"] for p in posts if p["searched"]] == ["buscado"]
    assert len(client.get("/api/feed?order=best&limit=2").json()) == 2
    # Por fecha sigue igual, y lo que llega en vivo trae su puntaje para ubicarse en la lista
    recent = client.get("/api/feed").json()
    assert [p["product"]["id"] for p in recent] == ["calza", "buscado", "notebook", "polera"]
    assert all(isinstance(p["rank_score"], float) for p in recent)


def test_group_totals_count_what_does_not_fit(db):
    for i in range(5):
        pid = f"polera-{i}"
        _seen(db, _item(pid, 9990, f"Polera Gap Modelo {i}", store="gap"), *_days(20, 1, 19990))
        db.publish_feed_offer("deal", pid, "gap", 9990, 50, {"title": f"Polera Gap Modelo {i}", "url": f"https://x.cl/{pid}"})
    ranker = HomeRanker(db, Interests(db))
    top = ranker.top(2, active_only=True)
    assert len(top) == 2 and top[0]["group_total"] == 5
    assert len(ranker.top(100, group="gap|ropa_calzado", active_only=True)) == 5
    assert ranker.top(100, group="gap|hogar", active_only=True) == []


def test_ranking_is_cached_but_expired_posts_leave_at_once(db, monkeypatch):
    _seen(db, _item("p1", 50000, "Parlante Sony"), *_days(20, 1, 100000))
    db.publish_feed_offer("deal", "p1", "falabella", 50000, 50, {"title": "Parlante Sony", "url": "https://x.cl/p1"})
    ranker = HomeRanker(db, Interests(db))
    assert len(ranker.top(10, active_only=True)) == 1
    with db.get_connection() as conn:
        conn.execute("UPDATE offer_feed SET status = 'expired';")
    assert ranker.top(10, active_only=True) == []


# --- lo que se ha buscado ------------------------------------------------------------------------------------------

def test_searches_are_remembered_without_half_typed_words(db):
    interests = Interests(db)
    for query in ("ps5", "odys", "Odyssey  G5", "odyssey g", "ps5", "a"):
        interests.remember(query)
    assert interests.queries() == ["ps5", "odyssey g5"]
    assert interests.recent()[0]["n"] == 2
    interests.forget("PS5")
    assert Interests(db).queries() == ["odyssey g5"]


def test_store_readers_also_look_up_recent_searches(db):
    db.add_watchlist_keyword("lg c4")
    assert db.get_scan_keywords() == db.get_watchlist_keywords()
    Interests(db).remember("carhartt")
    assert db.get_scan_keywords()[0] == "carhartt" and "lg c4" in db.get_scan_keywords()


def test_section_shows_the_best_of_each_search(db):
    catalog = (
        ("baja", "Consola PS5 Slim Digital", 399990, 399990, _days(20, 1, 549990)),
        ("sin-confirmar", "Consola PS5 Pro", 699990, 999990, [(0.2, 699990)]),
        ("siempre-igual", "Juego PS5 Spider-Man 2", 29990, 59990, _days(20, 0.5, 29990)),
        ("funda", "Funda para PS5 Slim", 9990, 29990, [(0.2, 9990)]),
        ("usado", "Consola PS5 Reacondicionada", 299990, 599990, [(0.2, 299990)]),
    )
    for pid, title, price, normal, points in catalog:
        _seen(db, _item(pid, price, title, normal=normal), *points)
    interests = Interests(db)
    assert interests.offers() == []
    interests.remember("ps5")
    offers = interests.offers()
    assert offers[0]["product_id"] == "baja" and offers[0]["asked"] == "ps5"
    assert {o["product_id"] for o in offers} <= {"baja", "sin-confirmar"}


def test_searches_endpoint(db, monkeypatch):
    from fastapi.testclient import TestClient

    from glitchhunter_ai.web import server

    monkeypatch.setattr(server, "interests", Interests(db))
    client = TestClient(server.app)
    assert client.post("/api/searches", json={"q": "carhartt"}).json() == {"saved": True}
    assert client.post("/api/searches", json={"q": "x y"}, headers={"Origin": "https://otro.cl"}).status_code == 403
    data = client.get("/api/searches").json()
    assert [q["q"] for q in data["queries"]] == ["carhartt"] and data["offers"] == []
    assert client.delete("/api/searches?q=carhartt").json() == {"queries": []}


def test_saved_searches_expire(db, monkeypatch):
    interests = Interests(db)
    interests.remember("ps5")
    from glitchhunter_ai.core import interests as module
    later = datetime.now(timezone.utc) + timedelta(days=module.KEEP_DAYS + 1)
    monkeypatch.setattr(module, "_utc_now", lambda: later)
    assert interests.queries() == []
    assert home_rank.TermMatcher(interests.queries())("Consola PS5") is False
