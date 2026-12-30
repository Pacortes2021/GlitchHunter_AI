"""Detección de errores y bajas reales, y descarte de las liquidaciones que parecían errores (medido con tiendas reales)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import glitchhunter_ai.core.pipeline as pipeline_module
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.market_reference import MarketReferenceService
from glitchhunter_ai.core.model_extractor import extract_model_code
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline
from glitchhunter_ai.scrapers.direct_reader import DirectStoreReader

TV = "Smart TV Samsung 55 QLED 4K UN55M70HAGXZS"
MARKET = {"median_price": 359990.0, "median_normal_price": 420000.0, "stores_count": 7, "sample_stores": []}


def _p(price, normal=0, card=None, ago_hours=0.0, title=TV, pid="1", store="falabella"):
    return ProductItem(
        id=f"{store}-{pid}", store_id=store, store_name=store, title=title, category="televisores",
        current_price=price, normal_price=normal or price, card_price=card, in_stock=True,
        url=f"https://www.{store}.cl/{pid}", timestamp=datetime.now(timezone.utc) - timedelta(hours=ago_hours),
    )


@pytest.fixture
def market(monkeypatch):
    service = MarketReferenceService()
    service._query_solotodo = MagicMock(return_value=None)
    monkeypatch.setattr(pipeline_module, "default_market_reference", service)
    return service


@pytest.fixture
def pipe(tmp_path, market):
    db = PriceDatabase(db_path=tmp_path / "d.db")
    db.init_db()
    telegram = MagicMock(is_simulation=False, simulation_mode=False)
    telegram.send_alert.return_value = True
    return GlitchHuntingPipeline(db=db, telegram_dispatcher=telegram, on_glitch_callback=MagicMock(), confirm_with_store=False)


def _read(pipe, product, history=()):
    for old in history:
        pipe.db.upsert_product(old)
    alerts, _ = pipe.process_store_products(product.store_id, [product])
    return alerts, pipe.telegram_dispatcher.send_alert.call_count


def _days(price, normal=0, card=None):
    return [_p(price, normal, card, ago_hours=h) for h in (144, 96, 48)]


# --- Bajas reales contra el historial ----------------------------------------------

@pytest.mark.parametrize("normal", [0, 1000000])   # sin tachado, y con tachado inflado
def test_exceptional_real_drop_notifies(pipe, normal):
    alerts, pushes = _read(pipe, _p(149990, normal), _days(500000, normal))
    assert pushes == 1
    assert alerts[0].verdict.discount_percentage == pytest.approx(70.0, abs=0.1)   # la rebaja real, no el 85% del tachado


@pytest.mark.parametrize("normal", [0, 1000000])
def test_real_half_price_drop_is_an_offer(pipe, normal):
    alerts, pushes = _read(pipe, _p(219990, normal), _days(500000, normal))
    post, = pipe.db.get_feed()
    assert alerts == [] and pushes == 0
    assert post["kind"] == "deal" and post["discount_pct"] == pytest.approx(56.0, abs=0.1)


def test_drop_after_a_few_hours_is_detected(pipe):
    assert _read(pipe, _p(50000), [_p(499990, ago_hours=h) for h in (5, 1)])[1] == 1


def test_moderate_real_drop_goes_to_channel_only(pipe):
    alerts, pushes = _read(pipe, _p(299990, 329990), _days(499990, 549990))
    post = pipe.db.get_feed()[0]
    assert alerts == [] and pushes == 0
    assert post["kind"] == "deal" and "40%" in post["payload"]["evidence_label"]


def test_card_price_error_and_usual_card_discount(pipe):
    assert _read(pipe, _p(499990, 599990, 219990), _days(499990, 599990, 219990))[1] == 0   # siempre fue así
    assert _read(pipe, _p(499990, 599990, 21990))[1] == 1


# --- Comparación con otras tiendas ---------------------------------------------------

@pytest.mark.parametrize("price,expected", [(35999, 1), (119990, 1), (169990, 0), (349990, 0)])
def test_market_detects_errors_without_strikethrough(pipe, market, price, expected):
    market._query_solotodo.return_value = MARKET
    assert _read(pipe, _p(price))[1] == expected


def test_market_uses_own_catalog(pipe, market):
    for store in ("paris", "abc", "sodimac"):
        pipe.db.upsert_product(_p(359990, store=store))
    alerts, pushes = _read(pipe, _p(119990))
    assert pushes == 1 and alerts[0].verdict.evidence_source == "mercado"


def test_spare_part_is_not_compared_with_the_appliance(pipe, market):
    market._query_solotodo.return_value = {**MARKET, "median_price": 532490.0}
    part = "Balcón Puerta con Estanque de Agua Refrigerador Fensa SFX530B"
    assert _read(pipe, _p(16990, 54990, title=part))[1] == 0
    # Sin palabra delatora: su precio normal muy por debajo del mercado indica que es otro producto
    assert _read(pipe, _p(16990, 54990, title="Pieza Refrigerador Fensa SFX530B", pid="2"))[1] == 0


def test_market_queries_are_spaced_and_not_repeated(pipe, market):
    other = "Smart TV Samsung 65 4K UN65M70HAGXZS"
    db = pipe.db
    market.get_proactive_reference(_p(349990), db, query_interval=60)
    market.get_proactive_reference(_p(349990), db, query_interval=60)
    market.get_proactive_reference(_p(549990, title=other, pid="2"), db, query_interval=60)
    assert market._query_solotodo.call_count == 1


# --- Liquidaciones ---------------------------------------------------------------------

def test_clearance_with_several_price_points_does_not_notify(pipe):
    normals = (39990, 49990, 54990, 59990, 64990, 69990)
    items = [
        _p(price, normal, title=f"Botín cuero modelo {price}-{normal}", pid=f"{price}-{normal}", store="zapatos")
        for price in (9990, 12990, 14990) for normal in normals
    ]
    pipe.process_store_products("zapatos", items)
    pipe.telegram_dispatcher.send_alert.assert_not_called()


def test_many_extreme_discounts_are_not_missing_zeros(pipe):
    items = [_p(n / 10, n, title=f"Notebook Lenovo serie {n}", pid=str(n), store="mk") for n in range(400000, 460000, 10000)]
    pipe.process_store_products("mk", items)
    pipe.telegram_dispatcher.send_alert.assert_not_called()
    assert _read(pipe, _p(49999, 499990, title="Notebook Lenovo IdeaPad", pid="solo", store="otra"))[1] == 1


# --- Lectura -----------------------------------------------------------------------------

def test_paris_cheapest_first_uses_price_ascending():
    reader = DirectStoreReader(client=MagicMock())
    reader._use_paris_cnstrc = lambda: True
    reader._paris_cnstrc_query = MagicMock(return_value=[])
    reader._cheapest_first_slice("paris")
    kwargs = reader._paris_cnstrc_query.call_args.kwargs
    assert (kwargs["sort_by"], kwargs["sort_order"]) == ("price", "ascending")


def test_model_code_has_no_trailing_dash():
    code = extract_model_code("Notebook AL14-31P-31FM-2 Intel Core i3 8GB RAM 512GB SSD")
    assert code and not code.endswith("-")


# --- Tiendas sin lectura directa ----------------------------------------------------------

def test_plain_url_stores_never_send_query_parameters():
    from glitchhunter_ai.scrapers.direct_reader import MAGENTO_PLAIN_URL_STORES, MAGENTO_STORES

    for store in MAGENTO_PLAIN_URL_STORES:
        reader, urls = DirectStoreReader(client=MagicMock()), []
        reader._get_html = lambda _s, url, **_k: urls.append(url)   # None: sin respuesta
        reader.fetch_hot(store)
        reader.fetch_deep(store)
        assert len(urls) == 2 and not any("?" in u for u in urls)
        assert urls[0] == MAGENTO_STORES[store][1] + MAGENTO_STORES[store][3][0]


def test_ripley_catalog_is_walked_through_solotodo(monkeypatch):
    import glitchhunter_ai.scrapers.live_feed as live_feed

    monkeypatch.setattr(live_feed, "_solotodo_catalog_page", {})
    urls = []

    def get(url, **_kwargs):
        urls.append(url)
        page = int(url.split("&page=")[1]) if "&page=" in url else 0
        entity = {
            "id": page, "name": f"Smart TV Samsung modelo {page}", "external_url": f"https://simple.ripley.cl/tv-{page}-mpm0000{page}",
            "active_registry": {"is_available": True, "offer_price": "199990.0", "normal_price": "219990.0"},
        }
        return MagicMock(status_code=200, json=lambda: {"results": [entity], "next": "x" if page < 3 else None})

    feed = live_feed.LiveRetailFeed()
    feed.session = MagicMock(get=get)
    assert len(feed.fetch_live_products_for_store("ripley")) == 3   # recientes + páginas 1 y 2
    feed.fetch_live_products_for_store("ripley")                    # página 3 (última)
    feed.fetch_live_products_for_store("ripley")                    # vuelve a empezar
    assert [int(u.split("&page=")[1]) for u in urls if "&page=" in u] == [1, 2, 3, 1, 2]


# --- Hora real de los precios de SoloTodo --------------------------------------------------

def _delayed(hours, price=199990.0, source="solotodo", pid="ripley-mpm00001"):
    from glitchhunter_ai.core.models import ProductItem

    return ProductItem(
        id=pid, store_id="ripley", store_name="Ripley", title="Smart TV Samsung 55 QLED", category="televisores",
        current_price=price, normal_price=399990.0, url="https://simple.ripley.cl/tv-mpm00001", source=source,
        timestamp=datetime.now(timezone.utc) - timedelta(hours=hours),
    )


def test_solotodo_price_keeps_the_time_it_was_seen():
    from glitchhunter_ai.scrapers.live_feed import _registry_time

    assert _registry_time({"timestamp": "2026-12-29T19:31:01.093232Z"}) == datetime(2026, 12, 29, 19, 31, 1, tzinfo=timezone.utc)
    for unknown in ({}, {"timestamp": None}, {"timestamp": "ayer"}):
        assert (datetime.now(timezone.utc) - _registry_time(unknown)).total_seconds() < 5


def test_price_lag_label_uses_chilean_time():
    from glitchhunter_ai.core.price_signals import price_lag_label

    now = datetime(2026, 12, 29, 20, 0, tzinfo=timezone.utc)   # 17:00 en Chile
    assert price_lag_label("2026-12-29 17:05:00", now, "solotodo") == (
        "Precio visto a las 14:05 (3 h antes de este aviso), según SoloTodo")
    assert price_lag_label("2026-12-28T15:00:00+00:00", now) == "Precio visto el 28-12 a las 12:00 (29 h antes de este aviso)"
    assert price_lag_label(now - timedelta(minutes=10), now) is None
    assert price_lag_label(None, now) is None and price_lag_label("?", now) is None


def test_every_notification_shows_the_delay():
    from glitchhunter_ai.notifications.discord_webhook import DiscordAlertDispatcher
    from glitchhunter_ai.notifications.ntfy_client import NtfyAlertDispatcher
    from glitchhunter_ai.notifications.telegram_bot import TelegramAlertDispatcher, create_sample_glitch_alert

    def texts(product):
        alert = create_sample_glitch_alert().model_copy(update={"product": product})
        bot = TelegramAlertDispatcher()
        return [bot.format_alert_message(alert), bot.format_alert_html(alert), NtfyAlertDispatcher().format_body(alert),
                DiscordAlertDispatcher().format_embed(alert)["description"]]

    assert all("(3 h antes de este aviso), según SoloTodo" in t for t in texts(_delayed(3)))
    assert not any("Precio visto" in t for t in texts(_delayed(0, source="direct")))


def test_delayed_price_does_not_replace_a_newer_store_reading(tmp_path):
    from glitchhunter_ai.core.database import PriceDatabase
    from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline

    db = PriceDatabase(str(tmp_path / "t.db"))
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock(), confirm_with_store=False)
    pid = "ripley-mpm00001"
    pipeline.process_store_products("ripley", [_delayed(0, 389990.0, "direct")], send_notifications=False)
    pipeline.process_store_products("ripley", [_delayed(3, 99990.0)], send_notifications=False)
    assert pipeline.process_product(_delayed(3, 99990.0), send_notifications=False) is None
    assert db.get_best_prices([pid]) == {pid: 389990.0} and len(db.get_price_history(pid)) == 1


def test_feed_card_shows_the_delay_for_deals_and_glitches():
    from glitchhunter_ai.web.server import format_feed_post

    now = datetime.now(timezone.utc)
    base = {"id": 1, "product_id": "ripley-1", "store_id": "ripley", "best_price": 99990.0, "discount_pct": 70.0,
            "received_at": now.isoformat()}
    product = _delayed(3).model_dump(mode="json")
    glitch = format_feed_post({**base, "kind": "glitch", "payload": {"product": dict(product), "verdict": {}}})
    assert "3 h antes" in glitch["price_lag_label"] and "SoloTodo" in glitch["price_lag_label"]
    deal = {"product_id": "ripley-1", "store_id": "ripley", "title": "TV", "current_price": 99990.0, "normal_price": 399990.0}
    seen = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    assert "3 h antes" in format_feed_post({**base, "kind": "deal", "payload": {**deal, "price_seen_at": seen}})["price_lag_label"]
    assert format_feed_post({**base, "kind": "deal", "payload": deal})["price_lag_label"] is None


# --- Mayores descuentos por departamento -----------------------------------------------------

def _offer(pid, seller, price, normal, store="falabella", title="Notebook Lenovo IdeaPad 5"):
    return ProductItem(
        id=f"{store}-{pid}", store_id=store, store_name=store.title(), title=f"{title} {pid}", category="notebooks",
        current_price=price, normal_price=normal, url=f"https://www.falabella.com/falabella-cl/product/{pid}",
        seller=seller, source="direct",
    )


def test_top_discount_pages_advance_until_the_last_one():
    reader, urls = DirectStoreReader(client=MagicMock()), []
    sizes = iter([48, 20, 48])

    def listing(_store, url, _hint, tolerant=False):
        urls.append(url)
        return [_offer(i, "X", 1000.0, 5000.0) for i in range(next(sizes))]

    reader._listing = listing
    for _ in range(3):
        reader._top_discount_slice("falabella")
    assert "page=" not in urls[0] and urls[1].endswith("&page=2") and "/Electrohogar?" in urls[2]


def test_inflated_seller_does_not_silence_the_whole_store(tmp_path):
    db = PriceDatabase(str(tmp_path / "t.db"))
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock(), confirm_with_store=False)
    inflated = [_offer(i, "Almore", 60000.0 + i * 1000, 300000.0) for i in range(12)]
    real = [_offer(100 + i, "Falabella", 200000.0 + i * 1000, 480000.0) for i in range(5)]
    db.upsert_products_batch(inflated + real)
    assert db.get_inflated_sellers() == {("falabella", "almore")}
    assert pipeline._inflates_prices("falabella", "Almore") and not pipeline._inflates_prices("falabella", "Falabella")
    pipeline.publish_new_deals()
    published = {post["product_id"] for post in db.get_feed(limit=100)}
    assert published and published <= {p.id for p in real}


# --- Direcciones que los sitios excluyen ----------------------------------------------------------

def test_abc_and_sodimac_never_use_excluded_urls():
    from glitchhunter_ai.scrapers.direct_reader import CATEGORY_PATHS, supports_live_search

    reader, urls = DirectStoreReader(client=MagicMock()), []
    reader._get_html = lambda _s, url, **_k: urls.append(url)
    for store in ("abc", "sodimac"):
        for _ in range(30):
            reader.fetch_hot(store)
        for category in CATEGORY_PATHS[store]:
            reader.fetch_category(store, category)
        assert reader.search(store, "notebook") == [] and not supports_live_search(store)
    assert any("/ofertas-exclusivas-tarjeta-abc/" in u for u in urls)
    excluded = ("srule", "sortBy", "Ntt=", "/on/demandware.store/", "?q=", "/buscar/", "category_paths")
    assert [u for u in urls if any(x in u for x in excluded)] == []


def test_odum_coupon_amount_is_not_a_price():
    from glitchhunter_ai.scrapers.social_radar import ODUM_POSTS_URL, parse_odum_html

    def row(tid, title):
        return (f'<div class="structItem"><div class="structItem-title"><span>Ofertas</span>'
                f'<a href="/tema/x.{tid}/">{title}</a></div></div>')

    deals = parse_odum_html(row(1, "Alerta $2.500 OFF en compras sobre 20 mil") + row(2, "Zapatilla Puma $34.990"))
    assert [d["current_price"] for d in deals] == [34990.0]
    assert "/whats-new/" not in ODUM_POSTS_URL


def test_big_card_savings_over_internet_price_reach_the_channel(tmp_path):
    db = PriceDatabase(str(tmp_path / "t.db"))
    pipeline = GlitchHuntingPipeline(db=db, direct_reader=MagicMock(), confirm_with_store=False)

    def bed(pid, store, internet, card):
        p = _offer(pid, None, internet, internet, store=store, title="Cama Europea King Rosen")
        return p.model_copy(update={"card_price": card, "category": "hogar"})

    big, small, other = bed(1, "abc", 819990.0, 573993.0), bed(2, "abc", 199990.0, 139993.0), bed(3, "paris", 819990.0, 573993.0)
    db.upsert_products_batch([big, small, other])
    pipeline.publish_new_deals()
    assert [post["product_id"] for post in db.get_feed(limit=100)] == [big.id]


# --- Ofertas de las tiendas chicas ----------------------------------------------------------------

def test_magento_sale_pages_rotate_and_an_empty_sale_is_not_a_block():
    from glitchhunter_ai.scrapers.direct_reader import HOT_LANE_STORES, MAGENTO_NO_LIMIT_STORES, MAGENTO_PLAIN_URL_STORES

    assert {"guess", "ripcurl", "marmot", "hites"} <= set(HOT_LANE_STORES)
    assert not MAGENTO_NO_LIMIT_STORES & MAGENTO_PLAIN_URL_STORES
    tile = ('<li class="product-item"><a class="product-item-link" href="https://ripcurl.cl/{0}.html">Polera {0}</a>'
            '<span data-price-type="finalPrice" data-price-amount="9990"></span></li>')
    pages = {"https://ripcurl.cl/sale.html": tile.format("a"), "https://ripcurl.cl/sale.html?p=2": tile.format("b")}
    client, urls = MagicMock(), []

    def get(url, **_kwargs):
        urls.append(url)
        return MagicMock(status_code=200, text=pages.get(url, "<html><body>Sin resultados</body></html>"))

    client.get.side_effect = get
    reader = DirectStoreReader(client=client)
    found = [[p.title for p in reader.fetch_hot("ripcurl")] for _ in range(4)]
    assert found == [["Polera a"], ["Polera b"], [], ["Polera a"]]
    assert urls[2].endswith("?p=3") and not reader.backoff.is_paused("ripcurl")
    assert not any("product_list_limit" in u for u in urls)


def test_vtex_goes_further_only_while_big_discounts_abound():
    reader, offsets = DirectStoreReader(client=MagicMock()), []

    def query(_store, params):
        offset = params["_from"]
        offsets.append(offset)
        price = 500.0 if offset < 300 else 900.0
        return [_offer(offset + i, None, price, 1000.0, store="reebok") for i in range(50)], 600

    reader._vtex_query = query
    for _ in range(11):
        reader.fetch_hot("reebok")
    assert offsets == [0, 50, 100, 150, 200, 0, 250, 50, 300, 100, 200]


def test_stores_that_exclude_automatic_reading_are_disabled():
    from glitchhunter_ai.scrapers.direct_reader import DIRECT_STORES

    excluded = {"converse", "coliseum", "oster", "dimarsa", "construplaza", "dimarine", "maxservice", "ventus",
                "coleman", "hm", "ferouch", "treck", "newman", "swarovski"}
    assert not excluded & set(DIRECT_STORES)
    reader = DirectStoreReader(client=MagicMock())
    for store in excluded:   # p. ej. guardada en una configuración anterior
        assert reader.fetch_hot(store) == [] and reader.fetch_deep(store) == [] and reader.search(store, "tv") == []
        assert reader.fetch_product(store, "https://www.oster.cl/licuadora/p") is None
    reader.client.get.assert_not_called()
