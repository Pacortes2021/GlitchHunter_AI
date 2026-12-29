"""Tiendas leídas desde sus listados web (scrapers/html_stores.py): extracción, recorrido y pausas."""

import json
from unittest.mock import MagicMock

import pytest

from glitchhunter_ai.config import STORES
from glitchhunter_ai.scrapers.direct_reader import (
    CATALOG_STORES,
    DIRECT_STORES,
    HOT_LANE_STORES,
    MAGENTO_PLAIN_URL_STORES,
    DirectStoreReader,
    StoreBackoff,
    supports_live_search,
)
from glitchhunter_ai.scrapers.html_stores import HTML_STORES

EASY = {"props": {"pageProps": {"serverProductsResponse": {"productList": [{
    "linkText": "monitor-lg-27-mk1/p", "productName": "Monitor LG 27", "availableQuantity": 1, "imageUrl": "https://e/i.jpg",
    "prices": {"normalPrice": 159990, "offerPrice": 109990, "brandPrice": 99990}}]}}}}

# tienda -> (listado, id, título, precio actual, normal, tarjeta)
LISTINGS = {
    "hites": ("""<div class="product-tile" data-pid="1"><a class="image-item" href="/tv-caixun-963489001.html">
        <img alt="TV Caixun 43" src="/i.jpg"></a><div class="oos-tags d-none">¡SIN STOCK!</div>
        <div class="prices-section"><h5 class="price-item hites-price"><span>41%</span> $169.990</h5>
        <span class="price-item sales strike-through"><span>34%</span><span class="value">$189.990</span></span>
        <span class="price-item list strike-through"><span class="value">Normal $289.990</span></span></div></div>""",
              "hites-963489001", "TV Caixun 43", 189990, 289990, 169990),
    "easy": (f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(EASY)}</script>',
             "easy-monitor-lg-27-mk1", "Monitor LG 27", 109990, 159990, 99990),
    "tecnomas": ("""<li><a href="/producto/samsung-ls22"><img alt="Monitor Samsung 22" src="https://t/i.jpg">
        <span>Reacondicionado</span><div data-card-prices><p>Transferencia</p><p><span>$ 62.990</span>
        <span class="line-through">99.990</span></p></div></a></li>""",
                 "tecnomas-samsung-ls22", "Monitor Samsung 22 (Reacondicionado)", 62990, 99990, None),
    "sandos": ("""<article></article><article><h3><a href="/p/monitor-msi-p33028">Monitor MSI</a></h3><p>
        <span class="line-through">$140.100</span></p><p class="font-bold tracking-tight">$99.900</p>
        <p>Tarjeta $104.900</p><span>+20 unid</span></article>""",
               "sandos-33028", "Monitor MSI", 99900, 140100, None),
    "pcexpress": ("""<div><div class="product-list__caption"><h5 class="product-list__name">
        <a href="https://tienda.pc-express.cl/19588-cooler?page=2">Cooler Master PL240</a></h5>
        <span class="product-list__price-old">$193.085</span><p class="product-list__price">$53.900</p></div></div>""",
                  "pcexpress-19588", "Cooler Master PL240", 53900, 193085, None),
    "wei": ("""<div class="box-producto"><div class="box-name"><a href="https://www.wei.cl/producto/monitor-cdv1">
        <span>SAMSUNG</span> - Monitor Samsung S3</a></div><div class="box-price"><div>$65.891</div></div>
        <div class="box-stocks">20 unidades</div></div>""",
            "wei-monitor-cdv1", "Monitor Samsung S3", 65891, 65891, None),
    "ascparts": ("""<div class="product-block__wrapper"><a class="product-block__name" href="/fusor-hp">Fusor HP</a>
        <div class="product-block__price product-block__price--new">$5.000 CLP</div>
        <div class="product-block__price product-block__price--old">$66.000 CLP</div></div>""",
                 "ascparts-fusor-hp", "Fusor HP", 5000, 66000, None),
    "myshop": ("""<div class="single_product"><h3 class="mys-card__name"><a href="/producto/microfono-p34962">Micrófono</a></h3>
        <span class="mys-card__price-now">$5.990</span><span class="mys-card__price-old">$8.750</span>
        <span class="mys-card__price-card">$6.319</span></div>""",
               "myshop-34962", "Micrófono", 5990, 8750, None),
}


def _reader(respond):
    client = MagicMock()
    client.get.side_effect = lambda url, timeout=None: respond(url)
    return DirectStoreReader(client=client, backoff=StoreBackoff()), client


def _page(html, status=200):
    return MagicMock(status_code=status, text=html)


@pytest.mark.parametrize("store", sorted(LISTINGS))
def test_listing_prices_and_identity(store):
    html, pid, title, current, normal, card = LISTINGS[store]
    reader, _ = _reader(lambda url: _page(html))
    items = reader._html_page(store, HTML_STORES[store].sections[0], 1)
    assert [(p.id, p.title, p.current_price, p.normal_price, p.card_price) for p in items] == [
        (pid, title, current, normal, card)]
    assert items[0].in_stock and items[0].source == "direct" and "?" not in str(items[0].url)


def test_out_of_stock_is_detected():
    html = LISTINGS["wei"][0].replace("20 unidades", "0 unidades")
    assert not _reader(lambda url: _page(html))[0].fetch_deep("wei")[0].in_stock
    html = LISTINGS["hites"][0].replace("oos-tags d-none", "oos-tags")
    assert not _reader(lambda url: _page(html))[0].fetch_deep("hites")[0].in_stock


def _sandos(ids):
    return "".join(f'<article><h3><a href="/p/x-p{i}">Producto {i}</a></h3>'
                   f'<p class="font-bold tracking-tight">$9.990</p></article>' for i in ids)


def test_walk_advances_pages_and_restarts_after_the_last_one():
    pages = {1: range(100, 136), 2: range(200, 236), 3: range(300, 336), 4: range(300, 336)}   # la 4 repite la 3

    def respond(url):
        return _page(_sandos(pages[int(url.split("page=")[1]) if "page=" in url else 1]))

    reader, client = _reader(respond)
    assert len(reader.fetch_deep("sandos")) == 108
    assert reader._magento_cursor["sandos"] == (0, 4)
    reader.fetch_deep("sandos")
    asked = [c.args[0].rsplit("/", 1)[1] for c in client.get.call_args_list]
    assert asked == ["todos", "todos?page=2", "todos?page=3", "todos?page=4", "todos", "todos?page=2"]


def test_page_past_the_end_does_not_pause_the_store():
    # Easy responde 404 pasada la última página
    many = {"props": {"pageProps": {"serverProductsResponse": {"productList": [
        {"linkText": f"p{i}/p", "productName": f"Producto {i}", "availableQuantity": 1, "prices": {"normalPrice": 5990}}
        for i in range(10)]}}}}
    html = f'<script id="__NEXT_DATA__">{json.dumps(many)}</script>'
    reader, _ = _reader(lambda url: _page("", 404) if "page=2" in url else _page(html))
    reader.fetch_deep("easy")
    assert reader._magento_cursor["easy"] == (1, 2) and not reader.backoff.is_paused("easy")


def test_blocked_or_changed_page_pauses_and_keeps_the_position():
    reader, client = _reader(lambda url: _page("", 403))
    assert reader.fetch_deep("tecnomas") == [] and reader.backoff.is_paused("tecnomas")
    assert client.get.call_count == 1
    reader, _ = _reader(lambda url: _page("<html>Verifica que eres humano</html>"))
    assert reader.fetch_hot("sandos") == [] and reader.backoff.is_paused("sandos")


def test_pcexpress_product_uses_the_transfer_price():
    html = """<h1>Monitor LG</h1><script type="application/ld+json">{"@type":"Product","offers":{"price":"180745",
        "availability":"https://schema.org/InStock"}}</script><span class="product-list__price-old">$184.574</span>
        <h3 class="text-primary">$169.900</h3>"""
    item = _reader(lambda url: _page(html))[0].fetch_product("pcexpress", "https://tienda.pc-express.cl/21465-monitor-lg")
    assert (item.id, item.current_price, item.normal_price) == ("pcexpress-21465", 169900, 184574)


def test_stores_are_registered_everywhere():
    known = {s["id"] for s in STORES}
    for store, cfg in HTML_STORES.items():
        assert store in DIRECT_STORES and store in CATALOG_STORES and store in known
        assert (store in HOT_LANE_STORES) == bool(cfg.offers)


def test_live_search_skips_stores_that_forbid_query_urls():
    for store in MAGENTO_PLAIN_URL_STORES:
        reader, client = _reader(lambda url: _page(""))
        assert not supports_live_search(store) and reader.search(store, "polera") == []
        client.get.assert_not_called()
