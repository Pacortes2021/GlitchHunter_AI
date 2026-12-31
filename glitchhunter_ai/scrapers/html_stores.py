"""
Tiendas que se leen desde sus propios listados web: Hites, Easy, Tecnomas, Sandos, PC Express, Wei,
ASC Parts y MyShop.

Este módulo solo sabe qué direcciones pedir y cómo extraer los datos de cada página; las peticiones,
las pausas ante bloqueos y el armado de ProductItem los hace DirectStoreReader. Todas las direcciones
usadas están permitidas por el robots.txt de cada tienda.

En las tiendas de computación el precio mostrado es por transferencia (el más bajo para cualquier comprador).
"""

import json
import re
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

_PRICE_RE = re.compile(r"\d{1,3}(?:\.\d{3})+|\d+")
_OUT_OF_STOCK_RE = re.compile(r"agotado|sin stock|no disponible|(?<!\d)0 unid", re.IGNORECASE)
# Condición que algunas tiendas muestran como etiqueta y no en el nombre: se agrega al título para que
# el radar no compare un equipo usado con el precio de uno nuevo
_CONDITION_RE = re.compile(
    r"reacondicionado|refurbished|open box|caja abierta|segunda selecci[oó]n|semi ?nuevo|\busado\b", re.IGNORECASE
)


class HtmlStore(NamedTuple):
    name: str
    base: str
    category: str
    offers: Optional[str]        # sección de ofertas (carril rápido) o None
    sections: Tuple[str, ...]    # secciones del recorrido completo
    page_param: str              # plantilla que agrega la página; {sep} es "?" o "&"
    first_page: int
    page_step: int               # cuánto avanza el parámetro por página (Hites cuenta productos)
    listing: Callable[[Any], List[Dict[str, Any]]]
    product: Callable[[Any], Dict[str, Any]]

    def page_url(self, section: str, page: int) -> str:
        url = self.base + section
        if page <= 1:
            return url
        value = self.first_page + (page - 1) * self.page_step
        return url + self.page_param.format(sep="&" if "?" in section else "?", n=value)


def _text(node: Any) -> str:
    return " ".join(node.get_text(" ").split()) if node is not None else ""


def _price(node: Any) -> float:
    m = _PRICE_RE.search(_text(node))
    return float(m.group(0).replace(".", "")) if m else 0.0


def _row(link: Any, title: str, current: float, normal: float = 0.0, card: float = 0.0,
         image: Any = None, stock_text: str = "", in_stock: Optional[bool] = None) -> Dict[str, Any]:
    condition = _CONDITION_RE.search(stock_text)
    if condition and not _CONDITION_RE.search(title):
        title = f"{title} ({condition.group(0).capitalize()})"
    return {
        "url": link.get("href") if hasattr(link, "get") else link, "title": title,
        "current": current, "normal": normal, "card": card,
        "image": image.get("src") if hasattr(image, "get") else image,
        "in_stock": in_stock if in_stock is not None else not _OUT_OF_STOCK_RE.search(stock_text),
    }


def _json_ld_offer(soup: Any) -> Tuple[float, bool]:
    """Precio y disponibilidad de la ficha según sus datos estructurados (schema.org Product)."""
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        for node in data if isinstance(data, list) else (data.get("@graph") or [data]):
            if not isinstance(node, dict) or "Product" not in str(node.get("@type")):
                continue
            offer = node.get("offers")
            offer = offer[0] if isinstance(offer, list) and offer else offer
            if isinstance(offer, dict) and offer.get("price"):
                return float(round(float(offer["price"]))), "OutOfStock" not in str(offer.get("availability"))
    return 0.0, True


def _product(soup: Any, current: float, normal: float = 0.0, card: float = 0.0, in_stock: bool = True) -> Dict[str, Any]:
    return _row(None, _text(soup.h1), current, normal, card, in_stock=in_stock)


# --- Hites (Salesforce Commerce Cloud) -----------------------------------------------------
def _hites_prices(box: Any) -> Tuple[float, float, float]:
    """(precio para todo medio de pago, precio normal, precio con tarjeta Hites)."""
    def value(selector: str) -> float:
        return _price(box.select_one(selector)) if box is not None else 0.0

    normal = value(".price-item.list .value")
    sales = value(".price-item.sales .value")
    card_node = box.select_one(".price-item.hites-price") if box is not None else None
    amounts = re.findall(r"\$\s?([\d.]+)", _text(card_node))
    card = float(amounts[-1].replace(".", "")) if amounts and amounts[-1].replace(".", "") else 0.0
    return sales or normal, normal, card


def _hites_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for tile in soup.select(".product-tile[data-pid]"):
        link = tile.select_one("a.image-item[href]")
        img = tile.select_one("img[alt]")
        if link is None or img is None:
            continue
        current, normal, card = _hites_prices(tile.select_one(".prices-section"))
        sold_out = tile.select_one(".oos-tags")   # siempre está en la página; visible solo sin stock
        rows.append(_row(link, " ".join(img["alt"].split()), current, normal, card, img,
                         in_stock=sold_out is None or "d-none" in (sold_out.get("class") or [])))
    return rows


def _hites_product(soup: Any) -> Dict[str, Any]:
    current, in_stock = _json_ld_offer(soup)
    box = soup.h1.find_next("div", class_="price") if soup.h1 else None
    shown, normal, card = _hites_prices(box)
    return _product(soup, shown or current, normal, card, in_stock=in_stock)


# --- Easy (Next.js: los productos vienen como JSON dentro de la página) -----------------------
def _easy_props(soup: Any) -> Dict[str, Any]:
    tag = soup.select_one("#__NEXT_DATA__")
    data = json.loads(tag.string) if tag and tag.string else {}
    return ((data.get("props") or {}).get("pageProps")) or {}


def _easy_row(link: str, title: str, prices: Dict[str, Any], image: Optional[str], in_stock: bool) -> Dict[str, Any]:
    normal = float(prices.get("normalPrice") or 0)
    current = float(prices.get("offerPrice") or 0) or normal
    return _row(link, title, current, normal, float(prices.get("brandPrice") or 0), image, in_stock=in_stock)


def _easy_listing(soup: Any) -> List[Dict[str, Any]]:
    response = _easy_props(soup).get("serverProductsResponse") or {}
    return [
        _easy_row(f"/{p['linkText'].lstrip('/')}", " ".join(p["productName"].split()), p.get("prices") or {},
                  p.get("imageUrl"), bool(p.get("availableQuantity")))
        for p in response.get("productList") or [] if p.get("linkText") and p.get("productName")
    ]


def _easy_product(soup: Any) -> Dict[str, Any]:
    offer = ((_easy_props(soup).get("product") or {}).get("commercialOffer") or {}).get("defaultOffer") or {}
    _, in_stock = _json_ld_offer(soup)
    return _easy_row("", _text(soup.h1), offer.get("prices") or {}, None, in_stock)


# --- Tiendas de computación ----------------------------------------------------------------
def _tecnomas_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for link in soup.select('li a[href^="/producto/"]'):
        prices, img = link.select_one("[data-card-prices]"), link.select_one("img[alt]")
        if prices is None or img is None:
            continue
        rows.append(_row(link, " ".join(img["alt"].split()), _price(prices.select_one("span")),
                         _price(prices.select_one(".line-through")), image=img, stock_text=_text(link)))
    return rows


def _tecnomas_product(soup: Any) -> Dict[str, Any]:
    price = soup.select_one('[id^="wire-transfer-price"]')
    current, in_stock = _json_ld_offer(soup)
    old = price.find_next_sibling(class_="line-through") if price else None
    return _product(soup, _price(price) or current, _price(old), in_stock=in_stock)


def _sandos_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for tile in soup.select("article"):
        link, price = tile.select_one('h3 a[href^="/p/"]'), tile.select_one("p.font-bold.tracking-tight")
        if link is None or price is None:
            continue
        rows.append(_row(link, _text(link), _price(price), _price(tile.select_one(".line-through")),
                         image=tile.select_one("img[src]"), stock_text=_text(tile)))
    return rows


def _sandos_product(soup: Any) -> Dict[str, Any]:
    current, in_stock = _json_ld_offer(soup)
    normal = 0.0
    label = soup.find(string=re.compile(r"^\s*Antes:"))
    if label is not None:
        normal = _price(label.parent.select_one(".line-through"))
    return _product(soup, current, normal, in_stock=in_stock)


def _pcexpress_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for tile in soup.select(".product-list__caption"):
        link = tile.select_one(".product-list__name a[href]")
        if link is None:
            continue
        img = tile.parent.select_one(".product-list__image img[src]") if tile.parent else None
        rows.append(_row(link, _text(link), _price(tile.select_one(".product-list__price")),
                         _price(tile.select_one(".product-list__price-old")), image=img, stock_text=_text(tile.parent)))
    return rows


def _pcexpress_product(soup: Any) -> Dict[str, Any]:
    # Los datos estructurados traen el precio con tarjeta; el de transferencia está en el h3 destacado
    ld_price, in_stock = _json_ld_offer(soup)
    return _product(soup, _price(soup.select_one("h3.text-primary")) or ld_price,
                    _price(soup.h1.find_next(class_="product-list__price-old")) if soup.h1 else 0.0, in_stock=in_stock)


def _wei_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for tile in soup.select(".box-producto"):
        link = tile.select_one(".box-name a[href]")
        if link is None:
            continue
        title = re.sub(r"^[^-]{1,30} - ", "", _text(link))   # "SAMSUNG - Monitor Samsung…"
        rows.append(_row(link, title, _price(tile.select_one(".box-price")),
                         image=tile.select_one(".box-img img[src]"), stock_text=_text(tile)))
    return rows


def _wei_product(soup: Any) -> Dict[str, Any]:
    # La ficha no tiene h1: el nombre está en el título de la página y el precio, sobre su medio de pago
    label = soup.find(string=re.compile(r"^\s*Contado o Transferencia"))
    price = label.parent.find_previous_sibling("div") if label else None
    title = re.sub(r"^Wei Chile[^-]*-\s*", "", _text(soup.title))
    return _row(None, title, _price(price), stock_text=_text(soup.select_one(".box-stocks")))


def _ascparts_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for tile in soup.select(".product-block__wrapper"):
        link = tile.select_one("a.product-block__name[href]")
        if link is None:
            continue
        price = tile.select_one(".product-block__price--new") or tile.select_one(".product-block__price")
        rows.append(_row(link, _text(link), _price(price), _price(tile.select_one(".product-block__price--old")),
                         image=tile.select_one("img.product-block__image"), stock_text=_text(tile)))
    return rows


def _myshop_listing(soup: Any) -> List[Dict[str, Any]]:
    rows = []
    for tile in soup.select(".single_product"):
        link = tile.select_one(".mys-card__name a[href]")
        if link is None:
            continue
        rows.append(_row(link, _text(link), _price(tile.select_one(".mys-card__price-now")),
                         _price(tile.select_one(".old_price, .mys-card__price-old, del")),
                         image=tile.select_one("img[src]"), stock_text=_text(tile)))
    return rows


def _ascparts_product(soup: Any) -> Dict[str, Any]:
    current, in_stock = _json_ld_offer(soup)
    old = soup.select_one('meta[property="product:original_price:amount"]')
    return _product(soup, current, float(old.get("content") or 0) if old else 0.0, in_stock=in_stock)


def _myshop_product(soup: Any) -> Dict[str, Any]:
    current, in_stock = _json_ld_offer(soup)
    return _product(soup, current, _price(soup.select_one(".mys-pdp__price-was")), in_stock=in_stock)


HTML_STORES: Dict[str, HtmlStore] = {
    "hites": HtmlStore(
        "Hites", "https://www.hites.com", "tecnologia", "/muebles/outlet-hogar/",
        ("/tecnologia/", "/celulares/", "/electro-hogar/", "/muebles/", "/dormitorio/", "/hogar/", "/deportes/",
         "/zapatillas/", "/zapatos/", "/mujer/", "/hombre/", "/infantil/", "/jugueteria/", "/belleza/", "/accesorios/",
         "/construccion/", "/terraza-y-jardin/", "/musica-y-libreria/", "/nuevas-categorias/"),
        "{sep}sz=36&start={n}", 0, 36, _hites_listing, _hites_product),
    "easy": HtmlStore(
        "Easy", "https://www.easy.cl", "hogar", None,
        ("/electrohogar-y-climatizacion/tecnologia", "/electrohogar-y-climatizacion/refrigeracion/refrigeradores",
         "/electrohogar-y-climatizacion/electrodomesticos", "/ver-todo/herramientas"),
        "{sep}page={n}", 1, 1, _easy_listing, _easy_product),
    "tecnomas": HtmlStore(
        "Tecnomas", "https://tecnomas.cl", "tecnologia", "/productos?oferta=[S%C3%AD]", ("/productos",),
        "{sep}pagina={n}", 1, 1, _tecnomas_listing, _tecnomas_product),
    "sandos": HtmlStore(
        "Sandos", "https://sandos.cl", "tecnologia", "/c/todos?oferta=1&orden=descuento", ("/c/todos",),
        "{sep}page={n}", 1, 1, _sandos_listing, _sandos_product),
    "pcexpress": HtmlStore(
        "PC Express", "https://tienda.pc-express.cl", "tecnologia", "/index.php?route=product/ofertas",
        tuple(f"/index.php?route=product/category&path={c}" for c in (313, 436, 241, 414, 448, 191, 422)),
        "{sep}page={n}", 1, 1, _pcexpress_listing, _pcexpress_product),
    "wei": HtmlStore(
        "Wei", "https://www.wei.cl", "tecnologia", "/categoria/896?perpage=100",
        tuple(f"/categoria/{c}?perpage=100" for c in (689, 1244, 1305, 886, 1117, 681, 1134, 1173, 690, 1197, 885, 1293)),
        "{sep}page={n}", 0, 1, _wei_listing, _wei_product),
    "ascparts": HtmlStore(
        "ASC Parts", "https://www.ascparts.cl", "tecnologia", "/ofertas",
        ("/computadores-computador-notebook", "/notebook", "/tablets", "/almacenamiento-de-datos/almacenamiento-externo/ssd"),
        "{sep}page={n}", 1, 1, _ascparts_listing, _ascparts_product),
    "myshop": HtmlStore(
        "MyShop", "https://myshop.cl", "tecnologia", "/ofertas",
        ("/portabilidad", "/monitor", "/partes-y-piezas", "/almacenamiento", "/gamer", "/pc-de-escritorio"),
        "{sep}page={n}", 1, 1, _myshop_listing, _myshop_product),
}
