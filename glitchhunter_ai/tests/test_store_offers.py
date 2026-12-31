"""Rebajas que anuncian las tiendas: se leen todas, se filtran por su porcentaje y se dice si el precio bajó de verdad."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

from glitchhunter_ai.core.backing import price_story
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.scrapers.direct_reader import DirectStoreReader, parse_paris_cnstrc_products

NOW = datetime(2027, 3, 1, 12, 0)


def _samples(*runs):
    """runs = (precio, días que duró), del más antiguo al más nuevo y hasta NOW, con una lectura cada 12 horas."""
    out, start = [], NOW - timedelta(days=sum(days for _, days in runs))
    for price, days in runs:
        for i in range(int(days * 2)):
            out.append((price, (start + timedelta(hours=12 * i)).strftime("%Y-%m-%d %H:%M:%S")))
        start += timedelta(days=days)
    return out


@pytest.mark.parametrize("runs, kind, days, usual", [
    (((109990, 10), (69990, 3)), "real", 3, 109990),      # bajó de verdad hace 3 días
    (((39990, 44),), "flat", 44, None),                    # siempre a ese precio, aunque diga "antes $333.250"
    (((63490, 10), (79990, 2)), "flat", 2, 63490),         # antes costaba menos
    (((105000, 10), (100000, 2)), "flat", 2, 105000),      # casi no bajó
    (((109990, 10), (69990, 40)), "flat", 40, 109990),     # bajó hace más de un mes: ya es su precio
    (((5990, 2),), "new", 2, None),                        # falta historial
    ((), "new", 0, None),
])
def test_price_story(runs, kind, days, usual):
    story = price_story(_samples(*runs), runs[-1][0] if runs else 5990, NOW)
    assert (story["kind"], round(story["days"]), story["usual"]) == (kind, days, usual)


def test_one_short_high_reading_is_not_a_drop():
    samples = [(99990, (NOW - timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S")),
               (19990, (NOW - timedelta(hours=19)).strftime("%Y-%m-%d %H:%M:%S"))]
    assert price_story(samples, 19990, NOW)["kind"] == "new"


@pytest.fixture
def db(tmp_path):
    database = PriceDatabase(db_path=tmp_path / "ofertas.db")
    database.init_db()
    return database


def _item(pid, price, normal, store="paris", **extra):
    return ProductItem(id=pid, store_id=store, store_name=store.title(), title=f"Producto {pid}", category="hogar",
                       current_price=price, normal_price=normal, url=f"https://www.{store}.cl/{pid}.html", **extra)


def test_store_offers_include_what_the_channel_never_published(db):
    db.upsert_products_batch([
        _item("respaldo", 39990, 333250), _item("comoda", 69990, 400000), _item("poco", 90000, 100000),
        _item("agotado", 1000, 10000, in_stock=False), _item("antiguo", 1000, 10000),
        _item("falda", 5000, 30000, store="falabella", seller="Tienda Externa"),
    ])
    now = datetime.now(timezone.utc)
    with db.get_connection() as conn:
        conn.execute("DELETE FROM price_history;")
        conn.execute("UPDATE products SET last_updated = datetime('now', '-3 days') WHERE id = 'antiguo';")
        for hours in range(12, 20 * 24, 12):
            at = (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("INSERT INTO price_history (product_id, price, timestamp) VALUES ('respaldo', 39990, ?);", (at,))
            price = 69990 if hours <= 48 else 119990
            conn.execute("INSERT INTO price_history (product_id, price, timestamp) VALUES ('comoda', ?, ?);", (price, at))
        conn.commit()

    found = db.get_store_offers(80)
    story = {o["product_id"]: o["story"]["kind"] for o in found["offers"]}
    assert story == {"respaldo": "flat", "comoda": "real", "falda": "new"}
    assert found["by_store"] == {"paris": 2, "falabella": 1}

    only_paris = db.get_store_offers(80, stores=["paris"], max_price=50000)
    assert [o["product_id"] for o in only_paris["offers"]] == ["respaldo"]
    assert only_paris["by_store"] == {"paris": 1, "falabella": 1}   # los totales no dependen de la tienda elegida

    # Con límite, cada tienda tiene su lugar
    assert {o["store_id"] for o in db.get_store_offers(80, limit=2)["offers"]} == {"paris", "falabella"}


def test_store_offers_round_the_percentage_like_the_store(db):
    # Falabella anuncia "-80%" en ambos: 79,5% y 79,99%
    db.upsert_products_batch([_item("respaldo", 44990, 219990), _item("zapatilla", 6000, 29990), _item("menos", 20600, 100000)])
    assert {o["product_id"] for o in db.get_store_offers(80)["offers"]} == {"respaldo", "zapatilla"}


def test_store_offers_endpoint_keeps_the_store_percentage(db, monkeypatch):
    from fastapi.testclient import TestClient
    from glitchhunter_ai.web import server

    db.upsert_products_batch([_item("falda", 5000, 30000, store="falabella", seller="Tienda Externa"),
                              _item("cama", 50000, 300000, store="falabella", seller="FALABELLA")])
    monkeypatch.setattr(server, "db", db)
    data = TestClient(server.app).get("/api/store-offers?min_discount=80").json()
    cards = {c["product"]["id"]: c for c in data["offers"]}
    assert data["by_store"] == {"falabella": 2} and set(cards) == {"falda", "cama"}
    offer = cards["falda"]["store_offer"]
    assert (offer["discount_pct"], offer["story"], offer["seller"]) == (83.3, "new", "Tienda Externa")
    assert cards["cama"]["store_offer"]["seller"] is None
    assert cards["falda"]["feed_id"] < 0 and cards["falda"]["product"]["normal_price"] == 30000
    assert offer["seen_at"].endswith("+00:00")


def test_paris_reads_every_big_discount_by_band():
    client, asked = MagicMock(), []

    def get(url, **_kwargs):
        query = parse_qs(urlparse(url).query)
        asked.append((url.split("?")[0].rsplit("/", 1)[1], query["filters[discountPercentage]"][0], query["page"][0]))
        response = MagicMock(status_code=200)
        count = 100 if query["page"][0] == "1" else 30   # la segunda página es la última
        response.json.return_value = {"response": {"results": [
            {"value": "Silla", "data": {"id": "1", "slug": f"silla-{len(asked) * 1000 + n + 111000000}",
                                        "displayedPrice": 9990, "discountPercentage": 85}} for n in range(count)]}}
        return response

    client.get.side_effect = get
    reader = DirectStoreReader(client=client)
    reader._use_paris_cnstrc = lambda: True
    laps = []
    reader.lap_listener = lambda store, sweep: laps.append((store, sweep, len(asked)))
    for _ in range(3):
        reader._big_discount_slice("paris")
    assert {group for group, _, _ in asked} == {"ecommerce-root"}
    assert [(band, page) for _, band, page in asked] == [('"70"-"inf"', p) for p in ("1", "2", "1")]
    assert laps == [("paris", "70", 2)]   # la vuelta se cuenta al leer la última página
    asked.clear()
    for _ in range(2):
        reader.fetch_hot("paris")
    assert [(band, page) for _, band, page in asked if band == '"60"-"70"'] == [('"60"-"70"', "1"), ('"60"-"70"', "2")]


def test_paris_keeps_extreme_discounts_but_not_a_broken_100():
    def parse(pct):
        return parse_paris_cnstrc_products({"response": {"results": [
            {"value": "Notebook", "data": {"id": "1", "slug": "notebook-111222999", "displayedPrice": 9990, "discountPercentage": pct}}
        ]}})[0]

    assert round(parse(98).discount_percentage) == 98
    assert parse(100).normal_price == 9990


# --- Rebajas recién aparecidas --------------------------------------------------------------------------------------
def _utc(hours_ago):
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours_ago)


def test_a_discount_that_was_not_there_in_the_last_laps_is_fresh(db):
    def seen(pid, hours, pct=75, **extra):
        item = _item(pid, 10000, 10000 / (1 - pct / 100), timestamp=_utc(hours).replace(tzinfo=timezone.utc), **extra)
        db.upsert_products_batch([item])
        db.upsert_products_batch([item.model_copy(update={"timestamp": datetime.now(timezone.utc)})])

    seen("de-antes", 9), seen("recien", 2), seen("tramo-sin-cubrir", 2, pct=65), seen("otra-tienda", 2, store="hites")
    seen("de-un-vendedor", 2, pct=50, seller="Externo"), seen("de-paris", 2, pct=50, seller="Paris")
    db.note_lap("paris", "70", _utc(7))
    kinds = lambda: {o["product_id"]: o["story"]["kind"] for o in db.get_store_offers(40)["offers"]}
    assert set(kinds().values()) == {"new"}                       # una sola vuelta no basta: pudo saltarse
    db.note_lap("paris", "70", _utc(6)), db.note_lap("paris", "70", _utc(1))
    for hours in (6, 5):
        db.note_lap("paris", "propio", _utc(hours))
    fresh = {pid for pid, kind in kinds().items() if kind == "fresh"}
    assert fresh == {"recien", "de-paris"}


def test_coverage_starts_over_after_a_long_gap(db):
    for hours in (30, 29, 2):
        db.note_lap("paris", "70", _utc(hours))
    with db.get_connection() as conn:
        assert db._covered_since(conn) == {}
    db.note_lap("paris", "70", _utc(1))
    with db.get_connection() as conn:
        assert list(db._covered_since(conn)) == [("paris", "70")]


def test_an_unanswered_page_neither_advances_nor_ends_the_lap():
    client = MagicMock()
    client.get.return_value = MagicMock(status_code=500)
    reader, laps = DirectStoreReader(client=client), []
    reader._use_paris_cnstrc = lambda: True
    reader.lap_listener = lambda *lap: laps.append(lap)
    reader._paris_sweep_cursor["70"] = (0, 9)
    assert reader._big_discount_slice("paris") == [] and laps == []
    assert reader._paris_sweep_cursor["70"] == (0, 9)


def test_the_full_history_cleanup_does_not_run_on_every_start(tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(PriceDatabase, "cleanup_duplicate_price_history", lambda self: runs.append(1) or 0)
    path = str(tmp_path / "arranque.db")
    PriceDatabase(path).init_db()      # el servidor la inicializa dos veces en cada arranque
    again = PriceDatabase(path)
    assert len(runs) == 1
    again.set_state("history_dedup_at", (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S"))
    PriceDatabase(path)
    assert len(runs) == 2
