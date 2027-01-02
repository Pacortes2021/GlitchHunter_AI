"""Respaldo real de las publicaciones, caducidad de errores y ofertas, y republicación de bajas repetidas."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from glitchhunter_ai.core.backing import usual_price
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.model_extractor import product_specs
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def db(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "feed.db")
    db.init_db()
    return db


def _product(db, pid, price, store="falabella", title="Celular Motorola Moto G47 256GB", normal=None):
    db.upsert_product(ProductItem(
        id=pid, store_id=store, store_name=store, title=title, category="celulares", current_price=price,
        normal_price=normal or price, url=f"https://x.cl/{pid}", in_stock=True))


def _history(db, pid, *points):
    """points = (días atrás, precio); reemplaza el historial del producto."""
    with db.get_connection() as conn:
        conn.execute("DELETE FROM price_history WHERE product_id = ?;", (pid,))
        conn.executemany(
            "INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?);",
            [(pid, p, (NOW - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")) for d, p in sorted(points, reverse=True)])


def _publish(db, pid, price, kind="deal", store="falabella", title="Celular Motorola Moto G47 256GB"):
    return db.publish_feed_offer(kind, pid, store, price, 40, {"title": title, "url": f"https://x.cl/{pid}"})


def _age(db, feed_id, days):
    with db.get_connection() as conn:
        conn.execute("UPDATE offer_feed SET received_at = ? WHERE id = ?;",
                     ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(), feed_id))


def test_usual_price_weighs_time_not_number_of_readings():
    t = lambda d: (NOW - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")   # noqa: E731
    # Estuvo 8 días a 100.000 y un solo día saltando entre precios bajos (muchas lecturas)
    samples = [(100000, t(9)), (100000, t(6)), (100000, t(3)), (60000, t(1)), (61000, t(0.9)), (60000, t(0.8)), (61000, t(0.7))]
    assert usual_price(samples, NOW)["price"] == 100000
    assert usual_price(samples[:2], NOW) is None


def test_backing_needs_history_and_a_real_drop(db):
    for pid, points, price in (
        ("confirmada", ((9, 300000), (6, 300000), (3, 300000)), 200000),
        ("poca-baja", ((9, 300000), (6, 300000), (3, 300000)), 270000),
        ("poco-historial", ((2, 300000), (1.5, 300000), (1, 300000)), 200000),
    ):
        _product(db, pid, price, title=f"Producto {pid}")
        _history(db, pid, *points)
        _publish(db, pid, price, title=f"Producto {pid}")
    posts = {p["product_id"]: p for p in db.get_feed()}
    assert posts["confirmada"]["backing"] == "historial" and posts["confirmada"]["backing_price"] == 300000
    assert posts["poca-baja"]["backing"] == "" and posts["poco-historial"]["backing"] == ""
    assert [p["product_id"] for p in db.get_feed(verified_only=True)] == ["confirmada"]


def test_a_short_price_rise_is_not_the_usual_price(db):
    # Reloj de Falabella: 199.990, dos días a 369.990 y "rebajado" a 229.990. Lo conocíamos hacía 12 días
    points = ((16, 369990), (8, 199990), (7, 199990), (6, 369990), (5, 369990), (4.1, 369990), (4, 229990))
    _product(db, "reloj", 229990, title="Reloj GT")
    _history(db, "reloj", *points)
    assert db.find_backing("reloj", "falabella", "Reloj GT", 229990, published=NOW - timedelta(days=4)) is None
    # Leído pocas veces, pero siempre al mismo precio: se mantuvo entre una lectura y otra
    _product(db, "mueble", 200000, title="Mueble")
    _history(db, "mueble", (20, 300000), (12, 300000), (1, 300000))
    assert db.find_backing("mueble", "falabella", "Mueble", 200000)["price"] == 300000


def test_market_backing_uses_the_cheapest_other_store(db):
    title = "Notebook HP 15-fd0100la 16GB 512GB"
    for store, price in (("paris", 500000), ("ripley", 900000), ("pcfactory", 950000)):
        _product(db, f"{store}-n", price, store=store, title=title)
    # 40% bajo la mediana, pero otra tienda lo vende casi igual
    assert db.find_backing("falabella-n", "falabella", title, 480000) is None
    backed = db.find_backing("falabella-n", "falabella", title, 380000)
    assert backed == {"source": "mercado", "price": 500000.0, "count": 3}
    assert db.find_backing("falabella-n", "falabella", title, 90000) is None   # suele ser otro producto


def test_error_needs_one_day_of_history_and_becomes_a_deal_after_three_days(db):
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock())
    payload = {"product": {"store_id": "falabella", "title": "TV", "url": "https://x.cl/tv", "current_price": 50000,
                           "normal_price": 400000}, "verdict": {"baseline_30d": 250000}}
    for pid in ("tv", "repuesto"):
        _product(db, pid, 50000, title=pid)
    _history(db, "tv", (1.5, 250000), (1, 250000), (0.5, 250000))
    feed_id = db.publish_feed_offer("glitch", "tv", "falabella", 50000, 87, payload)
    assert db.publish_feed_offer("glitch", "repuesto", "ascparts", 5000, 91, {"product": {"title": "Fusor"}})
    assert [p["id"] for p in db.get_feed(verified_only=True)] == [feed_id]   # sin historial no va a la portada
    assert pipeline.retire_old_errors() == 0
    _age(db, feed_id, 3.1)
    assert pipeline.retire_old_errors() == 1
    post = db.get_feed(kind="deal")[0]
    assert (post["id"], post["payload"]["was_error"], post["payload"]["normal_price"]) == (feed_id, True, 250000)


def test_offer_expires_after_a_month_at_the_same_price(db):
    _product(db, "a", 90000, normal=150000)
    feed_id = _publish(db, "a", 90000)
    db.refresh_feed_statuses()
    assert db.get_feed()[0]["status"] == "active"
    _age(db, feed_id, 31)
    db.refresh_feed_statuses()
    assert (db.get_feed()[0]["status"], db.get_feed()[0]["expired_reason"]) == ("expired", "stable_price")


def test_drop_is_published_again_after_the_price_went_up(db):
    """Caso real: Moto G47 a 229.990, sube a 399.990 y vuelve a 229.990."""
    _product(db, "g47", 229990)
    _history(db, "g47", (12, 399990), (8, 229990), (6, 399990), (5.5, 399990), (0, 229990))
    first = _publish(db, "g47", 229990)
    _age(db, first, 8)
    second = _publish(db, "g47", 229990)
    assert second and second != first
    assert _publish(db, "g47", 229990) is None          # una sola vez por baja
    _age(db, second, 5)
    assert _publish(db, "g47", 229990) is None          # no ha vuelto a subir desde entonces


def test_old_history_without_card_price_is_not_a_drop(db, monkeypatch):
    """El historial antiguo guardaba el precio sin tarjeta: 1.399.990 siempre, y con tarjeta 999.990."""
    from glitchhunter_ai.core import database

    monkeypatch.setattr(database, "CARD_PRICE_HISTORY_FROM", (NOW - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"))
    for pid, before in (("igual", 1399990), ("bajo", 2399990)):
        db.upsert_product(ProductItem(
            id=pid, store_id="falabella", store_name="Falabella", title=f"Celular {pid}", category="celulares",
            current_price=1399990, card_price=999990, normal_price=2399990, url=f"https://x.cl/{pid}", in_stock=True))
        _history(db, pid, (9, before), (6, before), (3, before), (1.5, 999990), (1, 999990))
    assert db.find_backing("igual", "falabella", "Celular igual", 999990) is None
    assert db.get_baseline_price("igual") == pytest.approx(999990, abs=2)
    assert db.find_backing("bajo", "falabella", "Celular bajo", 999990)["price"] == pytest.approx(1714275, rel=0.01)


def test_one_loose_high_reading_is_not_a_new_drop(db):
    """La tienda a veces responde sin el precio con tarjeta: una lectura a 6.099.990 y vuelve a 4.299.990."""
    _product(db, "tv", 4299990)
    _history(db, "tv", (9, 4299990), (6, 4299990), (2, 6099990), (1.99, 4299990), (0, 4299990))
    _age(db, _publish(db, "tv", 4299990), 8)
    assert _publish(db, "tv", 4299990) is None


def test_repost_waits_when_the_price_swings_within_days(db):
    _product(db, "o", 229990)
    _history(db, "o", (9, 399990), (2, 229990), (1.5, 399990), (1, 399990), (0, 229990))
    first = _publish(db, "o", 229990)
    _age(db, first, 2)
    assert _publish(db, "o", 229990) is None
    _age(db, first, 4)
    assert _publish(db, "o", 229990)


def test_repost_tells_the_lower_price_already_seen(db):
    _product(db, "z", 100000)
    _history(db, "z", (12, 200000), (8, 80000), (5, 200000), (4.5, 200000), (0, 100000))
    _age(db, _publish(db, "z", 80000), 8)
    _publish(db, "z", 100000)
    assert db.get_feed()[0]["payload"]["previous_low"]["price"] == 80000


def test_repeated_drop_reaches_the_candidate_query(db):
    _product(db, "g47", 229990, normal=459990)
    _history(db, "g47", (12, 399990), (8, 229990), (6, 399990), (5.5, 399990), (0, 229990))
    first = _publish(db, "g47", 229990)
    ids = lambda: [r["product_id"] for r in db.get_commercial_deals(limit=10, unpublished_only=True)]   # noqa: E731
    assert ids() == []
    _age(db, first, 8)
    assert ids() == ["g47"]


def test_old_posts_get_their_backing_reviewed(db):
    _product(db, "v", 200000)
    _history(db, "v", (9, 300000), (6, 300000), (3, 300000))
    _publish(db, "v", 200000)
    with db.get_connection() as conn:
        conn.execute("UPDATE offer_feed SET backing = NULL;")
    assert db.review_missing_backing() == 1 and db.review_missing_backing() == 0
    assert db.get_feed()[0]["backing"] == "historial"


def test_card_shows_backing_group_and_estimated_before(db):
    from glitchhunter_ai.web.server import format_feed_post

    row = {"store_id": "paris", "title": "Zapatilla Skechers Mujer Go Walk", "brand": "SKECHERS", "current_price": 37194,
           "normal_price": 61990 - 3, "url": "https://www.paris.cl/z.html", "discount_pct": 40, "savings_clp": 24793}
    db.publish_feed_offer("deal", "paris-z", "paris", 37194, 40, row)
    card = format_feed_post(db.get_feed()[0])
    assert card["backing"] is None and card["group_key"] == "paris|skechers" and card["before_estimated"] is True
    post = dict(db.get_feed()[0], store_id="kliper", backing="mercado", backing_price=50000.0, backing_count=2)
    card = format_feed_post(post)
    assert card["group_key"] == "kliper|ropa_calzado" and card["before_estimated"] is False
    assert (card["real_discount"]["source"], card["real_discount"]["reference"]) == ("mercado", 50000.0)
    # Más barato que cualquier otra tienda aunque aquí cueste lo de siempre: la rebaja es contra la otra tienda
    card = format_feed_post(dict(post, real_reference={"price": 37000.0, "days": 9}))
    assert (card["real_discount"]["reference"], card["usual_price"]) == (50000.0, 37000.0)


@pytest.mark.parametrize("title, gb", [
    ("SSD Kingston DC600M 1.92TB SATA", 1920), ("SSD Samsung PM893 1.92T Enterprise", 1920),
    ("Disco 3,84 TB", 3840), ("Memoria 1.024 GB", 1024), ("SSD 2TB NVMe", 2000), ("SSD 960GB", 960),
])
def test_capacity_with_decimals(title, gb):
    assert gb in product_specs(title).values()


def test_best_deals_puts_backed_offers_first(db):
    from glitchhunter_ai.core.best_deals import BestDealsCurator

    _product(db, "real", 70000, title="Cafetera real", normal=100000)
    _history(db, "real", (9, 100000), (6, 100000), (3, 100000))
    db.publish_feed_offer("deal", "real", "falabella", 70000, 30, {
        "title": "Cafetera real", "url": "https://x.cl/real", "normal_price": 100000, "savings_clp": 30000})
    _product(db, "inflada", 400000, store="paris", title="Lavadora inflada", normal=2000000)
    db.publish_feed_offer("deal", "inflada", "paris", 400000, 80, {
        "title": "Lavadora inflada", "url": "https://x.cl/inflada", "normal_price": 2000000, "savings_clp": 1600000})
    assert [p["product_id"] for p in BestDealsCurator(db).rank(only_active=True)] == ["real", "inflada"]
