"""Comparación entre tiendas: solo el mismo producto, y "Lo mejor" ordenado por lo que se puede respaldar."""

from types import SimpleNamespace

import pytest

from glitchhunter_ai.core.best_deals import BestDealsCurator, score_post
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.market_reference import reference_cache_key, reference_price
from glitchhunter_ai.core.model_extractor import comparable_products, extract_model_code
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.scrapers import stealth_client


@pytest.fixture
def db(tmp_path):
    base = PriceDatabase(db_path=tmp_path / "cmp.db")
    base.init_db()
    return base


def _add(db, pid, store, title, price):
    db.upsert_product(ProductItem(id=pid, store_id=store, store_name=store, title=title, category="otros",
                                  current_price=price, normal_price=price, url=f"https://x.cl/{pid}"))


@pytest.mark.parametrize("a, b, same", [
    ('Smart TV Samsung 43" U8000H', 'Smart TV Samsung 85" U8000H', False),
    ('Smart TV Samsung 55" QN75H', '55 Neo QLED QN75H 4K Smart TV', True),
    ("SSD WD Green SN3000 500 GB", "SSD 2TB SN3000 NVMe", False),
    ("Refrigerador Fensa SFX530B 529L", "Balcón Puerta Refrigerador Fensa SFX530B", False),
    ("Refrigerador ES50WB 522L", "Visita y Conexión Refrigerador ES50WB", False),
    ("Tarjeta de Video PNY RTX A1000", "Computador HP Z2 RTX A1000 8G", False),
    ("Monitor ViewSonic VA240A-H 24\"", "Monitor Viewsonic VA240A-H", True),
    # Misma serie de notebook, otro procesador u otra memoria
    ("Notebook Dell Pro 14 PC14250 Intel Core Ultra 5 225U RAM 16 GB 512 GB SSD",
     "Notebook - Dell Pro 14 PC14250 - Intel Core Ultra 5 235U - RAM 16 GB DDR5 - SSD 512 GB", False),
    ("Notebook HP 14-ep1330la Intel Core 3 100U 8GB RAM 512GB", "Notebook, 14-ep1330la, Intel Core i3-100U, 8GB RAM, 512GB SSD", True),
    ("Notebook Lenovo V14 Ryzen 5 7520U 8GB RAM 512GB SSD", "Notebook Lenovo V14 Ryzen 5 7520U 16GB RAM 512GB SSD", False),
    ("Notebook HP 15-fd0100la Core 5 512GB SSD", "Notebook HP 15-fd0100la Core 5 120U 512GB SSD", True),
])
def test_comparable_products(a, b, same):
    assert comparable_products(a, b) is same


def test_chipset_wifi_class_and_shoes_are_not_models():
    assert extract_model_code("Placa Madre MSI X870E GAMING PLUS WIFI Socket AM5") != "X870E"
    assert extract_model_code("Router Mercusys MR80X Wi-Fi 6 AX3000 Doble Banda") != "AX3000"
    assert extract_model_code("Zapatilla Le Coq Sportif R1000 W Bijoux") is None
    # La tarjeta de video de una estación de trabajo no es su modelo; suelta, sí
    assert extract_model_code("Computador HP Z2 SFF G1i Ultra 7-265 RTX A1000 8G") != "A1000"
    assert extract_model_code("Tarjeta de Video PNY RTX A1000 8GB") == "A1000"


def test_reference_does_not_ignore_a_cheap_store():
    assert reference_price([164160, 174503, 59590]) == pytest.approx(59590 * 1.25)
    assert reference_price([100000, 104000]) == 102000


def test_local_reference_skips_other_sizes(db):
    _add(db, "a", "paris", 'Smart TV Samsung 85" U8000H', 899990)
    _add(db, "b", "hites", 'Smart TV Samsung 85" U8000H', 949990)
    _add(db, "c", "ripley", 'Smart TV Samsung 43" U8000H', 219990)
    small, big = 'Smart TV Samsung 43" U8000H', 'Smart TV Samsung 85" U8000H'
    assert db.find_local_cross_store_reference("U8000H", "falabella", title=small) is None
    assert db.find_local_cross_store_reference("U8000H", "falabella", title=big)["stores_count"] == 2
    assert reference_cache_key(small, "U8000H", "x") != reference_cache_key(big, "U8000H", "x")


def test_two_very_different_prices_are_not_a_reference(db):
    _add(db, "a", "paris", "Audifonos XYZ1234AB", 20000)
    _add(db, "b", "hites", "Audifonos XYZ1234AB", 90000)
    assert db.find_local_cross_store_reference("XYZ1234AB", "falabella", title="Audifonos XYZ1234AB") is None


def test_list_price_alone_is_capped_and_market_evidence_wins():
    paste = {"kind": "deal", "best_price": 13900, "discount_pct": 97, "payload": {"normal_price": 443100}}
    monitor = {"kind": "deal", "best_price": 70000, "discount_pct": 40, "payload": {"normal_price": 116000}}
    listed, reasons = score_post(paste)
    backed, why = score_post(monitor, market=100000)
    assert backed > listed and "30% bajo el precio de referencia de otras tiendas" in why
    assert reasons == ["-97% según la tienda"]   # se ordena como 60%, pero se muestra lo que dice la tienda
    assert score_post(monitor, market=70000)[0] < score_post(monitor)[0]


def test_rank_uses_saved_references(db):
    title = "Monitor Viewsonic VA220A-H 22\""
    for pid, store, name in (("m1", "pcfactory", title), ("m2", "easy", "Taladro inalambrico")):
        _add(db, pid, store, name, 60000)
        db.publish_feed_offer(kind="deal", product_id=pid, store_id=store, best_price=60000, discount_pct=50,
                              payload={"title": name, "normal_price": 120000, "savings_clp": 60000})
    db.save_cached_market_reference(
        cache_key=reference_cache_key(title, extract_model_code(title), "pcfactory"), median_price=90000,
        median_normal_price=None, stores_count=2, match_method="model_code")
    top = BestDealsCurator(db).rank(days=1)
    assert top[0]["product_id"] == "m1" and "33% bajo el precio" in top[0]["best_reasons"][0]


def test_invalid_content_encoding_goes_straight_to_requests(monkeypatch):
    client = stealth_client.StealthHTTPClient()
    calls = {"curl": 0, "std": 0}

    def curl_get(*a, **k):
        calls["curl"] += 1
        raise RuntimeError("Failed to perform, curl: (61) Unrecognized content encoding type.")

    def std_get(*a, **k):
        calls["std"] += 1
        return SimpleNamespace(status_code=200)

    client.use_curl_cffi = True
    monkeypatch.setattr(stealth_client, "curl_requests", SimpleNamespace(get=curl_get))
    monkeypatch.setattr(stealth_client, "std_requests", SimpleNamespace(get=std_get))
    client._session = SimpleNamespace(get=curl_get)
    for _ in range(3):
        assert client.get("https://www.tienda.cl/a").status_code == 200
    assert calls == {"curl": 1, "std": 3}


def test_big_catalogs_use_the_model_index(db, monkeypatch):
    from glitchhunter_ai.core import database

    for pid, store, price in (("a", "paris", 899990), ("b", "hites", 949990), ("c", "ripley", 929990)):
        _add(db, pid, store, 'Smart TV Samsung 85" U8000H', price)
    _add(db, "d", "abc", "Taladro sin modelo", 1000)
    title = 'Smart TV Samsung 85" U8000H'
    direct = db.find_local_cross_store_reference("U8000H", "ripley", title=title)
    monkeypatch.setattr(database, "MODEL_INDEX_MIN_PRODUCTS", 1)
    assert db.find_local_cross_store_reference("U8000H", "ripley", title=title) == direct
    assert set(db._model_index) == {"u8000h"} and len(db._model_index["u8000h"]) == 3
    # El índice solo guarda qué productos mirar: el precio se lee siempre de la base
    _add(db, "a", "paris", title, 799990)
    assert db.find_local_cross_store_reference("U8000H", "ripley", title=title)["median_price"] < direct["median_price"]
    assert db.find_local_cross_store_reference("ZZ9999X", "ripley") is None
    # Mientras otro hilo arma el primer índice no se espera: queda sin referencia
    db._model_index = None
    with db._model_index_lock:
        assert db.find_local_cross_store_reference("U8000H", "ripley", title=title) is None
