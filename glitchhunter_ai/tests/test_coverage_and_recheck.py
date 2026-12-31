"""Leer catálogos completos y no dar por vencida una oferta solo porque no volvimos a pasar por ella."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from glitchhunter_ai.core.continuous_reader import RECHECK_KEY, ContinuousReader
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline
from glitchhunter_ai.scrapers import direct_reader as dr
from glitchhunter_ai.scrapers.direct_reader import DirectStoreReader, _split_price_range, parse_abc_listing


def _response(status=200, data=None, text="", headers=None):
    return SimpleNamespace(status_code=status, text=text, headers=headers or {}, json=lambda: data)


# --- Tiendas VTEX con más de 2.500 productos --------------------------------------------------------------------------
class VtexStore:
    """Catálogo con un producto por precio ($1.000, $1.001…), con el tope de 2.500 y el rechazo de "+" de VTEX."""

    def __init__(self, count):
        self.prices = [1000 + i for i in range(count)]

    def get(self, url, params=None, timeout=None):
        assert "+" not in urlparse(url).query
        query = {**{k: v[0] for k, v in parse_qs(urlparse(url).query).items()}, **(params or {})}
        low, high = 0, 10 ** 9
        if "fq" in query:
            low, high = (int(x) for x in unquote(query["fq"])[3:-1].split(" TO "))
        found = [p for p in self.prices if low <= p <= high]
        start, end = int(query["_from"]), int(query["_to"])
        if start > 2500:
            return _response(400)
        rows = [{"productName": f"Producto {p}", "link": f"https://www.mimbral.cl/producto-{p}/p", "items": [
            {"sellers": [{"commertialOffer": {"Price": p, "ListPrice": p, "AvailableQuantity": 1}}]}]}
            for p in found[start:end + 1]]
        return _response(206, rows, headers={"resources": f"{start}-{end}/{len(found)}"})


@pytest.mark.parametrize("count", [120, 9000])
def test_vtex_catalog_reads_every_product(count):
    reader = DirectStoreReader(client=VtexStore(count))
    seen = set()
    for _ in range(80):
        seen |= {p.id for p in reader.fetch_deep("mimbral", 4)}
    assert len(seen) == count


def test_vtex_catalog_skips_a_page_that_always_fails():
    store = VtexStore(300)
    good = store.get
    store.get = lambda url, params=None, timeout=None: (
        _response(500) if (params or {}).get("_from") == 100 else good(url, params, timeout))
    reader = DirectStoreReader(client=store)
    reader.backoff.is_paused = lambda store_id: False
    seen = set()
    for _ in range(4):
        seen |= {p.id for p in reader.fetch_deep("mimbral", 4)}
    assert len(seen) == 250


def test_split_price_range_covers_everything_once():
    assert _split_price_range((1, 99_999_999)) == [(1, 99999), (100000, 99_999_999)]
    assert _split_price_range((500, 500)) is None


# --- Paris: todo lo que anuncia con 40% o más ------------------------------------------------------------------------
def test_paris_sweep_moves_through_pages_and_groups(monkeypatch):
    reader = DirectStoreReader(client=MagicMock())
    calls, sizes = [], iter([100, 30, 100, 100, 0, 100])

    def query(group, hint, page=1, only_1p=False, discount_band=None, **kw):
        calls.append((group, page))
        reader._paris_answered = True
        return [object()] * next(sizes)

    monkeypatch.setattr(reader, "_paris_cnstrc_query", query)
    steps = (("a", ("50", "60"), True), ("b", ("40", "50"), True))
    for _ in range(6):
        reader._paris_sweep_page("propio", steps)
    assert calls == [("a", 1), ("a", 2), ("b", 1), ("b", 2), ("b", 3), ("a", 1)]


def test_paris_sweep_keeps_its_page_when_the_store_blocks(monkeypatch):
    reader = DirectStoreReader(client=MagicMock())
    monkeypatch.setattr(reader, "_paris_cnstrc_query", lambda *a, **k: [])
    reader._paris_sweep_cursor["propio"] = (1, 7)
    reader.backoff.record_block("paris", "HTTP 403")
    reader._paris_sweep_page("propio", dr.PARIS_OWN_SWEEP)
    assert reader._paris_sweep_cursor["propio"] == (1, 7)


# --- ABC ---------------------------------------------------------------------------------------------------------------
ABC_TILE = """<div class="product-tile__wrapper" data-pid="1"><a href="/polera/{n}.html">
  <img src="https://x.cl/a.jpg"></a><div data-gtm='{{"event":"ProductName","action":"Polera {n}"}}'></div>
  <div class="js-internet-price"><span class="price-value" data-value="9990"></span></div>
  <div class="js-normal-price"><span class="price-value" data-value="21990"></span></div></div>"""


def test_abc_keeps_the_announced_price_apart_from_the_reference():
    item = parse_abc_listing(ABC_TILE.format(n=651261))[0]
    assert (item.current_price, item.normal_price, item.list_price) == (9990, 9990, 21990)
    assert item.discount_percentage == 0   # para detectar rebajas reales sigue sin contar


def test_abc_walks_all_its_sections(monkeypatch):
    urls = []

    def get(url, timeout=None):
        urls.append(url)
        page = int(parse_qs(urlparse(url).query).get("start", ["0"])[0]) // 48
        return _response(text="" if page >= 2 else ABC_TILE.format(n=651000 + len(urls)))

    reader = DirectStoreReader(client=SimpleNamespace(get=get))
    for _ in range(8):   # 10 secciones x 3 páginas (la última, vacía), de a 4 por turno
        assert reader.fetch_deep("abc", 10)
    assert len(urls) == 32 and len(set(urls)) == 30
    assert {urlparse(u).path for u in urls} == {urlparse(p).path for _, p, _ in dr.SECTION_CATALOGS["abc"]}
    assert not reader.backoff.is_paused("abc")


@pytest.mark.parametrize("store", ["falabella", "sodimac"])
def test_big_stores_get_two_requests_per_turn(store):
    client = MagicMock()
    client.get.return_value = _response(500)
    reader = DirectStoreReader(client=client)
    for turn in range(1, 13):
        reader.queue_recheck(store, [f"https://www.{store}.com/{store}-cl/product/{turn}/x/{turn}"])
        client.get.reset_mock()
        reader.fetch_hot(store)
        assert client.get.call_count <= 2
        asked = [c.args[0] for c in client.get.call_args_list]
        assert store != "falabella" or not any("/product/" in url for url in asked)   # sus fichas responden 403
    assert reader.recheck_pending(store) == 6   # se releyó una cada dos turnos


def test_falabella_offers_are_never_reread_in_their_page(pipeline):
    pipeline.direct_reader = DirectStoreReader(client=MagicMock())
    lanes = ContinuousReader(pipeline, 1, 60, 180, 60, 900, store_filter=lambda s: s in ("falabella", "sodimac"))
    assert lanes._recheck_stores == ["sodimac"]
    assert lanes.reader.fetch_product("falabella", "https://www.falabella.com/falabella-cl/product/1/x/1") is None
    lanes.reader.client.get.assert_not_called()


def test_a_late_answer_does_not_end_the_pause():
    now = [0.0]
    backoff = dr.StoreBackoff(clock=lambda: now[0])
    backoff.record_block("falabella", "HTTP 403")
    backoff.record_success("falabella")      # iba en camino cuando la tienda bloqueó
    assert backoff.is_paused("falabella")
    now[0] = 601.0
    backoff.record_success("falabella")
    assert backoff.record_block("falabella", "HTTP 403") == 600.0   # terminada la pausa, un acierto sí limpia la cuenta


MENU = """<nav><a href="/sale.html">Sale</a><a href="/zapatillas.html">Zapatillas</a><a href="/hombre/poleras.html">x</a>
<a href="/quienes-somos.html">y</a><a href="/hombre/poleras.html?color=1">z</a><a href="/customer/account.html">c</a>
<a href="https://otra.cl/a.html">o</a><a href="/outlet/hombre.html">s</a></nav>"""


def test_stores_without_paging_are_read_through_their_menu(monkeypatch):
    urls = []

    def get(url, timeout=None):
        urls.append(url)
        if "quienes" in url:
            return _response(text="<p>Somos una tienda</p>")
        return _response(text=MENU + '<span data-price-amount="1"></span>')

    monkeypatch.setattr(dr, "parse_magento_listing", lambda store, html: ([ProductItem(
        id=f"sparta-{len(urls)}", store_id=store, store_name="Sparta", title="Zapatilla", category="deportes",
        current_price=1000, normal_price=2000, url=f"https://sparta.cl/zapatilla-{len(urls)}.html")], None))
    reader = DirectStoreReader(client=SimpleNamespace(get=get))
    for _ in range(6):
        reader.fetch_deep("sparta")
    paths = [u.replace("https://sparta.cl", "") for u in urls]
    assert paths[:5] == ["/sale.html", "/zapatillas.html", "/outlet/hombre.html", "/hombre/poleras.html", "/quienes-somos.html"]
    assert paths.count("/quienes-somos.html") == 1 and paths[5:7] == ["/sale.html", "/zapatillas.html"]
    assert not reader.backoff.is_paused("sparta")


# --- Vigencia ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def pipeline(tmp_path):
    db = PriceDatabase(db_path=tmp_path / "vigencia.db")
    db.init_db()
    return GlitchHuntingPipeline(db=db)


def _published(db, pid, store="paris", hours=20.0, price=9990, status="active", reason=None):
    seen = datetime.now(timezone.utc) - timedelta(hours=hours)
    db.upsert_product(ProductItem(
        id=pid, store_id=store, store_name=store.title(), title=f"Producto {pid}", category="hogar", current_price=price,
        normal_price=29990, url=f"https://www.{store}.cl/{pid}.html", timestamp=seen))
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO offer_feed (kind, product_id, store_id, best_price, discount_pct, payload, received_at, status, "
            "expired_reason) VALUES ('deal', ?, ?, ?, 66, '{}', ?, ?, ?);", (pid, store, price, seen.isoformat(), status, reason))
        conn.commit()


def _status(db, pid):
    with db.get_connection() as conn:
        return tuple(conn.execute("SELECT status, expired_reason FROM offer_feed WHERE product_id = ?;", (pid,)).fetchone())


def test_only_offers_about_to_expire_are_reread(pipeline):
    db = pipeline.db
    _published(db, "paris-100001", hours=20)
    _published(db, "paris-100002", hours=2)                                              # vista hace poco
    _published(db, "paris-100003", hours=60, status="expired", reason="not_seen")       # vencida sin confirmar
    _published(db, "paris-100004", hours=60, status="expired", reason="price_up")       # vencida de verdad
    _published(db, "paris-100005", hours=300, status="expired", reason="not_seen")      # demasiado antigua
    _published(db, "hites-1", store="hites"), _published(db, "hites-2", store="hites")
    _published(db, "ripley-1", store="ripley")                                           # esta tienda no la leemos
    rows = pipeline.next_rechecks(["paris", "hites"])
    assert {r["product_id"] for r in rows} - {"hites-1", "hites-2"} == {"paris-100001", "paris-100003"}
    assert sum(r["store_id"] == "hites" for r in rows) == 1                              # una petición por tienda
    assert [r["store_id"] for r in pipeline.next_rechecks(["paris", "hites"])] == ["hites"]   # sin repetir


def test_rereading_paris_keeps_live_offers_and_closes_the_gone_ones(pipeline, monkeypatch):
    db = pipeline.db
    for pid in ("paris-100001", "paris-100002"):
        _published(db, pid, hours=30, status="expired", reason="not_seen")
    reader = DirectStoreReader(client=MagicMock())
    live = ProductItem(id="paris-100001", store_id="paris", store_name="Paris", title="Producto", category="hogar",
                       current_price=9990, normal_price=29990, url="https://www.paris.cl/producto-100001.html", source="direct")
    pipeline.direct_reader = reader
    monkeypatch.setattr(reader, "paris_by_ids", lambda ids: {live.id: live})
    lanes = ContinuousReader(pipeline, 1, 60, 180, 60, 900, store_filter=lambda s: s == "paris")
    assert (RECHECK_KEY, "turno") in lanes.scheduler.lanes
    assert lanes.run_recheck() == 2
    db.refresh_feed_statuses()
    assert _status(db, "paris-100001") == ("active", None)
    assert _status(db, "paris-100002") == ("expired", "out_of_stock")


def test_nothing_changes_when_paris_does_not_answer(pipeline, monkeypatch):
    _published(pipeline.db, "paris-100001", hours=20)
    reader = DirectStoreReader(client=MagicMock())
    pipeline.direct_reader = reader
    monkeypatch.setattr(reader, "paris_by_ids", lambda ids: None)
    ContinuousReader(pipeline, 1, 60, 180, 60, 900, store_filter=lambda s: s == "paris").run_recheck()
    pipeline.db.refresh_feed_statuses()
    assert _status(pipeline.db, "paris-100001") == ("active", None)


def test_paris_by_ids_asks_for_all_at_once(monkeypatch):
    urls = []

    def get(url, timeout=None):
        urls.append(url)
        return _response(data={"response": {"results": [{"value": "Jeans", "data": {
            "id": "MK74G22Q3M", "url": "https://paris.cl/jeans-MK74G22Q3M.html", "displayedPrice": 12990,
            "discountPercentage": 48}}]}})

    reader = DirectStoreReader(client=SimpleNamespace(get=get))
    monkeypatch.setattr(reader, "_use_paris_cnstrc", lambda: True)
    found = reader.paris_by_ids(["paris-mk74g22q3m", "paris-100001"])
    assert list(found) == ["paris-mk74g22q3m"] and len(urls) == 1
    assert "/browse/items?" in urls[0] and "ids=MK74G22Q3M" in urls[0] and "ids=100001" in urls[0]


def test_collector_asks_the_server_what_to_reread(tmp_path):
    from glitchhunter_ai.core.collector import CollectorRunner

    asked = []

    def get_json(url, timeout):
        asked.append(url)
        return {"offers": [
            {"store_id": "sodimac", "product_id": "s1", "url": "https://www.sodimac.cl/sodimac-cl/product/1/a/1"},
            {"store_id": "otra", "product_id": "x", "url": "https://otra.cl/x"},
            {"store_id": "sodimac", "product_id": "s2", "url": "file:///etc/passwd"}]}

    db = PriceDatabase(db_path=tmp_path / "mac.db")
    runner = CollectorRunner("http://127.0.0.1:9", "clave", queue_dir=tmp_path / "cola", db=db, get_json=get_json)
    runner.reader._recheck_stores = ["sodimac", "paris"]
    runner.reader.run_recheck()
    assert "/api/recheck?stores=sodimac" in asked[-1] and "paris" not in asked[-1]
    assert runner.reader.reader._recheck_queue["sodimac"] == ["https://www.sodimac.cl/sodimac-cl/product/1/a/1"]


# --- Filtro y panel ---------------------------------------------------------------------------------------------------
def test_filter_uses_what_the_store_announces(pipeline):
    db = pipeline.db
    db.upsert_products_batch([ProductItem(
        id="abc-1", store_id="abc", store_name="ABC", title="Polera", category="vestuario", current_price=9990,
        normal_price=9990, list_price=21990, url="https://www.abc.cl/polera/1.html")])
    offer = db.get_store_offers(50)["offers"][0]
    assert (offer["normal_price"], round(offer["discount_pct"])) == (21990, 55)
    assert db.get_store_offers(60)["offers"] == []


def test_unread_stores_are_listed(tmp_path, monkeypatch):
    from glitchhunter_ai.web import server

    now = datetime.now(timezone.utc)
    fmt = "%Y-%m-%d %H:%M:%S"
    last = {s: now.strftime(fmt) for s in dr.DIRECT_STORES}
    last["ripley"] = (now - timedelta(days=5)).strftime(fmt)
    last.pop("vans", None)
    monkeypatch.setattr(server.db, "last_read_by_store", lambda: last)
    monkeypatch.setitem(server._UNREAD_CACHE, "at", 0.0)
    unread = {s["store_id"]: s["last_read_at"] for s in server.unread_stores()}
    server._UNREAD_CACHE.update(at=0.0, stores=[])
    assert "falabella" not in unread and unread["ripley"].startswith((now - timedelta(days=5)).strftime("%Y-%m-%d"))
    assert ("vans" in unread) == ("vans" in dr.DIRECT_STORES)


# --- Productos agotados: su ficha queda sin precio, y eso no es un bloqueo --------------------------------------------
PRODUCT_PAGE = '<h1>Polera Lacoste</h1><div class="product-info-main">{}</div>'
PRICE = ('<div class="price-box"><span data-price-type="finalPrice" data-price-amount="9990"></span>'
         '<span data-price-type="oldPrice" data-price-amount="29990"></span></div>')


@pytest.mark.parametrize("response, gone, paused", [
    (_response(text=PRODUCT_PAGE.format("Avísame cuando vuelva")), True, False),   # agotado: ficha sin precio
    (_response(404), True, False),                                                  # retirado
    (_response(text="<h1>Hombre</h1>" + PRICE), False, False),                      # la tienda envió a un listado
    (_response(text="<h1>Volvemos pronto</h1>"), False, False),
    (_response(500), False, False),
    (_response(403), False, True),
])
def test_a_sold_out_page_does_not_pause_the_store(response, gone, paused):
    client = MagicMock()
    client.get.return_value = response
    reader = DirectStoreReader(client=client)
    assert reader.recheck_product("lacoste", "https://www.lacoste.cl/polera-tf8281") == (None, gone)
    assert reader.backoff.is_paused("lacoste") is paused


def test_rereading_closes_sold_out_offers_and_keeps_the_rest(pipeline):
    pages = {"polera-agotada": PRODUCT_PAGE.format(""), "polera-vigente": PRODUCT_PAGE.format(PRICE)}
    client = MagicMock()
    client.get.side_effect = lambda url, **_k: _response(text=pages[url.rsplit("/", 1)[1]])
    pipeline.direct_reader = DirectStoreReader(client=client)
    lanes = ContinuousReader(pipeline, 1, 60, 180, 60, 900, store_filter=lambda s: s == "lacoste")
    for slug in pages:
        _published(pipeline.db, f"lacoste-{slug}", store="lacoste", hours=20)
        with pipeline.db.get_connection() as conn:
            conn.execute("UPDATE products SET url = ? WHERE id = ?;", (f"https://www.lacoste.cl/{slug}", f"lacoste-{slug}"))
            conn.commit()
    assert [lanes.run_recheck() for _ in range(3)] == [1, 1, 0]   # una petición por tienda y por turno
    pipeline.db.refresh_feed_statuses()
    assert _status(pipeline.db, "lacoste-polera-agotada") == ("expired", "out_of_stock")
    assert _status(pipeline.db, "lacoste-polera-vigente") == ("active", None)
    assert not pipeline.direct_reader.backoff.is_paused("lacoste")


# --- Un reinicio no manda los recorridos al principio -----------------------------------------------------------------
def test_sweeps_continue_after_a_restart(pipeline):
    def start(client):
        pipeline.direct_reader = DirectStoreReader(client=client)
        return ContinuousReader(pipeline, 1, 60, 180, 60, 900, store_filter=lambda s: s in ("mimbral", "hites", "sparta"))

    store = VtexStore(6000)
    first = start(store)
    for _ in range(9):
        first.reader.fetch_deep("mimbral", 10)
    first.reader._magento_cursor["hites"] = (5, 40)
    first.reader._plain_sections["sparta"] = ["/a.html", "/b.html"]
    first._save_progress()

    again = start(store)
    for name in dr._PROGRESS_FIELDS:
        assert getattr(again.reader, name) == getattr(first.reader, name), name
    assert again.reader._magento_cursor["hites"] == (5, 40)
    seen = {p.id for p in again.reader.fetch_deep("mimbral", 10)}
    assert seen and seen == {p.id for p in first.reader.fetch_deep("mimbral", 10)}   # sigue donde habría seguido


def test_a_damaged_progress_does_not_stop_the_radar(pipeline):
    pipeline.db.set_state("reader_progress", "{roto")
    pipeline.direct_reader = DirectStoreReader(client=MagicMock())
    lanes = ContinuousReader(pipeline, 1, 60, 180, 60, 900, store_filter=lambda s: s == "hites")
    assert lanes.reader._magento_cursor == {}
