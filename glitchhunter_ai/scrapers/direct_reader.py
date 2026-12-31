"""
Lectura Directa de Tiendas (Falabella y Ripley) para el Modo Híbrido.

Los agregadores (SoloTodo / Knasta) cubren todo el catálogo, pero sus precios llegan con
varias horas de retraso. Este lector consulta directamente las páginas de la tienda
(datos Next.js en __NEXT_DATA__) para:
  1. Escanear con mayor frecuencia lo prioritario (términos de la watchlist y categorías elegidas).
  2. Confirmar en tiempo real un candidato detectado vía agregador antes de alertar.

Incluye un freno automático por tienda: ante 403/429/5xx, una verificación anti-bot o una
página sin datos, la lectura directa de esa tienda se pausa con espera exponencial en vez de insistir.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

from glitchhunter_ai.core.categories import OTHER_CATEGORY, classify_category
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.scrapers.html_stores import HTML_STORES
from glitchhunter_ai.scrapers.product_ids import canonical_product_id, ripley_id_from_parent
from glitchhunter_ai.scrapers.stealth_client import default_stealth_client

logger = logging.getLogger("glitchhunter.scrapers.direct_reader")

# Tiendas VTEX: su API pública de catálogo (/api/catalog_system/pub/products/search) entrega precio,
# precio normal y stock, sin autenticación. Se recorre el catálogo completo por tramos, como PC Factory.
# id -> (nombre, sitio, categoría por defecto)
# No se leen Oster, Dimarsa, Construplaza, Dimarine, Maxservice, Ventus, Coleman, H&M, Ferouch, Treck, Newman ni
# Swarovski (su robots.txt excluye esta API), ni Converse y Coliseum (excluyen todo a lectores no autorizados).
VTEX_STORES: Dict[str, tuple] = {
    "sony": ("Sony Store", "https://store.sony.cl", "tecnologia"),
    "motorola": ("Motorola", "https://www.motorola.cl", "smartphones"),
    "electrolux": ("Electrolux", "https://www.electrolux.cl", "linea_blanca"),
    "fensa": ("Fensa", "https://www.tiendafensa.cl", "linea_blanca"),
    "casaroyal": ("Casa Royal", "https://www.casaroyal.cl", "tecnologia"),
    "nike": ("Nike", "https://www.nike.cl", "otros"),
    "levis": ("Levi's", "https://www.levi.cl", "otros"),
    "reebok": ("Reebok", "https://www.reebok.cl", "otros"),
    "mimbral": ("Mimbral", "https://www.mimbral.cl", "otros"),
    "audiomusica": ("Audiomúsica", "https://www.audiomusica.com", "audio"),
    "dimeiggs": ("Dimeiggs", "https://www.dimeiggs.cl", "otros"),
    "drsimi": ("Dr. Simi", "https://www.drsimi.cl", "otros"),
    "mademsa": ("Mademsa", "https://www.tiendamademsa.cl", "linea_blanca"),
    "marsella": ("Ferretería Marsella", "https://www.ferreteriamarsella.cl", "otros"),
    "tiendasalfa": ("Tiendas Alfa", "https://www.tiendasalfa.cl", "otros"),
    "tramontina": ("Tramontina", "https://www.tramontina.cl", "otros"),
    "lavinoteca": ("La Vinoteca", "https://www.lavinoteca.cl", "otros"),
    "karcher": ("Kärcher", "https://www.karcherstore.cl", "otros"),
    "esika": ("Ésika", "https://esika.tiendabelcorp.cl", "otros"),
    "lbel": ("L'Bel", "https://lbel.tiendabelcorp.cl", "otros"),
    "clubsoftys": ("Club Softys", "https://www.clubsoftys.cl", "otros"),
    "marleycoffee": ("Marley Coffee", "https://www.marleycoffee.cl", "otros"),
    "bbqgrill": ("BBQ Grill", "https://www.bbqgrill.cl", "otros"),
    "blanik": ("Blanik", "https://www.blanik.cl", "otros"),
    "cotidian": ("Cotidian", "https://www.mitiendacotidian.cl", "otros"),
    "colloky": ("Colloky", "https://www.colloky.cl", "otros"),
    "ficcus": ("Ficcus", "https://www.ficcus.cl", "otros"),
    "zapatos": ("Zapatos.cl", "https://www.zapatos.cl", "otros"),
    "dolly": ("Dolly", "https://www.dolly.cl", "otros"),
    "calvinklein": ("Calvin Klein", "https://www.calvinklein.cl", "otros"),
    "theline": ("The Line", "https://www.theline.cl", "otros"),
    "tommy": ("Tommy Hilfiger", "https://cl.tommy.com", "otros"),
    "velez": ("Vélez", "https://www.velez.cl", "otros"),
    "privilege": ("Privilege", "https://www.privilege.cl", "otros"),
    "womensecret": ("Women'secret", "https://www.womensecret.cl", "otros"),
    "totto": ("Totto", "https://cl.totto.com", "otros"),
    "oneill": ("O'Neill", "https://www.oneill.cl", "otros"),
    "americaneagle": ("American Eagle", "https://www.ae.cl", "otros"),
    "asics": ("Asics", "https://www.asics.cl", "otros"),
    "trial": ("Trial", "https://www.trial.cl", "otros"),
    "umbrale": ("Umbrale", "https://www.umbrale.cl", "otros"),
    "mountainhardwear": ("Mountain Hardwear", "https://www.mountainhardwear.cl", "otros"),
    "ilgioco": ("Il Gioco", "https://www.ilgioco.cl", "otros"),
    "jansport": ("JanSport", "https://www.jansport.cl", "otros"),
    "lindt": ("Lindt", "https://www.lindt.cl", "otros"),
    "chilemat": ("Chilemat", "https://www.chilemat.com", "otros"),
    "palmers": ("Palmers", "https://www.palmers.cl", "otros"),
    "blushbar": ("Blush-Bar", "https://www.blush-bar.cl", "otros"),
    "mk": ("MK", "https://www.mk.cl", "otros"),
    "fernapet": ("Fernapet", "https://www.fernapet.cl", "otros"),
    "perryellis": ("Perry Ellis", "https://www.perryellis.cl", "otros"),
    "hit": ("Hit", "https://www.hit.cl", "otros"),
}

# Tiendas Shopify: /products.json es el catálogo público estándar de Shopify (precio, compare_at_price
# y disponibilidad por variante). Shopify frena por IP en TODAS sus tiendas a la vez (tras ~6 peticiones
# seguidas rechaza), así que se hace una sola petición Shopify cada SHOPIFY_SPACING_SECONDS, rotando entre
# tiendas. Un 429 (límite de la conexión) pausa a todas con la clave compartida "shopify"; un 403 pausa solo a
# esa tienda, salvo que SHOPIFY_REJECTIONS_TO_PAUSE_ALL tiendas distintas rechacen sin que ninguna responda.
# id -> (nombre, sitio, categoría por defecto)
SHOPIFY_STORES: Dict[str, tuple] = {
    "columbia": ("Columbia", "https://www.columbiachile.cl", "otros"),
    "caterpillar": ("Caterpillar", "https://www.shopcaterpillar.cl", "otros"),
    "patagonia": ("Patagonia", "https://cl.patagonia.com", "otros"),
    "underarmour": ("Under Armour", "https://www.underarmour.cl", "otros"),
    "crocs": ("Crocs", "https://www.crocs.cl", "otros"),
    "vans": ("Vans", "https://www.vans.cl", "otros"),
    "doite": ("Doite", "https://www.doite.cl", "otros"),
    "havaianas": ("Havaianas", "https://www.havaianas.cl", "otros"),
    "oxford": ("Oxford", "https://www.oxfordstore.cl", "otros"),
    "aufbau": ("Aufbau", "https://aufbau.cl", "tecnologia"),
    "lippi": ("Lippi", "https://www.lippioutdoor.com", "otros"),
    "kitchencenter": ("Kitchen Center", "https://www.kitchencenter.cl", "otros"),
    "sharkninja": ("SharkNinja", "https://www.sharkninja.cl", "otros"),
    "dermotienda": ("Dermotienda", "https://dermotienda.cl", "otros"),
    "herramientastotal": ("Herramientas Total", "https://www.herramientastotal.cl", "otros"),
    "delonghi": ("De'Longhi", "https://www.delonghi.cl", "otros"),
    "santarita": ("Santa Rita", "https://www.santaritaonline.com", "otros"),
    "petplanet": ("Pet Planet", "https://www.petplanet.cl", "otros"),
    "toyng": ("Toyng", "https://www.toyng.cl", "otros"),
    "juanvaldez": ("Juan Valdez", "https://www.juanvaldez.cl", "otros"),
    "promusic": ("ProMusic", "https://www.promusic.cl", "otros"),
    "stevemadden": ("Steve Madden", "https://stevemadden.cl", "otros"),
    "tiendacopec": ("Tienda Copec", "https://www.tiendacopec.cl", "otros"),
    "raindoor": ("Raindoor", "https://www.raindoor.cl", "otros"),
    "ansaldo": ("Ansaldo", "https://ansaldo.cl", "otros"),
    "adagio": ("Adagio Teas", "https://adagio.cl", "otros"),
    "a3d": ("A3D", "https://www.a3d.cl", "otros"),
    "zola": ("Zola", "https://zola.cl", "otros"),
    "hushpuppieskids": ("Hush Puppies Kids", "https://www.hushpuppieskids.cl", "otros"),
    "portomenaje": ("Porto Menaje", "https://www.portomenaje.cl", "otros"),
    "hollyconcept": ("Holly Concept", "https://hollyconcept.com", "otros"),
    "melissa": ("Melissa", "https://melissaoficial.cl", "otros"),
    "bamers": ("Bamers", "https://www.bamers.cl", "otros"),
    "doce34": ("Doce34", "https://doce34.cl", "otros"),
    "vantek": ("Vantek", "https://vantek.cl", "otros"),
    "yeppo": ("Yeppo", "https://yeppo.cl", "otros"),
    "mashini": ("Mashini", "https://mashini.cl", "otros"),
    "zooyork": ("Zoo York", "https://www.zooyork.cl", "otros"),
    "blikstore": ("Blik Store", "https://www.blikstore.com", "otros"),
    "fashionspark": ("Fashion's Park", "https://www.fashionspark.com", "otros"),
}
# Shopify con compare_at_price inflado: Kitchen Center muestra "antes" de exactamente el doble
# ($409.980 = 2 × $204.990). Ahí la referencia es el precio actual, como Casa Royal en VTEX.
SHOPIFY_INFLATED_COMPARE_PRICE = {"kitchencenter"}
# Tiendas Magento 2: el mismo HTML de listado que HP (li.product-item, data-price-amount con
# finalPrice/oldPrice). Se recorren sus secciones por páginas de 36, rotando en cada ciclo.
# id -> (nombre, sitio, categoría por defecto, secciones)
MAGENTO_STORES: Dict[str, tuple] = {
    "thenorthface": ("The North Face", "https://www.thenorthface.cl", "otros", ("/sale", "/hombre", "/mujer")),
    "lacoste": ("Lacoste", "https://www.lacoste.cl", "otros", ("/sale", "/hombre", "/mujer")),
    "marmot": ("Marmot", "https://www.marmot.cl", "otros", ("/sale", "/hombre", "/mujer")),
    "sparta": ("Sparta", "https://sparta.cl", "otros", ("/sale.html", "/zapatillas.html",)),
    "dbs": ("DBS", "https://dbs.cl", "otros", ("/sale", "/perfumes/mujer", "/perfumes/hombre")),
    "antartica": ("Antártica", "https://www.antartica.cl", "otros", ("/promociones.html", "/libros-importados.html", "/libros.html")),
    "weplay": ("Weplay", "https://www.weplay.cl", "consolas", ("/oferta.html", "/consolas.html")),
    "sdn": ("SDN Neumáticos", "https://sdn.cl", "otros", ("/ofertas.html", "/neumaticos.html")),
    "novasalud": ("Novasalud", "https://www.novasalud.cl", "otros", ("/ofertas", "/medicamentos", "/cuidado-personal")),
    "ebest": ("eBest", "https://www.ebest.cl", "otros", ("/ofertas.html", "/fotografia-video.html", "/audio.html", "/bicicleta.html")),
    "bathandbodyworks": ("Bath & Body Works", "https://www.bathandbodyworks.cl", "otros", ("/catalogo",)),
    "schilling": ("Schilling", "https://www.schilling.cl", "otros", ("/ofertas.html", "/lentes-de-sol.html", "/lentes-opticos.html")),
    "flex": ("Flex", "https://www.flex.cl", "otros", ("/ofertas", "/camas", "/colchones")),
    "headchile": ("Head", "https://www.headchile.com", "otros", ("/cyber", "/mochilas", "/maletas")),
    "epson": ("Tienda Epson", "https://www.tiendaepson.cl", "otros", ("/ofertas", "/impresoras", "/proyectores")),
    "umbro": ("Umbro", "https://umbro.cl", "otros", ("/outlet", "/hombre")),
    "kotting": ("Kotting", "https://www.kotting.cl", "otros", ("/sale.html", "/vestuario.html")),
    "roly": ("Roly", "https://www.roly.cl", "otros", ("/ofertas.html", "/hombre.html", "/mujer.html")),
    "surprice": ("Surprice", "https://www.surprice.cl", "otros", ("/ofertas", "/hombre", "/mujer")),
    "ash": ("Ash", "https://www.ashchile.cl", "otros", ("/sale.html", "/women.html",)),
    "bananarepublic": ("Banana Republic", "https://www.bananarepublic.cl", "otros", ("/sale", "/mujer-cat", "/hombre-cat")),
    "brooksbrothers": ("Brooks Brothers", "https://www.brooksbrothers.cl", "otros", ("/sale", "/hombre", "/mujer")),
    "calubags": ("Calu Bags", "https://www.calubags.com", "otros", ("/cyber", "/todo-calu",)),
    "dcshoes": ("DC Shoes", "https://www.dcshoes.cl", "otros", ("/sale", "/hombre", "/mujer")),
    "globe": ("Globe", "https://globebrand.cl", "otros", ("/footwear.html",)),
    "guess": ("Guess", "https://www.guess.cl", "otros", ("/sale", "/mujer", "/carteras", "/hombre")),
    "jayson": ("Jayson", "https://www.jayson.cl", "otros", ("/sale.html", "/institucional.html")),
    "kannu": ("Kannu", "https://www.kannu.cl", "otros", ("/sale.html", "/kannu-mujer.html", "/hombre.html")),
    "kipling": ("Kipling", "https://www.kipling.cl", "otros", ("/sale", "/carteras", "/mochilas", "/accesorios")),
    "magriffe": ("Magriffe", "https://www.magriffe.cl", "otros", ("/outlet.html", "/oportunidades.html")),
    "mammut": ("Mammut", "https://www.mammut.cl", "otros", ("/sale", "/hombre", "/mujer", "/equipamiento")),
    "mauiandsons": ("Maui and Sons", "https://mauiandsons.cl", "otros", ("/sale.html", "/hombre.html", "/mujer.html", "/kids.html")),
    "mcgregor": ("McGregor", "https://www.mcgregor.cl", "otros", ("/sale.html", "/casual.html")),
    "potros": ("Potros", "https://www.potros.cl", "otros", ("/sale.html", "/vestuario.html")),
    "rapsodia": ("Rapsodia", "https://www.rapsodia.cl", "otros", ("/special-prices.html", "/woman.html")),
    "ripcurl": ("Rip Curl", "https://ripcurl.cl", "otros", ("/sale.html", "/hombre.html", "/mujer.html", "/juvenil.html")),
    "rusty": ("Rusty", "https://rusty.cl", "otros", ("/sale.html", "/hombre.html")),
    "stoked": ("Stoked", "https://www.stoked.cl", "otros", ("/hombre", "/mujer")),
    "gap": ("Gap", "https://www.gap.cl", "otros", ("/sale", "/mujer", "/hombre", "/ni-os")),
    "ugg": ("UGG", "https://www.ugg.cl", "otros", ("/sale", "/mujer", "/hombre")),
    "victoriassecret": ("Victoria's Secret", "https://www.victoriassecret.cl", "otros", ("/bras", "/panties", "/beauty")),
    "volcom": ("Volcom", "https://volcom.cl", "otros", ("/sale.html", "/hombre.html", "/footwear.html")),
    "farmaciamapuche": ("Farmacia Mapuche", "https://farmaciamapuche.cl", "otros", ("/ofertas.html", "/suplementos-y-alimentos", "/cosmetica-natural-y-belleza", "/medicamentos-naturales")),
    "rosen": ("Rosen", "https://www.rosen.cl", "otros", ("/sale.html", "/camas-y-colchones.html", "/muebles.html", "/ropa-de-cama.html")),
    "cannonhome": ("Cannon Home", "https://cannonhome.cl", "otros", ("/67-sale", "/12-ropa-de-cama", "/plaza", "/dormitorio", "/bano")),
    "wa2": ("Wa2", "https://www.wa2.cl", "otros", ("/colecciones",)),
    "todomoda": ("Todo Moda", "https://cl.todomoda.com", "otros", ('/sale.html', '/accesorios.html')),
    "kliper": ("Kliper", "https://www.kliper.cl", "otros", ('/ofertas', '/hombre', '/mujer')),
}
# Tiendas cuyo robots.txt prohíbe las direcciones con parámetros ("Disallow: /*?"):
# se lee solo la primera página de cada sección de su menú, sin parámetros, que sí está permitida.
MAGENTO_PLAIN_URL_STORES = {
    "potros", "mcgregor", "kotting", "kannu", "jayson", "sparta", "flex", "headchile", "ash", "calubags",
    "magriffe", "rapsodia", "todomoda",
}
# Estas permiten avanzar de página (?p=2), pero excluyen product_list_limit
MAGENTO_NO_LIMIT_STORES = {
    "dbs", "antartica", "weplay", "novasalud", "epson", "roly", "globe", "mauiandsons", "ripcurl", "rusty",
    "volcom", "rosen", "wa2",
}
MAGENTO_SEARCH_STORES = {"weplay"}   # las demás excluyen su buscador (/catalogsearch/)
MAGENTO_HOT_MAX_PAGES = 8            # páginas de la sección de ofertas que rota el carril rápido
MAGENTO_PAGE_SIZE = 36
MAGENTO_PAGES_PER_CYCLE = 2

SHOPIFY_PAGE_SIZE = 250          # máximo de /products.json
SHOPIFY_SPACING_SECONDS = 90.0   # una petición Shopify (de cualquier tienda) cada 90 s
SHOPIFY_BACKOFF_KEY = "shopify"
SHOPIFY_REJECTIONS_TO_PAUSE_ALL = 3
# /products.json es la API pública de Shopify. Se consulta con un cliente simple que se identifica como
# lo que es: la imitación de navegador (huella TLS de Chrome) es justo lo que su protección bloquea
# (403 "Verify your browser" desde cualquier IP), mientras que un cliente honesto recibe 200.
SHOPIFY_USER_AGENT = "GlitchHunter/1.0 (radar personal de ofertas; +https://github.com/Pacortes2021/GlitchHunter_AI)"


def _shopify_session() -> Any:
    import requests

    session = requests.Session()
    session.headers.update({"User-Agent": SHOPIFY_USER_AGENT, "Accept": "application/json"})
    return session
# Tiendas cuyo ListPrice está inflado en todo el catálogo (como el "normal" de ABC): Casa Royal
# muestra 40%+ de descuento en ~18% de sus productos (un micrófono de $18.990 con "normal" $54.990);
# Construplaza, Coleman e Il Gioco muestran "descuento" en casi el 100% del catálogo.
# Ahí la referencia es el precio actual y las bajas reales se detectan contra el historial propio.
VTEX_INFLATED_LIST_PRICE = {"casaroyal", "ilgioco", "jansport", "chilemat", "fernapet"}
VTEX_PAGE_SIZE = 50          # máximo que acepta la API
VTEX_MAX_OFFSET = 2500       # VTEX no pagina más allá de _from=2500
VTEX_PAGES_PER_CYCLE = 4     # 200 productos por tienda y ciclo
# Las tiendas con más de 2.500 productos se recorren por tramos de precio, que se parten hasta que cada uno cabe
# (desde $1: con precio 0 hay miles de productos que no se venden)
VTEX_PRICE_RANGE = (1, 99_999_999)
# Carril rápido: en cada ciclo, además del recorrido completo (lento, para el historial), se leen los
# productos con mayor descuento de todo el catálogo (VTEX lo ordena) o la primera página de la sección
# de ofertas (Magento, Santa Isabel). Así un descuento grande aparece en minutos, no en horas.
VTEX_HOT_ORDER = "OrderByBestDiscountDESC"
VTEX_HOT_MAX_OFFSET = 200    # rota las primeras 4 páginas (200 productos) de mayor descuento
VTEX_DEEP_DISCOUNT = 40.0    # además, un turno de cada dos sigue más atrás mientras haya descuentos así
# Tiendas de html_stores.py
HTML_PAGES_PER_CYCLE = 3
HTML_BIG_CATALOGS = {"hites": 6}   # cerca de mil páginas: con 3 por turno no se completa en un día
HTML_HOT_MAX_PAGES = 3
HTML_MAX_PAGES = 200
HTML_MIN_NEW_PER_PAGE = 4    # con menos productos nuevos, la sección terminó
CATEGORY_MAX_PAGES = 12      # rota hasta 12 páginas por categoría en grandes tiendas
BIG_HOT_MAX_PAGES = 3        # rota hasta 3 páginas por sección en el carril rápido de grandes tiendas

DIRECT_STORES = (
    ("falabella", "ripley", "paris", "abc", "jumbo", "santaisabel", "hp", "winpy", "sodimac", "pcfactory", "spdigital")
    + tuple(VTEX_STORES) + tuple(SHOPIFY_STORES) + tuple(MAGENTO_STORES) + tuple(HTML_STORES)
)

# Secciones de ofertas: el carril rápido de una tienda Magento relee su primera sección solo si es una de estas
_SALE_SECTION_RE = re.compile(r"sale|oferta|outlet|promo|special|oportunidad|liquidac|descuento|rebaja|cyber", re.IGNORECASE)
# Colecciones Shopify de ofertas: primero los nombres exactos, luego cualquier coincidencia
_SHOPIFY_SALE_EXACT = ("sale", "ofertas", "outlet", "descuentos", "liquidacion", "rebajas", "promociones", "oferta")
# "black" solo como evento (Black Friday / Black Days): Patagonia tiene la línea de bolsos "Black Hole"
_SHOPIFY_SALE_RE = re.compile(
    r"sale|oferta|outlet|descuento|liquidac|rebaja|promo|cyber|black[-_ ]?(?:friday|days?|week)", re.IGNORECASE
)


def supports_live_search(store_id: str) -> bool:
    """Tiendas cuyo buscador propio se puede consultar (DirectStoreReader.search devuelve resultados)."""
    return (store_id in VTEX_STORES or store_id in MAGENTO_SEARCH_STORES
            or store_id in ("ripley", "paris", "pcfactory"))   # Falabella rechaza /search con 403 y la pausa frenaba su lectura


def magento_has_sale_section(store_id: str) -> bool:
    return bool(_SALE_SECTION_RE.search(MAGENTO_STORES[store_id][3][0]))


def pick_shopify_sale_collection(collections: List[Dict[str, Any]]) -> Optional[str]:
    """Handle de la colección de ofertas de una tienda Shopify (de /collections.json), o None."""
    candidates = []
    for c in collections:
        handle = str(c.get("handle") or "")
        text = f"{handle} {c.get('title') or ''}"
        if not handle or not _SHOPIFY_SALE_RE.search(text):
            continue
        count = c.get("products_count")
        if count == 0:
            continue
        exact = handle.lower() in _SHOPIFY_SALE_EXACT
        candidates.append((not exact, -(count or 0), handle))
    return min(candidates)[2] if candidates else None


# Rutas ordenadas/filtradas por mayor descuento u outlet para las 5 grandes tiendas (carril rápido)
BIG_STORE_HOT_SECTIONS: Dict[str, tuple] = {
    "falabella": (
        ("smartphones", "/falabella-cl/category/cat720161/Smartphones?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("notebooks", "/falabella-cl/category/cat70057/Notebooks?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("televisores", "/falabella-cl/category/cat7190148/Smart-TV?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("consolas", "/falabella-cl/category/cat202303/Consolas?f.range.derived.variant.discount=20%25+dcto+y+m%C3%A1s"),
        ("audio", "/falabella-cl/category/cat2005/Audio?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("smartwatch", "/falabella-cl/category/cat4290063/SmartWatch?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("linea_blanca", "/falabella-cl/category/cat3205/Refrigeradores?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("monitores", "/falabella-cl/category/cat2062/Monitores?f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
    ),
    "ripley": (
        ("tecnologia", "/outlet/tecno"),
        ("smartphones", "/outlet/tecno/telefonia"),
        ("electrodomesticos", "/outlet/electro"),
        ("hogar", "/outlet/decohogar"),
        ("deportes", "/outlet/deporte"),
        ("vestuario", "/outlet/calzado"),
        ("smartphones", "/tecno/celulares?orderBy=discount_desc"),
        ("notebooks", "/tecno/computacion/notebooks?orderBy=discount_desc"),
        ("televisores", "/tecno/television?orderBy=discount_desc"),
        ("consolas", "/tecno/mundo-gamer?orderBy=discount_desc"),
        ("linea_blanca", "/electro/refrigeracion?orderBy=discount_desc"),
        ("electrodomesticos", "/electro/electrodomesticos?orderBy=discount_desc"),
    ),
    "paris": (
        ("smartphones", "/tecnologia/celulares/?sortby=best-discount+desc"),
        ("smartphones", "/tecnologia/celulares/iphone/?sortby=best-discount+desc"),
        ("smartphones", "/tecnologia/celulares/samsung/?sortby=best-discount+desc"),
        ("smartphones", "/tecnologia/celulares/xiaomi/?sortby=best-discount+desc"),
        ("notebooks", "/tecnologia/computadores/notebooks/?sortby=best-discount+desc"),
        ("notebooks", "/tecnologia/computadores/pc-gamer/?sortby=best-discount+desc"),
        ("notebooks", "/tecnologia/computadores/apple/?sortby=best-discount+desc"),
        ("televisores", "/electro/television/?sortby=best-discount+desc"),
        ("televisores", "/electro/television/smart-tv/?sortby=best-discount+desc"),
        ("audio", "/electro/audio/?sortby=best-discount+desc"),
        ("consolas", "/tecnologia/consolas-videojuegos/?sortby=best-discount+desc"),
        ("consolas", "/tecnologia/consolas-videojuegos/consolas-playstation/?sortby=best-discount+desc"),
        ("consolas", "/tecnologia/consolas-videojuegos/consolas-nintendo/?sortby=best-discount+desc"),
        ("electrodomesticos", "/linea-blanca/electrodomesticos/?sortby=best-discount+desc"),
        ("vestuario", "/outlet/?sortby=best-discount+desc"),
        ("hogar", "/dormitorio/outlet-dormitorio/?sortby=best-discount+desc"),
        ("deportes", "/outlet/outlet-deportes/?sortby=best-discount+desc"),
        ("hogar", "/muebles/outlet-muebles/?sortby=best-discount+desc"),
    ),
    "sodimac": (
        ("televisores", "/sodimac-cl/lista/cat7190148/Smart-TV?f.derived.variant.sellerId=SODIMAC&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("audio", "/sodimac-cl/lista/cat2005/Audio?f.derived.variant.sellerId=SODIMAC&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
        ("hogar", "/sodimac-cl/lista/cat01/Cocina-y-Bano?f.derived.variant.sellerId=SODIMAC&f.range.derived.variant.discount=40%25+dcto+y+m%C3%A1s"),
        ("hogar", "/sodimac-cl/lista/cat2079/Parrillas-y-accesorios?f.derived.variant.sellerId=SODIMAC&f.range.derived.variant.discount=30%25+dcto+y+m%C3%A1s"),
    ),
    "abc": (
        # Sin srule (orden): su robots.txt lo excluye
        ("televisores", "/tecnologia/televisores/?sz=48"),
        ("smartphones", "/tecnologia/celulares/?sz=48"),
        ("notebooks", "/tecnologia/computadores/?sz=48"),
        ("audio", "/tecnologia/audio/?sz=48"),
        ("consolas", "/tecnologia/mundo-gamer/?sz=48"),
        ("linea_blanca", "/linea-blanca/refrigeradores/?sz=48"),
        ("electrodomesticos", "/linea-blanca/electrodomesticos/?sz=48"),
    ),
}

# Orden "menor precio primero" en categorías caras: un televisor de $35.999 (le falta un cero) aparece
# primero aunque la tienda no muestre rebaja. Basta la primera página de cada una.
_FALABELLA_1P = "f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS&"
_FALABELLA_ASC = "sortBy=derived.price.search%2Casc"
CHEAPEST_FIRST_SECTIONS: Dict[str, tuple] = {
    "falabella": (
        ("televisores", f"/falabella-cl/category/cat7190148/Smart-TV?{_FALABELLA_1P}{_FALABELLA_ASC}"),
        ("notebooks", f"/falabella-cl/category/cat70057/Notebooks?{_FALABELLA_1P}{_FALABELLA_ASC}"),
        ("smartphones", f"/falabella-cl/category/cat720161/Smartphones?{_FALABELLA_1P}{_FALABELLA_ASC}"),
        ("linea_blanca", f"/falabella-cl/category/cat3205/Refrigeradores?{_FALABELLA_1P}{_FALABELLA_ASC}"),
        ("monitores", f"/falabella-cl/category/cat2062/Monitores?{_FALABELLA_1P}{_FALABELLA_ASC}"),
    ),
    # Sodimac no: su robots.txt excluye las páginas con sortBy
    # Paris: grupos de su catálogo
    "paris": (
        ("televisores", "elcTvPulgadas"),
        ("notebooks", "tecCompNotebooks"),
        ("smartphones", "tecCelSmartphones"),
    ),
}

# Mayores descuentos de departamentos completos. Falabella y Sodimac no ordenan por descuento, pero sí filtran
# por tramo. Falabella parte por los más caros (mayor ahorro), de la tienda y marcas oficiales; de los vendedores
# externos solo se leen los descuentos extremos de tecnología y electro. En Sodimac, solo lo que vende Sodimac:
# lo de terceros es el mismo catálogo de Falabella. (categoría, ruta, páginas)
def _discount_filter(pct: int) -> str:
    return f"f.range.derived.variant.discount={pct}%25+dcto+y+m%C3%A1s"


_FALABELLA_DESC = "&sortBy=derived.price.search%2Cdesc"
_FAL = "/falabella-cl/category/"
_SOD = "/sodimac-cl/lista/"
_FALABELLA_OWN = "f.derived.variant.sellerId=FALABELLA&"
_SODIMAC_1P = "f.derived.variant.sellerId=SODIMAC&"
TOP_DISCOUNT_SECTIONS: Dict[str, tuple] = {
    "falabella": (
        ("tecnologia", f"{_FAL}cat7090034/Tecnologia?{_discount_filter(70)}{_FALABELLA_DESC}", 5),
        ("electrodomesticos", f"{_FAL}cat16510006/Electrohogar?{_discount_filter(70)}{_FALABELLA_DESC}", 2),
        ("tecnologia", f"{_FAL}cat7090034/Tecnologia?{_FALABELLA_OWN}{_discount_filter(50)}{_FALABELLA_DESC}", 1),
        ("electrodomesticos", f"{_FAL}cat16510006/Electrohogar?{_FALABELLA_OWN}{_discount_filter(50)}{_FALABELLA_DESC}", 1),
        ("tecnologia", f"{_FAL}cat7090034/Tecnologia?{_FALABELLA_1P}{_discount_filter(50)}{_FALABELLA_DESC}", 4),
        ("electrodomesticos", f"{_FAL}cat16510006/Electrohogar?{_FALABELLA_1P}{_discount_filter(50)}{_FALABELLA_DESC}", 4),
        ("deportes", f"{_FAL}cat2036/Fitness?{_FALABELLA_OWN}{_discount_filter(50)}{_FALABELLA_DESC}", 2),
        ("hogar", f"{_FAL}cat1008/Muebles?{_FALABELLA_OWN}{_discount_filter(50)}{_FALABELLA_DESC}", 4),
        ("hogar", f"{_FAL}cat1005/Dormitorio?{_FALABELLA_OWN}{_discount_filter(50)}{_FALABELLA_DESC}", 4),
        ("vestuario", f"{_FAL}cat2083/Zapatillas?{_FALABELLA_1P}{_discount_filter(60)}{_FALABELLA_DESC}", 2),
    ),
    "sodimac": (
        ("tecnologia", f"{_SOD}cat7090034/Tecnologia?{_SODIMAC_1P}{_discount_filter(30)}", 1),
        ("electrodomesticos", f"{_SOD}cat16510006/Electrohogar?{_SODIMAC_1P}{_discount_filter(30)}", 7),
        ("herramientas", f"{_SOD}cat18320014/Herramientas-electricas-e-inalambricas?{_SODIMAC_1P}{_discount_filter(30)}", 2),
        ("hogar", f"{_SOD}CATG10503/Terrazas?{_SODIMAC_1P}{_discount_filter(30)}", 4),
        ("hogar", f"{_SOD}cat1008/Muebles?{_SODIMAC_1P}{_discount_filter(50)}", 5),
        ("hogar", f"{_SOD}cat1005/Dormitorio?{_SODIMAC_1P}{_discount_filter(50)}", 7),
    ),
    # ABC: precios exclusivos con su tarjeta, hasta 30% bajo el precio internet del momento
    "abc": (
        (OTHER_CATEGORY, "/especial/ofertas-exclusivas-tarjeta-abc/?sz=48", 40),
    ),
}
# Recorrido completo de ABC (~30.000 productos, 48 por página): (categoría, ruta, páginas como máximo)
SECTION_CATALOGS: Dict[str, tuple] = {
    "abc": tuple((category, f"/{path}/?sz=48", 250) for category, path in (
        ("tecnologia", "tecnologia"), ("linea_blanca", "linea-blanca"), ("vestuario", "mujer"), ("vestuario", "hombre"),
        ("vestuario", "ninos"), ("deportes", "deportes"), ("hogar", "hogar"), ("hogar", "dormitorio"),
        ("hogar", "muebles"), (OTHER_CATEGORY, "otras-lineas"),
    )),
}
SECTION_PAGES_PER_CYCLE = 4
LISTING_FULL_PAGE = 40   # con menos productos es la última página de la sección

# Todo lo que la tienda anuncia con 70% o más, de cualquier vendedor, departamento por departamento (~55 páginas,
# una cada dos turnos). Es lo que ve quien filtra por descuento en la tienda. Tecnología y Electrohogar van arriba.
BIG_DISCOUNT_SECTIONS: Dict[str, tuple] = {
    "falabella": tuple(
        (category, f"{_FAL}{path}?{_discount_filter(70)}{_FALABELLA_DESC}", 20)
        for category, path in (
            ("vestuario", "cat7330051/Mujer"),
            ("vestuario", "cat7450065/Hombre"),
            ("vestuario", "cat5620004/Moda-Infantil"),
            ("vestuario", "CATG36089/Calzado-y-zapatillas"),
            ("vestuario", "CATG36391/Accesorios-Moda"),
            ("hogar", "cat2026/Decoracion-e-iluminacion"),
            ("hogar", "cat1005/Dormitorio"),
            ("hogar", "cat1008/Muebles"),
            ("hogar", "cat16610015/Living---Sala-de-Estar"),
            ("hogar", "cat2060/Menaje-Cocina"),
            ("hogar", "cat2061/Menaje-Comedor"),
            ("hogar", "cat01/Cocina-y-Bano"),
            ("hogar", "CATG10139/Organizacion"),
            ("hogar", "CATG10503/Terrazas"),
            (OTHER_CATEGORY, "cat14680031/Juguetes"),
            (OTHER_CATEGORY, "cat690191/Coches-y-Sillas"),
            (OTHER_CATEGORY, "cat9440008/Cuidado-Capilar"),
            (OTHER_CATEGORY, "cat3214/Cuidado-del-Rostro"),
            (OTHER_CATEGORY, "cat690199/Maquillaje"),
            (OTHER_CATEGORY, "cat2069/Perfumes"),
            ("deportes", "cat2036/Fitness"),
            ("deportes", "cat7280237/Ciclismo"),
            ("deportes", "cat6930448/Camping"),
        )
    ),
}

# Con 50% o más hay decenas de miles (casi todo de vendedores externos): de ese tramo, solo lo que venden Falabella y
# las marcas oficiales.
OWN_DISCOUNT_SECTIONS: Dict[str, tuple] = {
    "falabella": tuple(
        (category, path.replace(f"?{_discount_filter(70)}", f"?{_FALABELLA_1P}{_discount_filter(50)}"), 60)
        for category, path, _ in BIG_DISCOUNT_SECTIONS["falabella"]
    ),
}

PARIS_CNSTRC_BASE = "https://ac.cnstrc.com/browse/group_id"
PARIS_CNSTRC_KEY = "key_8pjkPsSkEsJHKgxR"
PARIS_CNSTRC_STOCK_COMUNAS = (
    "13114_I", "13114_L", "DS_S_I", "DS_S_L", "DS_M_I", "DS_M_L", "DS_L_I", "DS_L_L",
)
PARIS_CNSTRC_HOT_GROUPS: Tuple[Tuple[str, str, bool], ...] = (
    ("tecnologia", "tecOfertastecnologia", False),
    ("smartphones", "tecCelSmartphones", True),
    ("notebooks", "tecCompNotebooks", True),
    ("televisores", "elcTvPulgadas", True),
    ("consolas", "tecConsolas", True),
    ("gaming", "tecGamers", True),
    ("audio", "elcAudio-1", True),
    ("linea_blanca", "TodosLineaBlanca", True),
    ("electrodomesticos", "lineablanca", True),
    ("otros", "CategDescuentoParis", False),
    ("otros", "CategOfertas", False),
    ("deportes", "deportes", True),
)
PARIS_CNSTRC_CATEGORY_GROUPS: Dict[str, str] = {
    "smartphones": "tecCelSmartphones",
    "notebooks": "tecCompNotebooks",
    "televisores": "elcTvPulgadas",
    "consolas": "tecConsolas",
    "linea_blanca": "TodosLineaBlanca",
    "audio": "elcAudio-1",
    "monitores": "tecComputadores",
    "componentes": "tecGamers",
    "gaming": "tecGamers",
    "smartwatch": "tecCelSmartwatchWearables",
    "electrodomesticos": "lineablanca",
    "hogar": "muebles",
    "deportes": "deportes",
    "vestuario": "Outlet",
}

PARIS_CNSTRC_ROOT = "ecommerce-root"
# Recorridos de todo lo que Paris anuncia con 40% o más: (grupo, tramo, solo lo que vende Paris). El buscador entrega
# hasta 10.000 productos por consulta y solo filtra por decenas, así que lo de otros vendedores va por departamento.
# Sin "modaCircular": es ropa usada, una prenda por aviso.
PARIS_CNSTRC_MAX_PAGES = 100
PARIS_FULL_PAGE = 80   # de 100 por página; con menos, es la última
PARIS_MARKET_PAGES_PER_TURN = 2
PARIS_OWN_SWEEP = ((PARIS_CNSTRC_ROOT, ("50", "60"), True), (PARIS_CNSTRC_ROOT, ("40", "50"), True))
PARIS_DEPARTMENTS = (
    "tecnologia", "electro", "lineablanca", "zapatos", "deportes", "modamujer", "modahombre", "ninos", "belleza",
    "dormitorio", "muebles", "decohogar", "jugueteria", "Automotriz", "Ferreteria", "Herramientas", "Construccion",
    "jardinterraza", "Mascotas", "masCategorias", "ctgesc", "Outlet",
)
# 70% o más (~22 páginas) y 60% a 70% (~75), de cualquier vendedor: se dan la vuelta en cerca de una hora
PARIS_TOP_SWEEP = ((PARIS_CNSTRC_ROOT, ("70", "inf"), False),)
PARIS_HIGH_SWEEP = ((PARIS_CNSTRC_ROOT, ("60", "70"), False),)
PARIS_MARKET_SWEEP = tuple((g, band, False) for band in (("50", "60"), ("40", "50")) for g in PARIS_DEPARTMENTS)

PARIS_IDS_PER_QUERY = 100
RECHECK_QUEUE_MAX = 30

# Tiendas con carril rápido (una petición a sus ofertas en cada turno corto)
HOT_LANE_STORES = (
    tuple(BIG_STORE_HOT_SECTIONS)
    + tuple(VTEX_STORES)
    + tuple(s for s in MAGENTO_STORES if magento_has_sale_section(s))
    + tuple(s for s, cfg in HTML_STORES.items() if cfg.offers)
    + ("santaisabel",)
)
# Tiendas con recorrido de catálogo propio (las demás solo leen la watchlist y las categorías)
CATALOG_STORES = (
    ("santaisabel", "pcfactory", "spdigital") + tuple(SECTION_CATALOGS) + tuple(VTEX_STORES) + tuple(MAGENTO_STORES) + tuple(HTML_STORES)
)

# PC Factory expone una API JSON pública (la que usa su propio sitio): búsqueda, catálogo completo
# paginado (search=*) y detalle por id. El catálogo (~3.000 productos, 48 por página) se recorre
# por partes en cada ciclo para no saturar su API: con 10 páginas por ciclo de 3 min, una vuelta
# completa toma ~20 min.
PCFACTORY_API = "https://api.pcfactory.cl/pcfactory-services-catalogo/v1/catalogo/productos"
PCFACTORY_HEADERS = {"Origin": "https://www.pcfactory.cl", "Referer": "https://www.pcfactory.cl/"}
PCFACTORY_PAGE_SIZE = 48

# SP Digital (Gatsby): los listados /categories/{sección}/{página}/ traen 48 tarjetas con precio normal,
# precio por transferencia y precio con otros medios de pago. Se recorren por secciones, como Magento.
SPDIGITAL_SECTIONS = ("/categories/componentes/", "/categories/computacion/", "/categories/gaming-y-streaming/",
                      "/categories/audio-y-musica/", "/categories/conectividad-y-redes/", "/categories/hogar-y-oficina/",
                      "/categories/otras-categorias/")
SPDIGITAL_PAGES_PER_CYCLE = 3
# Santa Isabel (Cencosud, mismo sitio que Jumbo): secciones del supermercado con ?page=N; pasada la
# última página repite la primera, así que la sección termina cuando una página no trae productos nuevos.
SANTAISABEL_SECTIONS = ("/ofertas", "/botilleria", "/despensa", "/limpieza", "/cuidado-personal-y-bebe",
                        "/hogar-jugueteria-y-libreria", "/chocolates-galletas-y-snacks", "/lacteos-huevos-y-congelados",
                        "/mascotas", "/carnes-y-pescados", "/quesos-y-fiambres", "/productos-importados")
SANTAISABEL_PAGES_PER_CYCLE = 3
SANTAISABEL_MAX_PAGES = 15

_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL)
_BOT_CHALLENGE_MARKERS = ("captcha", "perimeterx", "px-captcha", "are you a robot", "access denied")

STORE_NAMES = {
    "falabella": "Falabella", "ripley": "Ripley", "paris": "Paris", "abc": "ABC",
    "jumbo": "Jumbo", "hp": "HP", "winpy": "Winpy", "sodimac": "Sodimac", "pcfactory": "PC Factory",
    "spdigital": "SP Digital", "santaisabel": "Santa Isabel",
    **{sid: cfg[0] for sid, cfg in VTEX_STORES.items()},
    **{sid: cfg[0] for sid, cfg in SHOPIFY_STORES.items()},
    **{sid: cfg[0] for sid, cfg in MAGENTO_STORES.items()},
    **{sid: cfg.name for sid, cfg in HTML_STORES.items()},
}
STORE_BASE = {
    "falabella": "https://www.falabella.com",
    "ripley": "https://simple.ripley.cl",
    "paris": "https://www.paris.cl",
    "abc": "https://www.abc.cl",
    "jumbo": "https://www.jumbo.cl",
    "hp": "https://www.hp.com",
    "winpy": "https://www.winpy.cl",
    **{sid: cfg[1] for sid, cfg in VTEX_STORES.items()},
    **{sid: cfg[1] for sid, cfg in SHOPIFY_STORES.items()},
    **{sid: cfg[1] for sid, cfg in MAGENTO_STORES.items()},
    **{sid: cfg.base for sid, cfg in HTML_STORES.items()},
    "sodimac": "https://www.sodimac.cl",
    "pcfactory": "https://www.pcfactory.cl",
    "spdigital": "https://www.spdigital.cl",
    "santaisabel": "https://www.santaisabel.cl",
}

# Categorías verificadas para lectura directa (clave -> ruta)
CATEGORY_PATHS: Dict[str, Dict[str, str]] = {
    "falabella": {
        "tecnologia": "/falabella-cl/category/cat40052/Computadores?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "smartphones": "/falabella-cl/category/cat720161/Smartphones?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "notebooks": "/falabella-cl/category/cat70057/Notebooks?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "consolas": "/falabella-cl/category/cat202303/Consolas?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "televisores": "/falabella-cl/category/cat7190148/Smart-TV?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "linea_blanca": "/falabella-cl/category/cat3205/Refrigeradores",
        "audio": "/falabella-cl/category/cat2005/Audio?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "monitores": "/falabella-cl/category/cat2062/Monitores?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "componentes": "/falabella-cl/category/cat13520029/Componentes-gamer?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "gaming": "/falabella-cl/category/cat2023/Videojuegos",
        "smartwatch": "/falabella-cl/category/cat4290063/SmartWatch?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "electrodomesticos": "/falabella-cl/category/cat2034/Electrodomesticos-Cocina?f.derived.variant.sellerId_popularBrand=FALABELLA+Y+MEJORES+MARCAS",
        "hogar": "/falabella-cl/category/cat1008/Muebles",
        "deportes": "/falabella-cl/category/cat2036/Fitness",
        "vestuario": "/falabella-cl/category/cat2083/Zapatillas",
    },
    # Sodimac: las rutas /lista/cat... soportan paginación y filtros de Falabella (su robots.txt excluye el buscador).
    # Solo lo que vende Sodimac: lo de terceros es el mismo catálogo de Falabella y saldría repetido.
    "sodimac": {
        "televisores": "/sodimac-cl/lista/cat7190148/Smart-TV?f.derived.variant.sellerId=SODIMAC",
        "linea_blanca": "/sodimac-cl/lista/cat3205/Refrigeradores?f.derived.variant.sellerId=SODIMAC",
        "lavadoras": "/sodimac-cl/lista/cat4060/Lavadoras?f.derived.variant.sellerId=SODIMAC",
        "herramientas": "/sodimac-cl/lista/cat18320014/Herramientas-electricas-e-inalambricas?f.derived.variant.sellerId=SODIMAC",
        "consolas": "/sodimac-cl/lista/cat2023/Videojuegos?f.derived.variant.sellerId=SODIMAC",
        "audio": "/sodimac-cl/lista/cat2005/Audio?f.derived.variant.sellerId=SODIMAC",
        "electrodomesticos": "/sodimac-cl/lista/cat2034/Electrodomesticos-Cocina?f.derived.variant.sellerId=SODIMAC",
        "monitores": "/sodimac-cl/lista/cat2062/Monitores?f.derived.variant.sellerId=SODIMAC",
        "hogar": "/sodimac-cl/lista/cat1008/Muebles?f.derived.variant.sellerId=SODIMAC",
        "deportes": "/sodimac-cl/lista/cat2036/Fitness?f.derived.variant.sellerId=SODIMAC",
    },
    # Paris: Next.js App Router; cada página trae ~30 productos. En recorrido alterna orden por defecto y mejor descuento.
    "paris": {
        "smartphones": "/tecnologia/celulares/",
        "notebooks": "/tecnologia/computadores/notebooks/",
        "televisores": "/electro/television/",
        "consolas": "/tecnologia/consolas-videojuegos/",
        "linea_blanca": "/search?q=refrigerador",
        "audio": "/electro/audio/",
        "monitores": "/search?q=monitor",
        "componentes": "/search?q=ssd+nvme",
        "gaming": "/search?q=teclado+mouse+gamer",
        "smartwatch": "/search?q=smartwatch",
        "electrodomesticos": "/linea-blanca/electrodomesticos/",
        "hogar": "/muebles/outlet-muebles/",
        "deportes": "/outlet/outlet-deportes/",
        "vestuario": "/outlet/?sortby=best-discount+desc",
    },
    # ABC (Salesforce Commerce Cloud): ?sz=48 trae 48 productos por página (su robots.txt excluye el buscador)
    "abc": {
        "televisores": "/tecnologia/televisores/?sz=48",
        "smartphones": "/tecnologia/celulares/?sz=48",
        "linea_blanca": "/linea-blanca/refrigeradores/?sz=48",
        "notebooks": "/tecnologia/computadores/notebooks/?sz=48",
        "consolas": "/tecnologia/mundo-gamer/?sz=48",
        "audio": "/tecnologia/audio/?sz=48",
        "electrodomesticos": "/linea-blanca/electrodomesticos/?sz=48",
        "hogar": "/dormitorio/?sz=48",
    },
    # Jumbo (Cencosud; Next.js App Router): solo vende electro pequeño y accesorios de tecnología.
    # Su búsqueda responde 404 a peticiones directas, así que se leen estas dos categorías (~50 por página).
    "jumbo": {
        "linea_blanca": "/hogar-electro-y-libreria/electro-y-tecnologia/electrodomesticos",
        "notebooks": "/hogar-electro-y-libreria/electro-y-tecnologia/tecnologia",
    },
    # HP Store (Magento): hasta 36 notebooks por página (el catálogo tiene ~55)
    "hp": {
        "notebooks": "/cl-es/shop/notebooks.html?product_list_limit=36",
    },
    # Winpy: HTML propio, ~40 productos por página
    "winpy": {
        "notebooks": "/portatiles/notebooks/",
        "smartphones": "/portatiles/celulares/",
    },
    "ripley": {
        "smartphones": "/tecno/celulares",
        "notebooks": "/tecno/computacion/notebooks",
        "televisores": "/tecno/television",
        "consolas": "/tecno/mundo-gamer",
        "linea_blanca": "/electro/refrigeracion",
        "audio": "/search/audifonos%20parlante",
        "monitores": "/tecno/computacion/monitores",
        "componentes": "/search/tarjeta%20de%20video",
        "gaming": "/tecno/mundo-gamer",
        "smartwatch": "/search/smartwatch",
        "electrodomesticos": "/electro/electrodomesticos",
        "hogar": "/outlet/decohogar",
        "deportes": "/outlet/deporte",
        "vestuario": "/outlet/calzado",
    },
}


class BlockedError(Exception):
    """La tienda respondió con un bloqueo o una página sin datos utilizables."""


class StoreBackoff:
    """Pausa con espera exponencial por tienda tras un bloqueo (10 min, 20, 40… hasta 2 h)."""

    def __init__(self, base_seconds: float = 600.0, max_seconds: float = 7200.0, clock: Callable[[], float] = time.monotonic):
        self.base = base_seconds
        self.max = max_seconds
        self.clock = clock
        self._failures: Dict[str, int] = {}
        self._paused_until: Dict[str, float] = {}
        self._lock = threading.Lock()

    def is_paused(self, store_id: str) -> bool:
        with self._lock:
            return self.clock() < self._paused_until.get(store_id, 0.0)

    def remaining_seconds(self, store_id: str) -> float:
        with self._lock:
            return max(0.0, self._paused_until.get(store_id, 0.0) - self.clock())

    def record_block(self, store_id: str, reason: str) -> float:
        with self._lock:
            n = self._failures.get(store_id, 0) + 1
            self._failures[store_id] = n
            wait = min(self.max, self.base * (2 ** (n - 1)))
            self._paused_until[store_id] = self.clock() + wait
        logger.warning("⛔ [Lectura directa] %s bloqueó o no entregó datos (%s). Pausa de %.0f min.", store_id, reason, wait / 60)
        return wait

    def record_success(self, store_id: str) -> None:
        with self._lock:
            if self.clock() < self._paused_until.get(store_id, 0.0):
                return   # respuesta de una petición que ya iba en camino cuando la tienda bloqueó: la pausa sigue
            self._failures.pop(store_id, None)
            self._paused_until.pop(store_id, None)


def _extract_next_data(html: str) -> Dict[str, Any]:
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        raise BlockedError("página sin __NEXT_DATA__")
    return json.loads(m.group(1))


def _clean_price(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, list):
        val = val[0] if val else ""
    digits = re.sub(r"[^\d]", "", str(val))
    return float(digits) if digits else 0.0


def _falabella_prices(prices: List[Dict[str, Any]]) -> tuple:
    """Clasifica los precios de Falabella: (actual, normal, cmr)."""
    current = normal = 0.0
    card: Optional[float] = None
    for p in prices or []:
        ptype = str(p.get("type", "")).lower()
        val = _clean_price(p.get("price"))
        if val <= 0:
            continue
        if "normal" in ptype:
            normal = normal or val
        elif "cmr" in ptype:
            card = val
        elif current == 0.0 or val < current:
            current = val
    if current <= 0 and normal > 0:
        current = normal
    if normal <= 0:
        normal = current
    if card is not None and card >= current:
        card = None
    return current, normal, card


def _infer_category(title: str, default: str) -> str:
    t = title.lower()
    rules = (
        (("notebook", "laptop", "macbook"), "notebooks"),
        (("celular", "smartphone", "iphone", "galaxy"), "smartphones"),
        (("smart tv", "televisor", "qled", "oled"), "televisores"),
        (("consola", "playstation", "xbox", "nintendo switch"), "consolas"),
        (("tarjeta de video", "rtx", "radeon"), "componentes"),
    )
    for keys, cat in rules:
        if any(k in t for k in keys):
            return cat
    if default == OTHER_CATEGORY:
        return classify_category(title)
    return default


def parse_falabella_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """Productos de una página de categoría o búsqueda de Falabella."""
    data = _extract_next_data(html)
    results = data.get("props", {}).get("pageProps", {}).get("results") or []
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in results:
        title = str(raw.get("displayName") or "").strip()
        url = raw.get("url") or ""
        pid = canonical_product_id("falabella", url)
        current, normal, card = _falabella_prices(raw.get("prices"))
        if not title or not pid or current <= 0 or title.lower().startswith("no vendible"):
            continue
        media = raw.get("mediaUrls") or []
        brand = str(raw.get("brand") or "").strip() or None
        seller = str(raw.get("sellerName") or "").strip() or None
        items.append(ProductItem(
            id=pid, store_id="falabella", store_name=STORE_NAMES["falabella"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=normal,
            card_price=card, url=url, image_url=media[0] if media else None, in_stock=True,
            brand=brand, seller=seller, timestamp=now, source="direct",
        ))
    return items


_NEXT_F_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')


def _paris_products(html: str) -> List[Dict[str, Any]]:
    """
    Productos del flujo RSC de Next.js App Router de Paris (self.__next_f): objetos con formato
    commercetools ('masterVariant.prices' con regular / offer / paymentMethod).
    """
    flight = _next_flight(html)
    decoder = json.JSONDecoder()
    found: Dict[str, Dict[str, Any]] = {}
    for m in re.finditer(r'"masterVariant"', flight):
        j = m.start()
        for _ in range(400):   # retroceder hasta el inicio del objeto producto
            j = flight.rfind("{", 0, j)
            if j < 0:
                break
            try:
                obj, _ = decoder.raw_decode(flight, j)
            except ValueError:
                continue
            if isinstance(obj, dict) and "masterVariant" in obj:
                key = str(obj.get("key") or obj.get("id") or "")
                if key:
                    found.setdefault(key, obj)
                break
    return list(found.values())


def _cent_amount(price: Any) -> float:
    value = (price or {}).get("value") or {}
    amount = value.get("centAmount")
    digits = int(value.get("fractionDigits") or 0)
    return float(amount) / (10 ** digits) if amount else 0.0


def parse_paris_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """Productos de Paris: precio normal (regular), oferta (offer) y tarjeta Cencosud (paymentMethod)."""
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in _paris_products(html):
        if raw.get("publish") is False:
            continue
        title = " ".join(str(raw.get("name") or "").split())   # Paris usa espacios duros (\xa0)
        slug = str(raw.get("slug") or "").strip()
        mv = raw.get("masterVariant") or {}
        prices = mv.get("prices") or {}
        normal = _cent_amount(prices.get("regular"))
        offer = _cent_amount(prices.get("offer"))
        card = _cent_amount(prices.get("paymentMethod")) or None
        current = offer or normal
        if not title or not slug or current <= 0:
            continue
        url = f"{STORE_BASE['paris']}/{slug}.html"
        pid = canonical_product_id("paris", url)
        if not pid:
            continue
        if card is not None and card >= current:
            card = None
        images = mv.get("images") or []
        image = images[0].get("url") if images and isinstance(images[0], dict) else None
        brand = str(raw.get("brand") or "").strip() or None
        sellers = raw.get("sellers") or []
        seller = str(sellers[0] or "").strip() or None if sellers else None
        items.append(ProductItem(
            id=pid, store_id="paris", store_name=STORE_NAMES["paris"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=normal or current,
            card_price=card, url=url, image_url=image, in_stock=True, brand=brand, seller=seller,
            timestamp=now, source="direct",
        ))
    return items


def parse_paris_product(html: str, url: str) -> Optional[ProductItem]:
    """Página de producto de Paris: el producto de la URL entre los objetos del flujo RSC."""
    target = canonical_product_id("paris", url)
    for item in parse_paris_listing(html):
        if item.id == target:
            return item
    return None


def _next_flight(html: str) -> str:
    """Texto del flujo RSC de Next.js App Router (self.__next_f) de la página."""
    chunks = _NEXT_F_RE.findall(html or "")
    if not chunks:
        raise BlockedError("página sin self.__next_f")
    return "".join(json.loads('"' + c + '"') for c in chunks)


def parse_jumbo_listing(html: str, category_hint: str = "tecnologia", store_id: str = "jumbo") -> List[ProductItem]:
    """
    Productos de Jumbo: objetos "product" del flujo RSC con items[0].price (precio actual),
    listPrice (normal) y stock. La ficha usa los mismos objetos (el producto y sus relacionados).
    Santa Isabel (también Cencosud) usa el mismo sitio, con store_id="santaisabel".
    """
    flight = _next_flight(html)
    decoder = json.JSONDecoder()
    items: List[ProductItem] = []
    seen: set = set()
    now = datetime.now(timezone.utc)
    for m in re.finditer(r'"product":\{"productId"', flight):
        try:
            raw, _ = decoder.raw_decode(flight, m.start() + len('"product":'))
        except ValueError:
            continue
        slug = str(raw.get("slug") or "").strip()
        raw_skus = [s for s in (raw.get("items") or []) if isinstance(s, dict)]
        in_stock_skus = [s for s in raw_skus if bool(s.get("stock", True)) and float(s.get("price") or 0) > 0]
        sku = (in_stock_skus[0] if in_stock_skus else next((s for s in raw_skus if float(s.get("price") or 0) > 0), raw_skus[0] if raw_skus else {})) or {}
        url = f"{STORE_BASE[store_id]}/{slug}/p"
        pid = canonical_product_id(store_id, url)
        if not pid or pid in seen:
            continue
        title = " ".join(str(sku.get("name") or "").split())
        try:
            current = float(sku.get("price") or 0)
            normal = float(sku.get("listPrice") or 0)
        except (TypeError, ValueError):
            continue
        if not title or current <= 0:
            continue
        seen.add(pid)
        images = sku.get("images") or []
        items.append(ProductItem(
            id=pid, store_id=store_id, store_name=STORE_NAMES[store_id], title=title,
            category=_infer_category(title, category_hint), current_price=current,
            normal_price=max(normal, current), card_price=None, url=url,
            image_url=images[0] if images and str(images[0]).startswith("http") else None,
            in_stock=bool(sku.get("stock", True)), timestamp=now, source="direct",
        ))
    return items


def parse_jumbo_product(html: str, url: str, store_id: str = "jumbo") -> Optional[ProductItem]:
    """Ficha de Jumbo (o Santa Isabel): el producto de la URL entre los objetos del flujo RSC."""
    target = canonical_product_id(store_id, url)
    for item in parse_jumbo_listing(html, store_id=store_id):
        if item.id == target:
            return item
    return None


def parse_santaisabel_listing(html: str, category_hint: str = "otros") -> List[ProductItem]:
    return parse_jumbo_listing(html, category_hint, store_id="santaisabel")


def parse_santaisabel_product(html: str, url: str) -> Optional[ProductItem]:
    return parse_jumbo_product(html, url, store_id="santaisabel")


def parse_vtex_products(store_id: str, products: Any) -> List[ProductItem]:
    """
    Productos de la API de catálogo VTEX: elige la oferta más barata con stock disponible
    (commertialOffer.Price = actual, ListPrice = normal, AvailableQuantity = stock).
    """
    if not isinstance(products, list):
        raise BlockedError("respuesta VTEX inesperada")
    name, _, hint = VTEX_STORES[store_id]
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in products:
        try:
            best_offer = None
            best_sku = None
            best_in_stock_offer = None
            best_in_stock_sku = None
            for sku in (raw.get("items") or []):
                if not isinstance(sku, dict):
                    continue
                for seller in (sku.get("sellers") or []):
                    off = (seller or {}).get("commertialOffer") or {}
                    try:
                        p_val = float(off.get("Price") or 0)
                    except (TypeError, ValueError):
                        continue
                    if p_val <= 0:
                        continue
                    qty_val = int(off.get("AvailableQuantity") or 0)
                    if qty_val > 0 and (best_in_stock_offer is None or p_val < float(best_in_stock_offer.get("Price") or 0)):
                        best_in_stock_offer = off
                        best_in_stock_sku = sku
                    if best_offer is None or p_val < float(best_offer.get("Price") or 0):
                        best_offer = off
                        best_sku = sku
            offer = best_in_stock_offer or best_offer or {}
            chosen_sku = best_in_stock_sku or best_sku or {}
            current = float(offer.get("Price") or 0)
            normal = float(offer.get("ListPrice") or 0)
            listed = None
            if store_id in VTEX_INFLATED_LIST_PRICE:
                listed, normal = (normal if normal > current else None), current
            # Productos vendidos por unidad de medida (pisos por m², telas por metro): Price viene por
            # unidad y ListPrice no, así que compararlos inventa descuentos del 70% (MK: porcelanato a
            # $13.990,27 el m² con "normal" $59.790). PriceWithoutDiscount sí está en la misma unidad.
            multiplier = float(chosen_sku.get("unitMultiplier") or 1)
            if abs(multiplier - 1.0) > 1e-6:
                listed = None
                normal = float(offer.get("PriceWithoutDiscount") or current)
        except (AttributeError, IndexError, TypeError, ValueError):
            continue
        title = " ".join(str(raw.get("productName") or "").split())
        url = str(raw.get("link") or "")
        pid = canonical_product_id(store_id, url)
        if not pid or not title or current <= 0:
            continue
        images = chosen_sku.get("images") or []
        items.append(ProductItem(
            id=pid, store_id=store_id, store_name=name, title=title,
            category=_infer_category(title, hint), current_price=current, normal_price=max(normal, current),
            card_price=None, list_price=listed, url=url, image_url=images[0].get("imageUrl") if images else None,
            in_stock=int(offer.get("AvailableQuantity") or 0) > 0, timestamp=now, source="direct",
        ))
    return items


def parse_shopify_products(store_id: str, products: Any) -> List[ProductItem]:
    """
    Productos de /products.json de Shopify: la variante disponible más barata
    (price = actual, compare_at_price = normal) y el enlace /products/{handle}.
    """
    if not isinstance(products, list):
        raise BlockedError("respuesta Shopify inesperada")
    name, base, hint = SHOPIFY_STORES[store_id]
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in products:
        variants = [v for v in (raw.get("variants") or []) if isinstance(v, dict)]
        # /products/{handle}.json no trae "available": sin el campo, el stock no se da por agotado
        available = [v for v in variants if v.get("available", True)]
        positive = []
        for v in (available or variants):
            try:
                if float(v.get("price") or 0) > 0:
                    positive.append(v)
            except (TypeError, ValueError):
                continue
        try:
            variant = min(positive, key=lambda v: float(v.get("price") or 0))
            current = float(variant.get("price") or 0)
            normal = float(variant.get("compare_at_price") or 0)
            listed = None
            if store_id in SHOPIFY_INFLATED_COMPARE_PRICE:
                listed, normal = (normal if normal > current else None), 0.0
        except (TypeError, ValueError):
            continue
        title = " ".join(str(raw.get("title") or "").split())
        handle = str(raw.get("handle") or "").strip()
        url = f"{base}/products/{handle}"
        pid = canonical_product_id(store_id, url)
        if not pid or not title or current <= 0:
            continue
        images = raw.get("images") or []
        items.append(ProductItem(
            id=pid, store_id=store_id, store_name=name, title=title,
            category=_infer_category(title, hint), current_price=current, normal_price=max(normal, current),
            card_price=None, list_price=listed, url=url, image_url=images[0].get("src") if images and isinstance(images[0], dict) else None,
            in_stock=bool(available), timestamp=now, source="direct",
        ))
    return items


def _hp_prices(node: Any) -> tuple:
    """(actual, normal) de HP: precio final y, si hay rebaja, el precio anterior (oldPrice) de Magento."""
    def amount(selector: str) -> float:
        el = node.select_one(selector)
        try:
            return float(el["data-price-amount"]) if el else 0.0
        except (TypeError, ValueError, KeyError):
            return 0.0

    current = amount("[data-price-type=finalPrice][data-price-amount]")
    old = amount("[data-price-type=oldPrice][data-price-amount]")
    return current, max(old, current)


def parse_hp_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """Productos de la HP Store Chile (Magento): li.product-item con a.product-item-link y precios data-price-amount."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    tiles = soup.select("li.product-item")
    if not tiles and "data-price-amount" not in (html or ""):
        raise BlockedError("página sin productos")
    items: List[ProductItem] = []
    seen: set = set()
    now = datetime.now(timezone.utc)
    for tile in tiles:
        link = tile.select_one("a.product-item-link[href]")
        if link is None:
            continue
        url = link["href"].split("#")[0]
        pid = canonical_product_id("hp", url)
        title = " ".join(link.get_text(" ").split())
        current, normal = _hp_prices(tile)
        if not pid or pid in seen or not title or current <= 0:
            continue
        seen.add(pid)
        img = tile.select_one("img[src^='http']")
        items.append(ProductItem(
            id=pid, store_id="hp", store_name=STORE_NAMES["hp"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=normal,
            card_price=None, url=url, image_url=img["src"] if img else None,
            in_stock="agotado" not in tile.get_text(" ").lower(), timestamp=now, source="direct",
        ))
    return items


def parse_magento_listing(store_id: str, html: str, category_hint: Optional[str] = None) -> tuple:
    """
    (productos, total) de un listado Magento 2: li.product-item con su enlace (a.product-item-link,
    o el de .product-item-name) y precios data-price-amount (finalPrice / oldPrice).
    """
    from bs4 import BeautifulSoup

    name, base, hint, _ = MAGENTO_STORES[store_id]
    soup = BeautifulSoup(html or "", "html.parser")
    tiles = soup.select("li.product-item")
    if not tiles and "data-price-amount" not in (html or ""):
        raise BlockedError("página sin productos")
    items: List[ProductItem] = []
    seen: set = set()
    now = datetime.now(timezone.utc)
    for tile in tiles:
        link = tile.select_one("a.product-item-link[href]") or tile.select_one(".product-item-name a[href]")
        if link is None:
            continue
        url = urllib.parse.urljoin(base, link["href"].split("?")[0].split("#")[0])
        pid = canonical_product_id(store_id, url)
        title = " ".join((link.get("title") or link.get_text(" ")).split())
        current, normal = _hp_prices(tile)
        if not pid or pid in seen or not title or current <= 0:
            continue
        seen.add(pid)
        img = tile.select_one("img[data-src^='http']") or tile.select_one("img[src^='http']")
        items.append(ProductItem(
            id=pid, store_id=store_id, store_name=name, title=title,
            category=_infer_category(title, category_hint or hint), current_price=current, normal_price=normal,
            card_price=None, url=url, image_url=(img.get("data-src") or img.get("src")) if img else None,
            in_stock="agotado" not in tile.get_text(" ").lower(), timestamp=now, source="direct",
        ))
    toolbar = soup.select_one(".toolbar-amount") or soup.select_one(".toolbar-number")
    numbers = re.findall(r"\d+", (toolbar.get_text(" ") if toolbar else "").replace(".", "").replace(",", ""))   # "de 2.435"
    total = int(numbers[-1]) if numbers else None
    return items, total


_MAGENTO_PRODUCT_PAGE = "product-info-main"
# Responden sus listados pero rechazan sus fichas (HTTP 403), y cada rechazo pausaba la tienda entera: no se piden.
# Sus ofertas se mantienen vigentes solo por lo que muestran los listados
NO_PRODUCT_PAGE_STORES = {"falabella"}


def parse_magento_product(store_id: str, html: str, url: str) -> Optional[ProductItem]:
    """Ficha Magento 2: nombre en el h1 y precios en .product-info-main (igual que HP)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    pid = canonical_product_id(store_id, url)
    main = soup.select_one(".product-info-main") or soup
    h1 = soup.select_one("h1")
    title = " ".join(h1.get_text(" ").split()) if h1 else ""
    current, normal = _hp_prices(main)
    if not pid or not title or current <= 0:
        return None
    stock = main.select_one(".stock")
    name, _, hint, _ = MAGENTO_STORES[store_id]
    return ProductItem(
        id=pid, store_id=store_id, store_name=name, title=title, category=_infer_category(title, hint),
        current_price=current, normal_price=normal, card_price=None, url=url,
        in_stock=not (stock and "agotado" in stock.get_text(" ").lower()),
        timestamp=datetime.now(timezone.utc), source="direct",
    )


def parse_hp_product(html: str, url: str) -> Optional[ProductItem]:
    """Ficha de HP: nombre en el h1 y precios en el bloque .product-info-main."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    pid = canonical_product_id("hp", url)
    main = soup.select_one(".product-info-main") or soup
    h1 = soup.select_one("h1")
    title = " ".join(h1.get_text(" ").split()) if h1 else ""
    current, normal = _hp_prices(main)
    if not pid or not title or current <= 0:
        return None
    stock = main.select_one(".stock")
    in_stock = not (stock and "agotado" in stock.get_text(" ").lower())
    return ProductItem(
        id=pid, store_id="hp", store_name=STORE_NAMES["hp"], title=title,
        category=_infer_category(title, "tecnologia"), current_price=current, normal_price=normal,
        card_price=None, url=url, in_stock=in_stock, timestamp=datetime.now(timezone.utc), source="direct",
    )


def _clp(text: str) -> float:
    digits = re.sub(r"[^\d]", "", text or "")
    return float(digits) if digits else 0.0


def parse_winpy_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """
    Productos de Winpy: <article> con p.model (nombre y enlace /venta/…/) y p.valor (precio).
    El listado muestra el precio por transferencia (el más bajo); la ficha agrega un "antes" más alto.
    Para que listado y ficha coincidan (la confirmación los compara), el precio de referencia es el
    mismo precio mostrado y las bajas reales se detectan contra el historial propio.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    tiles = [a for a in soup.select("article") if a.select_one("p.valor")]
    if not tiles and 'class="valor"' not in (html or ""):
        raise BlockedError("página sin productos")
    items: List[ProductItem] = []
    seen: set = set()
    now = datetime.now(timezone.utc)
    for tile in tiles:
        link = tile.select_one("p.model a[href]")
        if link is None:
            continue
        url = urllib.parse.urljoin(STORE_BASE["winpy"], link["href"].split("?")[0])
        pid = canonical_product_id("winpy", url)
        title = " ".join((link.get("title") or link.get_text(" ")).split())
        current = _clp(tile.select_one("p.valor").get_text())
        if not pid or pid in seen or not title or current <= 0:
            continue
        seen.add(pid)
        img = tile.select_one("img[src]")
        image = urllib.parse.urljoin(STORE_BASE["winpy"], img["src"]) if img else None
        items.append(ProductItem(
            id=pid, store_id="winpy", store_name=STORE_NAMES["winpy"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=current,
            card_price=None, url=url, image_url=image,
            in_stock="agotado" not in tile.get_text(" ").lower(), timestamp=now, source="direct",
        ))
    return items


def parse_winpy_product(html: str, url: str) -> Optional[ProductItem]:
    """Ficha de Winpy: h1, precio por transferencia en .price-oferta h2 y disponibilidad en #stock-product."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    pid = canonical_product_id("winpy", url)
    h1 = soup.select_one("h1")
    price = soup.select_one(".price-oferta h2")
    title = " ".join(h1.get_text(" ").split()) if h1 else ""
    current = _clp(price.get_text()) if price else 0.0
    if not pid or not title or current <= 0:
        return None
    stock = soup.select_one("#stock-product")
    in_stock = not (stock and "agotado" in stock.get_text(" ").lower())
    return ProductItem(
        id=pid, store_id="winpy", store_name=STORE_NAMES["winpy"], title=title,
        category=_infer_category(title, "tecnologia"), current_price=current, normal_price=current,
        card_price=None, url=url, in_stock=in_stock, timestamp=datetime.now(timezone.utc), source="direct",
    )


_CLP_RE = re.compile(r"\$\s?\d{1,3}(?:\.\d{3})+")


def _spdigital_prices(texts: List[str]) -> tuple:
    """(actual, normal) de SP Digital a partir de sus precios en orden: normal, transferencia, otros medios."""
    prices = [_clp(t) for t in texts if _CLP_RE.fullmatch(t.strip())]
    if len(prices) >= 3:
        return prices[1], max(prices[0], prices[1])   # transferencia (el más bajo) y precio normal
    if prices:
        return prices[0], prices[0]
    return 0.0, 0.0


def parse_spdigital_listing(html: str, category_hint: str = "tecnologia") -> tuple:
    """(productos, última página) de un listado de SP Digital: tarjetas Fractal-ProductCard."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    cards = soup.select('div[data-fractalds="t:m|n:productcard|v:default"]')
    if not cards:
        raise BlockedError("página sin productos")
    items: List[ProductItem] = []
    seen: set = set()
    now = datetime.now(timezone.utc)
    for card in cards:
        links = [a for a in card.select("a[href]") if a.get_text(strip=True)]
        if not links:
            continue
        link = max(links, key=lambda a: len(a.get_text(strip=True)))   # el nombre, no la marca
        url = urllib.parse.urljoin(STORE_BASE["spdigital"], link["href"].split("?")[0])
        pid = canonical_product_id("spdigital", url)
        title = " ".join(link.get_text(" ").split())
        box = card.select_one(".Fractal-ProductCard__price--container")
        current, normal = _spdigital_prices(list(box.stripped_strings) if box else [])
        if not pid or pid in seen or not title or current <= 0:
            continue
        seen.add(pid)
        img = card.select_one("img[src]")
        image = urllib.parse.urljoin("https:", img["src"]) if img else None
        items.append(ProductItem(
            id=pid, store_id="spdigital", store_name=STORE_NAMES["spdigital"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=normal,
            card_price=None, url=url, image_url=image,
            in_stock="agotado" not in card.get_text(" ").lower(), timestamp=now, source="direct",
        ))
    pages = [int(n) for n in re.findall(r'href="/categories/[a-z0-9-]+/(\d+)/', html or "")]
    return items, max(pages + [1])


def parse_spdigital_product(html: str, url: str) -> Optional[ProductItem]:
    """Ficha de SP Digital: h1 y, a continuación, precio normal, transferencia y otros medios de pago."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    pid = canonical_product_id("spdigital", url)
    h1 = soup.select_one("h1")
    if not pid or h1 is None:
        return None
    # Evitar capturar cuotas ("12 cuotas de $12.990") antes de los precios reales del producto
    _INSTALLMENT_RE = re.compile(r"(?:cuota|inter[eé]s|meses|cae\b|pie\b)", re.IGNORECASE)
    texts = []
    for t in h1.find_all_next(string=_CLP_RE):
        parent_txt = t.parent.get_text(" ") if getattr(t, "parent", None) else str(t)
        if _INSTALLMENT_RE.search(parent_txt):
            continue
        texts.append(t)
        if len(texts) >= 3:
            break
    current, normal = _spdigital_prices([str(t) for t in texts])
    title = " ".join(h1.get_text(" ").split())
    if not title or current <= 0:
        return None
    page_text = soup.get_text(" ").lower()
    return ProductItem(
        id=pid, store_id="spdigital", store_name=STORE_NAMES["spdigital"], title=title,
        category=_infer_category(title, "tecnologia"), current_price=current, normal_price=normal,
        card_price=None, url=url, in_stock="agotado" not in page_text,
        timestamp=datetime.now(timezone.utc), source="direct",
    )


def _abc_price(node: Any, selector: str) -> float:
    span = node.select_one(f"{selector} .price-value[data-value]")
    try:
        return float(span["data-value"]) if span else 0.0
    except (TypeError, ValueError):
        return 0.0


def _abc_prices(node: Any) -> tuple:
    """(tarjeta, actual, referencia) de ABC: la referencia es el precio internet (el "normal" está inflado)."""
    card = _abc_price(node, ".js-tlp-price")
    internet = _abc_price(node, ".js-internet-price")
    listed_normal = _abc_price(node, ".js-normal-price")
    current = internet or card or listed_normal
    if not card or card >= current:
        card = None
    return card, current, current


def _abc_list_price(node: Any, current: float) -> Optional[float]:
    """Precio "normal" que muestra ABC, si es mayor: solo para saber qué descuento anuncia."""
    listed = _abc_price(node, ".js-normal-price")
    return listed if listed > current else None


def parse_abc_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """
    Productos de ABC (ex La Polar; Salesforce Commerce Cloud). Cada tarjeta
    div.product-tile__wrapper[data-pid] trae sus precios en spans .price-value[data-value]:
    .js-tlp-price (tarjeta ABC/La Polar), .js-internet-price (internet) y .js-normal-price ("normal").

    El "normal" de ABC está inflado en todo el catálogo (un LED 55" LG: "normal" $1.799.990,
    se vende a $583.992; los 48 TVs de la categoría aparecían con más de 30% de descuento).
    Como con PC Factory, la referencia es el precio internet: las bajas reales se detectan contra
    el historial propio y la referencia de mercado, no contra el precio tachado de la tienda.
    """
    from bs4 import BeautifulSoup
    import html as html_lib

    soup = BeautifulSoup(html or "", "html.parser")
    tiles = soup.select("div.product-tile__wrapper[data-pid]")
    if not tiles and "data-pid" not in (html or ""):
        raise BlockedError("página sin tarjetas de producto")

    items: List[ProductItem] = []
    seen: set = set()
    now = datetime.now(timezone.utc)
    for tile in tiles:
        link = tile.select_one("a[href$='.html']")
        href = link.get("href") if link else ""
        url = href if href.startswith("http") else f"{STORE_BASE['abc']}{href}"
        pid = canonical_product_id("abc", url)
        if not pid or pid in seen:
            continue
        title = ""
        for el in tile.select("[data-gtm]"):
            try:
                data = json.loads(html_lib.unescape(el.get("data-gtm") or ""))
            except ValueError:
                continue
            name = ((data.get("ecommerce") or {}).get("impressions") or {}).get("name") or (
                data.get("action") if data.get("event") == "ProductName" else None
            )
            if name:
                title = " ".join(str(name).split())
                break
        card, current, normal = _abc_prices(tile)
        if not title or current <= 0:
            continue
        img = tile.select_one("img")
        image = (img.get("data-src") or img.get("src")) if img else None
        seen.add(pid)
        items.append(ProductItem(
            id=pid, store_id="abc", store_name=STORE_NAMES["abc"], title=title,
            category=_infer_category(title, category_hint), current_price=current,
            normal_price=normal, card_price=card, list_price=_abc_list_price(tile, current), url=url,
            image_url=image if image and image.startswith("http") else None,
            in_stock="agotado" not in tile.get_text(" ").lower(), timestamp=now, source="direct",
        ))
    return items


def parse_abc_product(html: str, url: str) -> Optional[ProductItem]:
    """Ficha de ABC: div.pdp-wrapper[data-pid] con las mismas clases de precio y el nombre en el h1."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    pid = canonical_product_id("abc", url)
    wrapper = soup.select_one("div.pdp-wrapper[data-pid]")
    if not pid or wrapper is None:
        return None
    card, current, normal = _abc_prices(wrapper)
    h1 = soup.select_one("h1")
    title = " ".join(h1.get_text(" ").split()) if h1 else ""
    if not title or current <= 0:
        return None
    return ProductItem(
        id=pid, store_id="abc", store_name=STORE_NAMES["abc"], title=title,
        category=_infer_category(title, "tecnologia"), current_price=current, normal_price=normal,
        card_price=card, list_price=_abc_list_price(wrapper, current), url=url, in_stock="agotado" not in soup.get_text(" ").lower(),
        timestamp=datetime.now(timezone.utc), source="direct",
    )


def parse_sodimac_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """
    Productos de Sodimac en sus dos formatos:
    - páginas /lista/ (catálogo del grupo Falabella): pageProps.results, con URL y precios eventPrice/normalPrice;
    - búsqueda: pageProps.searchProps.searchData.results, precios INTERNET/NORMAL y sin URL. Su ficha
      /sodimac-cl/product/{id} redirige a la portada, así que se enlaza como búsqueda por SKU
      (/sodimac-cl/search?Ntt={sku}), que devuelve exactamente ese producto.
    """
    data = _extract_next_data(html)
    pp = data.get("props", {}).get("pageProps", {}) or {}
    results = pp.get("results") or ((pp.get("searchProps") or {}).get("searchData") or {}).get("results") or []
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in results:
        title = str(raw.get("displayName") or "").strip()
        pid_raw = str(raw.get("productId") or "").strip()
        sku = str(raw.get("skuId") or pid_raw)
        url = raw.get("url") or (f"{STORE_BASE['sodimac']}/sodimac-cl/search?Ntt={urllib.parse.quote(sku)}" if sku else "")
        pid = canonical_product_id("sodimac", url)
        current, normal, card = _falabella_prices(raw.get("prices"))
        if not title or not pid or current <= 0:
            continue
        media = raw.get("mediaUrls") or []
        items.append(ProductItem(
            id=pid, store_id="sodimac", store_name=STORE_NAMES["sodimac"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=normal,
            card_price=card, url=url, image_url=media[0] if media else None, in_stock=True,
            timestamp=now, source="direct",
        ))
    return items


def parse_sodimac_product(html: str, url: str) -> Optional[ProductItem]:
    """Página de producto /articulo/ de Sodimac (mismo formato productData que Falabella)."""
    item = parse_falabella_product(html, url)
    if item is None:
        return None
    return item.model_copy(update={
        "id": canonical_product_id("sodimac", url) or item.id.replace("falabella-", "sodimac-", 1),
        "store_id": "sodimac",
        "store_name": STORE_NAMES["sodimac"],
    })


def parse_falabella_product(html: str, url: str) -> Optional[ProductItem]:
    """Producto individual (página de detalle) de Falabella."""
    data = _extract_next_data(html)
    pd = data.get("props", {}).get("pageProps", {}).get("productData") or {}
    variants = pd.get("variants") or []
    if not pd or not variants:
        return None
    v = next(
        (cand for cand in variants if cand.get("isPurchaseable", True) and _falabella_prices(cand.get("prices"))[0] > 0),
        variants[0],
    )
    current, normal, card = _falabella_prices(v.get("prices"))
    pid = canonical_product_id("falabella", url) or f"falabella-{str(pd.get('id', '')).lower()}"
    if current <= 0:
        return None
    return ProductItem(
        id=pid, store_id="falabella", store_name=STORE_NAMES["falabella"], title=str(pd.get("name", "")).strip(),
        category=_infer_category(str(pd.get("name", "")), "tecnologia"), current_price=current,
        normal_price=normal, card_price=card, url=url, in_stock=bool(v.get("isPurchaseable", True)),
        timestamp=datetime.now(timezone.utc), source="direct",
    )


def _ripley_product_urls(html: str) -> Dict[str, str]:
    """Mapa id canónico -> URL absoluta, a partir de los enlaces de la página."""
    urls: Dict[str, str] = {}
    for href in re.findall(r'href="(/[^"?#]+)', html):
        pid = canonical_product_id("ripley", href)
        if pid and pid not in urls:
            urls[pid] = STORE_BASE["ripley"] + href
    return urls


def parse_ripley_listing(html: str, category_hint: str = "tecnologia") -> List[ProductItem]:
    """Productos de una página de categoría o búsqueda de Ripley."""
    data = _extract_next_data(html)
    fp = data.get("props", {}).get("pageProps", {}).get("findabilityProps") or {}
    products = (fp.get("data") or {}).get("products") or []
    links = _ripley_product_urls(html)
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in products:
        title = str(raw.get("name") or "").strip()
        pid = ripley_id_from_parent(raw.get("parentProductID"))
        current = _clean_price(raw.get("priceNumber"))
        if not title or not pid or current <= 0:
            continue
        normal = _clean_price(raw.get("masterPriceNumber")) or current
        card = _clean_price(raw.get("ripleyPriceNumber")) or None
        if card is not None and card >= current:
            card = None
        token = pid.split("-", 1)[1]
        url = links.get(pid) or f"{STORE_BASE['ripley']}/{token}{'p' if token.isdigit() else ''}"
        image = raw.get("primaryImage")
        brand = str(raw.get("brand") or "").strip() or None
        seller = str(raw.get("seller") or "").strip() or None
        items.append(ProductItem(
            id=pid, store_id="ripley", store_name=STORE_NAMES["ripley"], title=title,
            category=_infer_category(title, category_hint), current_price=current, normal_price=normal,
            card_price=card, url=url, image_url=("https:" + image) if isinstance(image, str) and image.startswith("//") else image,
            in_stock=bool(raw.get("inStock", True)), brand=brand, seller=seller, timestamp=now, source="direct",
        ))
    return items


def parse_ripley_product(html: str, url: str) -> Optional[ProductItem]:
    """Producto individual (página de detalle) de Ripley."""
    data = _extract_next_data(html)
    product = (((data.get("props", {}).get("pageProps", {}).get("detailProps") or {}).get("data") or {}).get("product")) or {}
    pps = product.get("parentpricestock") or {}
    price = pps.get("price") or {}
    current = _clean_price((price.get("sale") or {}).get("valueNumber"))
    normal = _clean_price((price.get("master") or {}).get("valueNumber")) or current
    card = _clean_price((price.get("ripley") or {}).get("valueNumber")) or None
    if not product or current <= 0:
        return None
    if card is not None and card >= current:
        card = None
    pid = canonical_product_id("ripley", url) or ripley_id_from_parent(product.get("parentProductID"))
    title = str(product.get("name", "")).strip()
    return ProductItem(
        id=pid, store_id="ripley", store_name=STORE_NAMES["ripley"], title=title,
        category=_infer_category(title, "tecnologia"), current_price=current, normal_price=normal,
        card_price=card, url=url, in_stock=bool(pps.get("stock", True)),
        timestamp=datetime.now(timezone.utc), source="direct",
    )


def parse_paris_cnstrc_products(data: Dict[str, Any], category_hint: str = "tecnologia") -> List[ProductItem]:
    """Parsea la respuesta JSON de Constructor.io usada por el catálogo web de Paris.cl."""
    results = ((data or {}).get("response") or {}).get("results") or []
    items: List[ProductItem] = []
    now = datetime.now(timezone.utc)
    for raw in results:
        if not isinstance(raw, dict):
            continue
        d = raw.get("data") or {}
        title = str(raw.get("value") or d.get("title") or "").strip()
        raw_url = str(d.get("url") or "").strip()
        slug = str(d.get("slug") or "").strip().lstrip("/")
        if raw_url:
            url = re.sub(r"^https?://(?:beta\.|www\.)?paris\.cl", STORE_BASE["paris"], raw_url, flags=re.IGNORECASE)
        elif slug:
            url = f"{STORE_BASE['paris']}/{slug}.html" if not slug.endswith(".html") else f"{STORE_BASE['paris']}/{slug}"
        else:
            continue
        pid = canonical_product_id("paris", url) or (f"paris-{str(d.get('id')).lower()}" if d.get("id") else None)
        current = _clean_price(d.get("displayedPrice"))
        if not title or not pid or current <= 0:
            continue
        try:
            disc = float(d.get("discountPercentage") or 0.0)
        except (TypeError, ValueError):
            disc = 0.0
        if 0.0 < disc < 100.0:   # 100 es un dato malo de la tienda (el producto tiene precio)
            normal = float(round(current / (1.0 - disc / 100.0), -1))
        else:
            normal = current
        brand = str(d.get("brand") or "").strip() or None
        sellers = d.get("sellers") or []
        seller = str(sellers[0]).strip() if isinstance(sellers, list) and sellers else None
        image = d.get("image_url")
        items.append(ProductItem(
            id=pid,
            store_id="paris",
            store_name=STORE_NAMES["paris"],
            title=title,
            category=_infer_category(title, category_hint),
            current_price=current,
            normal_price=max(normal, current),
            card_price=None,
            url=url,
            image_url=image,
            in_stock=True,
            brand=brand,
            seller=seller,
            timestamp=now,
            source="direct",
        ))
    return items


LISTING_PARSERS = {
    "falabella": parse_falabella_listing,
    "ripley": parse_ripley_listing,
    "paris": parse_paris_listing,
    "abc": parse_abc_listing,
    "jumbo": parse_jumbo_listing,
    "hp": parse_hp_listing,
    "winpy": parse_winpy_listing,
    "sodimac": parse_sodimac_listing,
}
PRODUCT_PARSERS = {
    "falabella": parse_falabella_product,
    "ripley": parse_ripley_product,
    "paris": parse_paris_product,
    "abc": parse_abc_product,
    "jumbo": parse_jumbo_product,
    "hp": parse_hp_product,
    "winpy": parse_winpy_product,
    "sodimac": parse_sodimac_product,
    "spdigital": parse_spdigital_product,
    "santaisabel": parse_santaisabel_product,
}


_MENU_LINKS = "nav a[href], .navigation a[href], [class*=menu] a[href], li[class*=level] a[href]"
_NOT_A_SECTION_RE = re.compile(r"^/?$|^/(?:customer|checkout|wishlist|catalog|catalogsearch|contact|sales|blog|tiendas)\b", re.I)


def _magento_menu_sections(html: str, base: str, product_paths: set) -> List[str]:
    """Rutas de las secciones del menú de una tienda Magento, sin parámetros. Las de ofertas van primero."""
    from bs4 import BeautifulSoup

    host, found = urllib.parse.urlparse(base).netloc, []
    for link in BeautifulSoup(html, "html.parser").select(_MENU_LINKS):
        url = urllib.parse.urlparse(urllib.parse.urljoin(f"{base}/", link["href"].strip()))
        if url.netloc != host or url.query or url.fragment or _NOT_A_SECTION_RE.search(url.path):
            continue
        if url.path not in product_paths and url.path not in found:
            found.append(url.path)
    # Donde las secciones terminan en .html, el resto son páginas informativas
    found = [p for p in found if p.endswith(".html")] or found
    return sorted(found, key=lambda p: not _SALE_SECTION_RE.search(p))


def _split_price_range(price_range: Tuple[int, int]) -> Optional[List[Tuple[int, int]]]:
    """Parte un tramo de precios en dos, con más detalle en los precios bajos, donde hay más productos."""
    low, high = price_range
    middle = int((max(low, 100) * high) ** 0.5)
    return [(low, middle), (middle + 1, high)] if low < middle < high else None


# Por dónde va cada recorrido: se guarda para retomarlo tras un reinicio. Partiendo siempre de cero, las últimas secciones
# de las tiendas grandes no llegaban a leerse nunca
_PROGRESS_FIELDS = (
    "_catalog_cursor", "_catalog_pages", "_vtex_ranges", "_vtex_range_idx", "_big_discount_cursor", "_paris_sweep_cursor",
    "_own_discount_cursor", "_section_cursor", "_top_cursor", "_magento_cursor", "_magento_page_size", "_plain_sections",
)
_PROGRESS_LISTS = ("_vtex_ranges", "_plain_sections")   # sus valores son listas que el recorrido modifica


def _as_tuples(value: Any) -> Any:
    return tuple(_as_tuples(v) for v in value) if isinstance(value, list) else value


class DirectStoreReader:
    """Consulta directa de Falabella y Ripley con freno automático ante bloqueos."""

    def __init__(self, client: Any = None, backoff: Optional[StoreBackoff] = None, timeout: float = 12.0):
        self.client = client or default_stealth_client
        # Shopify: cliente simple e identificado (con un cliente inyectado, p. ej. en pruebas, se usa ese)
        self.shopify_client = client if client is not None else _shopify_session()
        self.backoff = backoff or StoreBackoff()
        self.timeout = timeout
        self._catalog_cursor: Dict[str, int] = {}
        self._catalog_pages: Dict[str, int] = {}
        self._vtex_ranges: Dict[str, List[Optional[tuple]]] = {}   # tramos de precio del recorrido
        self._vtex_range_idx: Dict[str, int] = {}
        self._catalog_failed: Dict[str, tuple] = {}   # página del recorrido que falló la última vez
        self._vtex_hot_cursor: Dict[str, int] = {}
        self._vtex_far_cursor: Dict[str, int] = {}     # turnos que siguen más allá de VTEX_HOT_MAX_OFFSET
        self._magento_hot_cursor: Dict[str, int] = {}
        self._big_hot_cursor: Dict[str, tuple] = {}
        self._cheapest_cursor: Dict[str, int] = {}
        self._top_cursor: Dict[str, tuple] = {}
        self._big_discount_cursor: Dict[str, tuple] = {}
        self._paris_answered = False    # la última consulta de listados respondió (aunque viniera vacía)
        # Avisa cada vuelta completa a un tramo de descuento: lo que aparezca después estrenó esa rebaja
        self.lap_listener: Optional[Callable[[str, str], None]] = None
        self._paris_sweep_cursor: Dict[str, tuple] = {}
        self._own_discount_cursor: Dict[str, tuple] = {}
        self._section_cursor: Dict[str, tuple] = {}
        self._recheck_queue: Dict[str, List[str]] = {}   # fichas por releer en el carril rápido
        self._hot_turn: Dict[str, int] = {}
        self._category_cursor: Dict[tuple, int] = {}
        self._category_prev_ids: Dict[tuple, set] = {}
        self._magento_cursor: Dict[str, tuple] = {}
        self._plain_sections: Dict[str, List[str]] = {}   # secciones del menú de las tiendas sin paginación
        self._plain_sections_until: Dict[str, float] = {}
        self._magento_page_size: Dict[str, int] = {}   # productos por página que entrega cada tienda
        self._html_hot_cursor: Dict[str, int] = {}
        self._html_seen: Dict[str, set] = {}   # IDs ya vistos de la sección en curso (detecta su final)
        self._empty_page: Dict[str, bool] = {}         # la última página pedida respondió sin productos
        self._santaisabel_seen: set = set()       # IDs de la sección en curso (detecta la última página)
        self._shopify_lock = threading.Lock()
        self.shopify_stores: Optional[List[str]] = None   # None = todas; lo fija el lector continuo
        self._shopify_turn = 0                 # índice de la tienda Shopify a la que le toca
        self._shopify_rejected: set = set()    # tiendas que rechazaron desde la última respuesta buena
        self._shopify_next_at = 0.0            # instante (monotónico) de la próxima petición Shopify
        self._shopify_hot_turn = 0             # siguiente tienda del carril rápido Shopify
        self._shopify_hot_next = False         # alterna turnos de carril rápido y de recorrido
        self._shopify_sale: Dict[str, Optional[str]] = {}   # colección de ofertas (None = no tiene)
        self.clock: Callable[[], float] = time.monotonic

    # --- Avance de los recorridos ----------------------------------------------
    def export_progress(self) -> str:
        """Por dónde va cada recorrido, para retomarlo con `restore_progress` después de un reinicio."""
        return json.dumps({name: dict(getattr(self, name)) for name in _PROGRESS_FIELDS})

    def restore_progress(self, raw: str) -> None:
        for name, saved in json.loads(raw).items():
            if name not in _PROGRESS_FIELDS:
                continue
            for key, value in saved.items():
                value = _as_tuples(value)
                getattr(self, name)[key] = list(value) if name in _PROGRESS_LISTS else value

    # --- PC Factory (API JSON) -------------------------------------------------
    def _pcfactory_query(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Consulta la API de PC Factory con el mismo freno automático que las páginas HTML."""
        if self.backoff.is_paused("pcfactory"):
            return None
        try:
            resp = self.client.get(PCFACTORY_API, params=params, headers=PCFACTORY_HEADERS, timeout=self.timeout)
        except Exception as exc:
            logger.debug("Error de red en la API de PC Factory: %s", exc)
            return None
        status = getattr(resp, "status_code", 0)
        if status in (403, 429) or status >= 500:
            self.backoff.record_block("pcfactory", f"HTTP {status}")
            return None
        if status != 200:
            return None
        try:
            content = resp.json().get("content") or {}
        except Exception:
            self.backoff.record_block("pcfactory", "respuesta no es JSON")
            return None
        self.backoff.record_success("pcfactory")
        return content

    def _pcfactory_items(self, content: Optional[Dict[str, Any]]) -> List[ProductItem]:
        from glitchhunter_ai.scrapers.pcfactory import PCFactoryScraper

        if not content:
            return []
        return PCFactoryScraper().parse_pcfactory_json(content.get("items") or [])

    # --- SP Digital (listados HTML por sección) ---------------------------------
    def _spdigital_catalog_slice(self) -> List[ProductItem]:
        """Las siguientes páginas de las secciones de SP Digital (cursor: sección y página)."""
        items: List[ProductItem] = []
        section_idx, page = self._magento_cursor.get("spdigital", (0, 1))
        for _ in range(SPDIGITAL_PAGES_PER_CYCLE):
            path = SPDIGITAL_SECTIONS[section_idx % len(SPDIGITAL_SECTIONS)]
            html = self._get_html("spdigital", f"{STORE_BASE['spdigital']}{path}{f'{page}/' if page > 1 else ''}")
            if html is None:
                break
            try:
                page_items, last_page = parse_spdigital_listing(html)
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block("spdigital", f"formato inesperado: {exc}")
                break
            self.backoff.record_success("spdigital")
            items.extend(page_items)
            if not page_items or page >= last_page:
                section_idx, page = (section_idx + 1) % len(SPDIGITAL_SECTIONS), 1   # siguiente sección
            else:
                page += 1
        self._magento_cursor["spdigital"] = (section_idx, page)
        return items

    # --- Santa Isabel (flujo RSC como Jumbo, por secciones) ----------------------
    def _santaisabel_catalog_slice(self, lane: str = "both") -> List[ProductItem]:
        """Las siguientes páginas de las secciones de Santa Isabel (cursor: sección, página e IDs vistos)."""
        items: List[ProductItem] = []
        section_idx, page = self._magento_cursor.get("santaisabel", (0, 1))
        if lane == "hot" or (lane == "both" and (section_idx % len(SANTAISABEL_SECTIONS), page) != (0, 1)):
            # Carril rápido: /ofertas se relee en cada ciclo
            html = self._get_html("santaisabel", f"{STORE_BASE['santaisabel']}{SANTAISABEL_SECTIONS[0]}")
            if html is None:
                return items
            try:
                items.extend(parse_santaisabel_listing(html))
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block("santaisabel", f"formato inesperado: {exc}")
                return items
            if lane == "hot":
                self.backoff.record_success("santaisabel")
                return items
        for _ in range(SANTAISABEL_PAGES_PER_CYCLE):
            path = SANTAISABEL_SECTIONS[section_idx % len(SANTAISABEL_SECTIONS)]
            html = self._get_html("santaisabel", f"{STORE_BASE['santaisabel']}{path}" + (f"?page={page}" if page > 1 else ""))
            if html is None:
                break
            try:
                page_items = parse_santaisabel_listing(html)
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block("santaisabel", f"formato inesperado: {exc}")
                break
            self.backoff.record_success("santaisabel")
            seen = self._santaisabel_seen if page > 1 else set()
            new = [i for i in page_items if i.id not in seen]
            items.extend(new)
            self._santaisabel_seen = seen | {i.id for i in page_items}
            if not new or page >= SANTAISABEL_MAX_PAGES:
                section_idx, page = (section_idx + 1) % len(SANTAISABEL_SECTIONS), 1   # siguiente sección
            else:
                page += 1
        self._magento_cursor["santaisabel"] = (section_idx, page)
        return items

    # --- Tiendas Magento 2 (listados HTML) --------------------------------------
    def _magento_catalog_slice(self, store_id: str, lane: str = "both") -> List[ProductItem]:
        """Las siguientes páginas de las secciones de la tienda (cursor: sección y página)."""
        sections = MAGENTO_STORES[store_id][3]
        items: List[ProductItem] = []
        if lane == "hot" and not magento_has_sale_section(store_id):
            return items
        section_idx, page = self._magento_cursor.get(store_id, (0, 1))
        if store_id in MAGENTO_PLAIN_URL_STORES:
            if lane == "hot":
                return self._magento_plain_section(store_id, 0, advance=False)
            for _ in range(MAGENTO_PAGES_PER_CYCLE):
                items.extend(self._magento_plain_section(
                    store_id, self._magento_cursor.get(store_id, (0, 1))[0], advance=True))
            return list({p.id: p for p in items}.values())
        if lane == "hot":
            return self._magento_hot(store_id)
        if lane == "both" and (section_idx % len(sections), page) != (0, 1):
            # La primera sección (ofertas/sale en la mayoría) se relee en cada ciclo
            html = self._get_html(store_id, self._magento_url(store_id, sections[0], 1))
            if html is None:
                return items
            try:
                items.extend(parse_magento_listing(store_id, html)[0])
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block(store_id, f"formato inesperado: {exc}")
                return items
        for _ in range(MAGENTO_PAGES_PER_CYCLE):
            path = sections[section_idx % len(sections)]
            url = self._magento_url(store_id, path, page)
            # Una sección de ofertas puede quedar vacía al terminar la campaña: se pasa a la siguiente
            may_be_empty = page > 1 or bool(_SALE_SECTION_RE.search(path))
            # Pasado el final de una sección la tienda responde una página sin productos: eso es el fin
            # de la sección, no un bloqueo (la primera página vacía sí, salvo en ofertas).
            html = self._get_html(store_id, url, allow_empty=may_be_empty)
            if html is None:
                # Solo una página realmente vacía cierra la sección; un error de red conserva la posición
                if may_be_empty and self._empty_page.get(store_id):
                    section_idx, page = (section_idx + 1) % len(sections), 1
                    continue
                break
            try:
                page_items, total = parse_magento_listing(store_id, html)
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block(store_id, f"formato inesperado: {exc}")
                break
            self.backoff.record_success(store_id)
            items.extend(page_items)
            # Muchas tiendas ignoran product_list_limit y traen 40 o 32 por página: se usa el tamaño real
            per_page = max(len(page_items), self._magento_page_size.get(store_id, 0))
            if page_items:
                self._magento_page_size[store_id] = per_page
            last_page = (not page_items or (total and page * per_page >= total)
                         or (not total and len(page_items) < per_page))
            if last_page:
                section_idx, page = (section_idx + 1) % len(sections), 1   # siguiente sección
            else:
                page += 1
        self._magento_cursor[store_id] = (section_idx, page)
        return items

    @staticmethod
    def _magento_url(store_id: str, path: str, page: int) -> str:
        """Dirección de una página del listado, solo con los parámetros que permite el robots.txt de la tienda."""
        base = MAGENTO_STORES[store_id][1]
        if store_id in MAGENTO_PLAIN_URL_STORES:
            return f"{base}{path}"
        if store_id in MAGENTO_NO_LIMIT_STORES:
            return f"{base}{path}?p={page}" if page > 1 else f"{base}{path}"
        return f"{base}{path}?product_list_limit={MAGENTO_PAGE_SIZE}&p={page}"

    def _magento_hot(self, store_id: str) -> List[ProductItem]:
        """Carril rápido: una página de la sección de ofertas por turno, rotando las primeras."""
        page = self._magento_hot_cursor.get(store_id, 1)
        # Sin productos no es un bloqueo: la campaña pudo terminar o la sección tiene menos páginas
        html = self._get_html(store_id, self._magento_url(store_id, MAGENTO_STORES[store_id][3][0], page), allow_empty=True)
        items: List[ProductItem] = []
        if html is not None:
            try:
                items, total = parse_magento_listing(store_id, html)
                self.backoff.record_success(store_id)
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block(store_id, f"formato inesperado: {exc}")
        elif not self._empty_page.get(store_id):
            return items   # error de red o pausa: se reintenta la misma página
        more = items and page < MAGENTO_HOT_MAX_PAGES and not (total and page * len(items) >= total)
        self._magento_hot_cursor[store_id] = page + 1 if more else 1
        return items

    def _magento_plain_section(self, store_id: str, section_idx: int, advance: bool) -> List[ProductItem]:
        """
        Primera página de una sección, sin parámetros en la dirección (ver MAGENTO_PLAIN_URL_STORES). Como no se puede
        pasar de página, el recorrido usa todas las secciones del menú de la tienda: cada una muestra otros productos.
        """
        _, base, _, configured = MAGENTO_STORES[store_id]
        sections = self._plain_sections.get(store_id) or list(configured)
        path = sections[section_idx % len(sections)]
        own = path in configured
        html = self._get_html(store_id, f"{base}{path}", allow_empty=not own or bool(_SALE_SECTION_RE.search(path)))
        items: List[ProductItem] = []
        if html is not None:
            try:
                items = parse_magento_listing(store_id, html)[0]
                self.backoff.record_success(store_id)
            except (BlockedError, ValueError, KeyError) as exc:
                if own:
                    self.backoff.record_block(store_id, f"formato inesperado: {exc}")
                    return []
            if own and self.clock() >= self._plain_sections_until.get(store_id, 0.0):
                found = _magento_menu_sections(html, base, {urllib.parse.urlparse(p.url).path for p in items})
                self._plain_sections[store_id] = list(dict.fromkeys([*configured, *found]))
                self._plain_sections_until[store_id] = self.clock() + 86400.0
                sections = self._plain_sections[store_id]
        elif self.backoff.is_paused(store_id) or (own and not self._empty_page.get(store_id)):
            return []   # sin respuesta: el recorrido sigue desde esta misma sección
        if advance:
            nxt = section_idx % len(sections) + 1
            if not own and not items:   # del menú, pero sin productos (una página informativa): no se vuelve a leer
                sections.remove(path)
                nxt -= 1
            self._magento_cursor[store_id] = (nxt % len(sections), 1)
        return items

    # --- Tiendas leídas desde sus listados web (html_stores.py) ------------------
    def _html_soup(self, store_id: str, url: str) -> Optional[Any]:
        """Página ya interpretada, o None. Una página sin productos no pausa la tienda: puede ser el final."""
        from bs4 import BeautifulSoup

        self._empty_page[store_id] = False
        if self.backoff.is_paused(store_id):
            return None
        try:
            resp = self.client.get(url, timeout=max(self.timeout, 20.0))
        except Exception as exc:
            logger.debug("Error de red en lectura directa de %s: %s", store_id, exc)
            return None
        status = getattr(resp, "status_code", 0)
        html = resp.text or ""
        if status in (403, 429):
            self.backoff.record_block(store_id, f"HTTP {status}")
            return None
        if status == 404:
            self._empty_page[store_id] = True   # Easy responde 404 pasada la última página
            return None
        if status != 200:
            return None
        return BeautifulSoup(html, "html.parser")

    def _html_items(self, store_id: str, rows: List[Dict[str, Any]]) -> List[ProductItem]:
        store = HTML_STORES[store_id]
        items: Dict[str, ProductItem] = {}
        now = datetime.now(timezone.utc)
        for row in rows:
            url = urllib.parse.urljoin(store.base, row["url"] or "").split("?")[0]
            pid = canonical_product_id(store_id, url)
            current = row["current"]
            if not pid or pid in items or not row["title"] or current <= 0:
                continue
            card = row["card"] if 0 < row["card"] < current else None
            image = urllib.parse.urljoin(store.base, row["image"]) if row["image"] else None
            items[pid] = ProductItem(
                id=pid, store_id=store_id, store_name=store.name, title=row["title"],
                category=_infer_category(row["title"], store.category), current_price=current,
                normal_price=max(row["normal"], current), card_price=card, url=url, image_url=image,
                in_stock=row["in_stock"], timestamp=now, source="direct",
            )
        return list(items.values())

    def _html_page(self, store_id: str, section: str, page: int) -> Optional[List[ProductItem]]:
        """Productos de una página del listado; [] si ya no hay más y None si la tienda no respondió."""
        store = HTML_STORES[store_id]
        soup = self._html_soup(store_id, store.page_url(section, page))
        if soup is None:
            return [] if self._empty_page.get(store_id) else None
        items = self._html_items(store_id, store.listing(soup))
        if items:
            self.backoff.record_success(store_id)
        elif page == 1:
            # La primera página de una sección siempre trae productos: es una verificación o cambió el formato
            text = str(soup)[:20000].lower()
            challenged = any(m in text for m in _BOT_CHALLENGE_MARKERS)
            self.backoff.record_block(store_id, "verificación anti-bot" if challenged else "página sin productos")
            return None
        return items

    def _html_hot(self, store_id: str) -> List[ProductItem]:
        """Sección de ofertas: una página por lectura, rotando las primeras HTML_HOT_MAX_PAGES."""
        section = HTML_STORES[store_id].offers
        if not section:
            return []
        page = self._html_hot_cursor.get(store_id, 1)
        items = self._html_page(store_id, section, page)
        if items is None:
            return []
        self._html_hot_cursor[store_id] = page + 1 if items and page < HTML_HOT_MAX_PAGES else 1
        return items

    def _html_catalog_slice(self, store_id: str) -> List[ProductItem]:
        """Siguientes páginas del recorrido de las secciones (cursor: sección y página)."""
        sections = HTML_STORES[store_id].sections
        section_idx, page = self._magento_cursor.get(store_id, (0, 1))
        collected: List[ProductItem] = []
        for _ in range(HTML_BIG_CATALOGS.get(store_id, HTML_PAGES_PER_CYCLE)):
            items = self._html_page(store_id, sections[section_idx % len(sections)], page)
            if items is None:
                break
            # Pasado el final, algunas tiendas repiten la última página o dejan solo los recomendados
            seen = self._html_seen.setdefault(store_id, set()) if page > 1 else set()
            fresh = [p for p in items if p.id not in seen]
            collected.extend(fresh)
            if len(fresh) < HTML_MIN_NEW_PER_PAGE or page >= HTML_MAX_PAGES:
                section_idx, page = (section_idx + 1) % len(sections), 1
                self._html_seen[store_id] = set()
            else:
                self._html_seen[store_id] = seen | {p.id for p in fresh}
                page += 1
        self._magento_cursor[store_id] = (section_idx, page)
        return collected

    # --- Tiendas Shopify (/products.json) ---------------------------------------
    def start_shopify_at(self, turn: int) -> None:
        """Fija desde qué tienda parte la rotación."""
        with self._shopify_lock:
            self._shopify_turn = self._shopify_hot_turn = turn

    def _shopify_get(self, store_id: str, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        """GET a una tienda Shopify con la pausa compartida de Shopify. Retorna el JSON o None."""
        if self.backoff.is_paused(SHOPIFY_BACKOFF_KEY) or self.backoff.is_paused(store_id):
            return None
        try:
            resp = self.shopify_client.get(f"{SHOPIFY_STORES[store_id][1]}{path}", params=params or {}, timeout=self.timeout)
        except Exception as exc:
            logger.debug("Error de red en Shopify (%s): %s", store_id, exc)
            return None
        status = getattr(resp, "status_code", 0)
        if status == 429:   # límite por conexión: vale para todas las tiendas Shopify
            self.backoff.record_block(SHOPIFY_BACKOFF_KEY, f"HTTP {status} en {store_id}")
            return None
        if status == 403:
            self._shopify_reject(store_id, f"HTTP {status}")
            return None
        if status >= 500:
            self.backoff.record_block(store_id, f"HTTP {status}")
            return None
        if status != 200:
            return None
        try:
            data = resp.json()
        except Exception:
            self._shopify_reject(store_id, "respuesta no es JSON")
            return None
        self._shopify_rejected.clear()
        self.backoff.record_success(SHOPIFY_BACKOFF_KEY)
        self.backoff.record_success(store_id)
        return data

    def _shopify_reject(self, store_id: str, reason: str) -> None:
        """Pausa solo a la tienda que rechaza; a todas si varias distintas rechazan seguidas."""
        self.backoff.record_block(store_id, reason)
        self._shopify_rejected.add(store_id)
        if len(self._shopify_rejected) >= SHOPIFY_REJECTIONS_TO_PAUSE_ALL:
            self.backoff.record_block(SHOPIFY_BACKOFF_KEY, f"{len(self._shopify_rejected)} tiendas rechazaron seguidas")

    def _shopify_catalog_slice(self, store_id: str) -> List[ProductItem]:
        """Una página de 250 productos, solo si es el turno de esta tienda y pasó el espaciado."""
        order = list(SHOPIFY_STORES) if self.shopify_stores is None else list(self.shopify_stores)
        if not order:
            return []
        with self._shopify_lock:
            now = self.clock()
            if order[self._shopify_turn % len(order)] != store_id or now < self._shopify_next_at:
                return []
            self._shopify_turn += 1
            self._shopify_next_at = now + SHOPIFY_SPACING_SECONDS
        page = self._catalog_cursor.get(store_id, 1)
        data = self._shopify_get(store_id, "/products.json", {"limit": SHOPIFY_PAGE_SIZE, "page": page})
        if data is None:
            return []
        try:
            items = parse_shopify_products(store_id, (data or {}).get("products"))
        except BlockedError as exc:
            self.backoff.record_block(store_id, f"formato inesperado: {exc}")
            return []
        full_page = len((data or {}).get("products") or []) >= SHOPIFY_PAGE_SIZE
        self._catalog_cursor[store_id] = page + 1 if full_page else 1
        return items

    def _shopify_discover_sale(self, store_id: str) -> None:
        """Busca (una vez) la colección pública de ofertas de la tienda en /collections.json."""
        data = self._shopify_get(store_id, "/collections.json", {"limit": 250})
        if data is None:
            return   # sin respuesta: se reintenta en otra vuelta
        self._shopify_sale[store_id] = pick_shopify_sale_collection((data or {}).get("collections") or [])
        logger.info("🛍️ [Shopify] %s: colección de ofertas %s.", STORE_NAMES.get(store_id, store_id),
                    self._shopify_sale[store_id] or "no encontrada (solo recorrido)")

    def _shopify_hot(self, store_id: str) -> List[ProductItem]:
        handle = self._shopify_sale.get(store_id)
        if not handle:
            return []
        data = self._shopify_get(store_id, f"/collections/{urllib.parse.quote(handle)}/products.json",
                                 {"limit": SHOPIFY_PAGE_SIZE})
        try:
            return parse_shopify_products(store_id, (data or {}).get("products")) if data else []
        except BlockedError as exc:
            self.backoff.record_block(store_id, f"formato inesperado: {exc}")
            return []

    def fetch_shopify_next(self) -> Optional[tuple]:
        """
        Una petición Shopify si pasó el espaciado global: (tienda, carril, productos), o None si aún no toca.
        Los turnos se alternan entre el carril rápido (la colección de ofertas de la siguiente tienda que
        la tenga) y el recorrido del catálogo completo, así que el ritmo total de peticiones no cambia.
        """
        order = list(SHOPIFY_STORES) if self.shopify_stores is None else list(self.shopify_stores)
        if not order:
            return None
        with self._shopify_lock:
            now = self.clock()
            if now < self._shopify_next_at or self.backoff.is_paused(SHOPIFY_BACKOFF_KEY):
                return None
            self._shopify_next_at = now + SHOPIFY_SPACING_SECONDS
            self._shopify_hot_next = not self._shopify_hot_next
            hot_store = None
            if self._shopify_hot_next:
                for _ in range(len(order)):
                    cand = order[self._shopify_hot_turn % len(order)]
                    self._shopify_hot_turn += 1
                    # desconocida o con colección, y sin pausa propia
                    if self._shopify_sale.get(cand, "?") is not None and not self.backoff.is_paused(cand):
                        hot_store = cand
                        break
            if hot_store is None:
                for _ in range(len(order)):   # una tienda en pausa no gasta el turno
                    deep_store = order[self._shopify_turn % len(order)]
                    self._shopify_turn += 1
                    if not self.backoff.is_paused(deep_store):
                        break
        if hot_store is not None:
            if hot_store not in self._shopify_sale:
                self._shopify_discover_sale(hot_store)
                return hot_store, "hot", []
            return hot_store, "hot", self._shopify_hot(hot_store)
        page = self._catalog_cursor.get(deep_store, 1)
        data = self._shopify_get(deep_store, "/products.json", {"limit": SHOPIFY_PAGE_SIZE, "page": page})
        if data is None:
            return deep_store, "deep", []
        try:
            items = parse_shopify_products(deep_store, (data or {}).get("products"))
        except BlockedError as exc:
            self.backoff.record_block(deep_store, f"formato inesperado: {exc}")
            return deep_store, "deep", []
        full_page = len((data or {}).get("products") or []) >= SHOPIFY_PAGE_SIZE
        self._catalog_cursor[deep_store] = page + 1 if full_page else 1
        return deep_store, "deep", items

    # --- Tiendas VTEX (API pública de catálogo) --------------------------------
    def _vtex_query(self, store_id: str, path: str = "", params: Optional[Dict[str, Any]] = None) -> Optional[tuple]:
        """(productos, total) de la API de catálogo VTEX, con el mismo freno automático que las páginas."""
        if self.backoff.is_paused(store_id):
            return None
        url = f"{VTEX_STORES[store_id][1]}/api/catalog_system/pub/products/search{path}"
        params = params or {}
        if "fq" in params:   # VTEX rechaza los espacios escritos como "+"
            url, params = f"{url}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}", {}
        try:
            resp = self.client.get(url, params=params, timeout=self.timeout)
        except Exception as exc:
            logger.debug("Error de red en la API VTEX de %s: %s", store_id, exc)
            return None
        status = getattr(resp, "status_code", 0)
        if status in (403, 429) or status >= 500:
            self.backoff.record_block(store_id, f"HTTP {status}")
            return None
        if status not in (200, 206):   # 206: respuesta paginada
            return None
        try:
            items = parse_vtex_products(store_id, resp.json())
        except Exception:
            self.backoff.record_block(store_id, "respuesta no es JSON de catálogo")
            return None
        self.backoff.record_success(store_id)
        resources = str((getattr(resp, "headers", None) or {}).get("resources") or "")
        total = int(resources.rsplit("/", 1)[-1]) if resources.rsplit("/", 1)[-1].isdigit() else None
        return items, total

    @staticmethod
    def _mostly_big_discounts(items: List[ProductItem]) -> bool:
        return bool(items) and 2 * sum(p.discount_percentage >= VTEX_DEEP_DISCOUNT for p in items) >= len(items)

    def _vtex_far_slice(self, store_id: str) -> List[ProductItem]:
        """Mayores descuentos más allá de los primeros VTEX_HOT_MAX_OFFSET, mientras abunden los de 40% o más."""
        offset = self._vtex_far_cursor.get(store_id, VTEX_HOT_MAX_OFFSET)
        result = self._vtex_query(
            store_id, params={"_from": offset, "_to": offset + VTEX_PAGE_SIZE - 1, "O": VTEX_HOT_ORDER},
        )
        if result is None:
            return []
        items, total = result
        offset += VTEX_PAGE_SIZE
        if not self._mostly_big_discounts(items) or offset >= min(total or 0, VTEX_MAX_OFFSET):
            offset = VTEX_HOT_MAX_OFFSET   # vuelve a empezar
        self._vtex_far_cursor[store_id] = offset
        return items

    def _vtex_catalog_slice(self, store_id: str, pages: int, lane: str = "both") -> List[ProductItem]:
        items: List[ProductItem] = []
        if lane == "hot" and store_id in self._vtex_far_cursor:
            turn = self._hot_turn.get(store_id, 0)
            self._hot_turn[store_id] = turn + 1
            if turn % 2 == 0:
                return self._vtex_far_slice(store_id)
        if lane in ("both", "hot"):
            hot_offset = self._vtex_hot_cursor.get(store_id, 0) if lane == "hot" else 0
            hot = self._vtex_query(
                store_id,
                params={"_from": hot_offset, "_to": hot_offset + VTEX_PAGE_SIZE - 1, "O": VTEX_HOT_ORDER},
            )
            if hot is None:
                return items   # tienda en pausa o sin respuesta: no se sigue con el recorrido
            hot_items, hot_total = hot
            items.extend(hot_items)
            if lane == "hot":
                next_hot = hot_offset + VTEX_PAGE_SIZE
                limit_hot = min(hot_total or 0, VTEX_HOT_MAX_OFFSET)
                if len(hot_items) >= VTEX_PAGE_SIZE and next_hot < limit_hot:
                    self._vtex_hot_cursor[store_id] = next_hot
                else:
                    self._vtex_hot_cursor[store_id] = 0
                    # Si la última de estas páginas aún trae descuentos grandes, hay más detrás
                    if next_hot >= VTEX_HOT_MAX_OFFSET and self._mostly_big_discounts(hot_items):
                        self._vtex_far_cursor.setdefault(store_id, VTEX_HOT_MAX_OFFSET)
                    else:
                        self._vtex_far_cursor.pop(store_id, None)
                return items
        offset = self._catalog_cursor.get(store_id, 0)
        ranges = self._vtex_ranges.setdefault(store_id, [None])   # None: el catálogo completo, sin partir
        idx = self._vtex_range_idx.get(store_id, 0) % len(ranges)
        for _ in range(max(1, pages)):
            price_range = ranges[idx]
            params = {"_from": offset, "_to": offset + VTEX_PAGE_SIZE - 1, "O": "OrderByReleaseDateDESC"}
            if price_range:
                params["fq"] = "P:[%d TO %d]" % price_range
            result = self._vtex_query(store_id, params=params)
            if result is None:
                # Si la misma página falla dos veces se salta: si no, el recorrido se queda ahí para siempre
                failed = self._catalog_failed.pop(store_id, None) == (idx, offset)
                if failed:
                    offset += VTEX_PAGE_SIZE
                else:
                    self._catalog_failed[store_id] = (idx, offset)
                break
            self._catalog_failed.pop(store_id, None)
            page_items, total = result
            items.extend(page_items)
            if offset == 0 and (total or 0) > VTEX_MAX_OFFSET:
                halves = _split_price_range(price_range or VTEX_PRICE_RANGE)
                if halves:
                    ranges[idx:idx + 1] = halves
                    continue
            offset += VTEX_PAGE_SIZE
            limit = min(total or 0, VTEX_MAX_OFFSET)
            if not page_items or offset >= limit:
                offset = 0
                idx = (idx + 1) % len(ranges)
                if idx == 0:
                    break
        self._catalog_cursor[store_id] = offset
        self._vtex_range_idx[store_id] = idx
        return items

    @staticmethod
    def _paginated_listing_url(store_id: str, base_url: str, page: int) -> str:
        """Agrega el parámetro de paginación nativo de la tienda para la página `page`."""
        if page <= 1:
            return base_url
        sep = "&" if "?" in base_url else "?"
        if store_id == "abc":
            return f"{base_url}{sep}start={(page - 1) * 48}"
        return f"{base_url}{sep}page={page}"

    def _use_paris_cnstrc(self) -> bool:
        return self.client is default_stealth_client and "_listing" not in self.__dict__

    def _paris_cnstrc_query(
        self,
        group_id: str,
        category_hint: str,
        page: int = 1,
        sort_by: str = "best-discount",
        only_1p: bool = False,
        sort_order: str = "descending",
        discount_band: Optional[Tuple[str, str]] = None,
    ) -> List[ProductItem]:
        """Consulta el backend Constructor.io de Paris (100 productos en stock por página)."""
        if self.backoff.is_paused("paris"):
            return []
        params: List[Tuple[str, Any]] = [
            ("key", PARIS_CNSTRC_KEY),
            ("num_results_per_page", 100),
            ("page", max(1, int(page))),
            ("sort_by", sort_by),
            ("sort_order", sort_order),
        ]
        for comuna in PARIS_CNSTRC_STOCK_COMUNAS:
            params.append(("filters[stockLevelForServiceableComunas]", comuna))
        if only_1p:
            params.append(("filters[sellers]", "Paris"))
        if discount_band:
            params.append(("filters[discountPercentage]", '"%s"-"%s"' % discount_band))
        qs = urllib.parse.urlencode(params)
        url = f"{PARIS_CNSTRC_BASE}/{urllib.parse.quote(group_id)}?{qs}"
        try:
            resp = self.client.get(url, timeout=self.timeout)
        except Exception as exc:
            logger.debug("Error de red en Constructor.io de Paris (%s): %s", group_id, exc)
            return []
        status = getattr(resp, "status_code", 0)
        if status in (403, 429):
            self.backoff.record_block("paris", f"HTTP {status}")
            return []
        if status >= 500:
            logger.debug("Error temporal HTTP %s en Constructor.io de Paris (%s).", status, group_id)
            return []
        if status != 200:
            return []
        try:
            items = parse_paris_cnstrc_products(resp.json(), category_hint)
        except Exception as exc:
            logger.debug("Respuesta no JSON en Constructor.io de Paris (%s): %s", group_id, exc)
            return []
        self._paris_answered = True
        if items:
            self.backoff.record_success("paris")
        return items

    def _big_store_hot_slice(self, store_id: str) -> List[ProductItem]:
        """Carril rápido para grandes tiendas: rota secciones filtradas/ordenadas por descuento y sus páginas."""
        if store_id == "paris" and self._use_paris_cnstrc():
            sec_idx, page = self._big_hot_cursor.get("paris", (0, 1))
            sec_idx = sec_idx % len(PARIS_CNSTRC_HOT_GROUPS)
            cat_hint, group_id, only_1p = PARIS_CNSTRC_HOT_GROUPS[sec_idx]
            items = self._paris_cnstrc_query(
                group_id, cat_hint, page=page, sort_by="best-discount", only_1p=only_1p,
            )
            if items and page < BIG_HOT_MAX_PAGES:
                self._big_hot_cursor["paris"] = (sec_idx, page + 1)
            else:
                self._big_hot_cursor["paris"] = ((sec_idx + 1) % len(PARIS_CNSTRC_HOT_GROUPS), 1)
            return items
        sections = BIG_STORE_HOT_SECTIONS.get(store_id) or ()
        if not sections:
            return []
        sec_idx, page = self._big_hot_cursor.get(store_id, (0, 1))
        sec_idx = sec_idx % len(sections)
        cat_hint, path = sections[sec_idx]
        base_url = STORE_BASE[store_id] + path
        max_pages = 1 if store_id == "paris" else BIG_HOT_MAX_PAGES
        url = self._paginated_listing_url(store_id, base_url, page)
        items = self._listing(store_id, url, cat_hint, tolerant=True)
        if items and page < max_pages:
            self._big_hot_cursor[store_id] = (sec_idx, page + 1)
        else:
            self._big_hot_cursor[store_id] = ((sec_idx + 1) % len(sections), 1)
        return items

    def _cheapest_first_slice(self, store_id: str) -> List[ProductItem]:
        """Primera página, de menor a mayor precio, de la siguiente categoría cara de la tienda."""
        sections = CHEAPEST_FIRST_SECTIONS.get(store_id) or ()
        if not sections or self.backoff.is_paused(store_id):
            return []
        idx = self._cheapest_cursor.get(store_id, 0) % len(sections)
        self._cheapest_cursor[store_id] = idx + 1
        cat_hint, target = sections[idx]
        if store_id == "paris":
            if not self._use_paris_cnstrc():
                return []
            return self._paris_cnstrc_query(target, cat_hint, sort_by="price", sort_order="ascending", only_1p=True)
        return self._listing(store_id, STORE_BASE[store_id] + target, cat_hint, tolerant=True)

    def _next_section_page(
        self, store_id: str, sections: tuple, cursor: Dict[str, tuple], full_page: int = LISTING_FULL_PAGE,
    ) -> List[ProductItem]:
        """
        Siguiente página de una lista de secciones (categoría, ruta, páginas), recordando por dónde va.
        Con menos de `full_page` productos, la sección termina ahí.
        """
        idx, page = cursor.get(store_id, (0, 1))
        cat_hint, path, max_pages = sections[idx % len(sections)]
        url = self._paginated_listing_url(store_id, STORE_BASE[store_id] + path, page)
        items = self._listing(store_id, url, cat_hint, tolerant=True)
        if not items and self.backoff.is_paused(store_id):
            return []   # sigue en la misma página cuando la tienda vuelva a responder
        if len(items) >= full_page and page < max_pages:
            cursor[store_id] = (idx, page + 1)
        else:
            cursor[store_id] = ((idx + 1) % len(sections), 1)
        return items

    def _section_catalog_slice(self, store_id: str) -> List[ProductItem]:
        """Siguientes páginas del recorrido de todas las secciones de la tienda."""
        items: Dict[str, ProductItem] = {}
        for _ in range(SECTION_PAGES_PER_CYCLE):
            if self.backoff.is_paused(store_id):
                break
            for item in self._next_section_page(
                store_id, SECTION_CATALOGS[store_id], self._section_cursor, full_page=1,
            ):
                items.setdefault(item.id, item)
        return list(items.values())

    def _top_discount_slice(self, store_id: str) -> List[ProductItem]:
        """Siguiente página de los mayores descuentos por departamento de la tienda."""
        return self._next_section_page(store_id, TOP_DISCOUNT_SECTIONS[store_id], self._top_cursor)

    def _big_discount_slice(self, store_id: str) -> List[ProductItem]:
        """Siguiente página de todo lo que la tienda anuncia con gran descuento, en cualquier departamento."""
        if self.backoff.is_paused(store_id):
            return []
        if store_id in BIG_DISCOUNT_SECTIONS:
            return self._next_section_page(store_id, BIG_DISCOUNT_SECTIONS[store_id], self._big_discount_cursor)
        if store_id != "paris" or not self._use_paris_cnstrc():
            return []
        return self._paris_sweep_page("70", PARIS_TOP_SWEEP)

    def _paris_sweep_page(self, name: str, steps: tuple) -> List[ProductItem]:
        """Siguiente página de un recorrido de Paris (pasos: grupo, tramo de descuento, solo lo que vende Paris)."""
        idx, page = self._paris_sweep_cursor.get(name, (0, 1))
        group, band, only_1p = steps[idx % len(steps)]
        self._paris_answered = False
        items = self._paris_cnstrc_query(group, OTHER_CATEGORY, page=page, only_1p=only_1p, discount_band=band)
        if not items and not self._paris_answered:
            return []   # sigue en la misma página cuando la tienda vuelva a responder
        if len(items) >= PARIS_FULL_PAGE and page < PARIS_CNSTRC_MAX_PAGES:
            self._paris_sweep_cursor[name] = (idx, page + 1)
            return items
        self._paris_sweep_cursor[name] = ((idx + 1) % len(steps), 1)
        if idx + 1 >= len(steps) and self.lap_listener is not None:
            self.lap_listener("paris", name)
        return items

    def fetch_hot(self, store_id: str) -> List[ProductItem]:
        """Carril rápido: una petición a lo que más cambia (mejor descuento u ofertas) de la tienda."""
        if store_id in BIG_STORE_HOT_SECTIONS:
            # Siempre dos peticiones por turno: con más, Falabella llega a bloquear la lectura
            turn = self._hot_turn.get(store_id, 0)
            self._hot_turn[store_id] = turn + 1
            recheck = self._recheck_next(store_id)
            if store_id in TOP_DISCOUNT_SECTIONS:
                if store_id in OWN_DISCOUNT_SECTIONS and turn % 2 == 1:
                    items = self._next_section_page(
                        store_id, OWN_DISCOUNT_SECTIONS[store_id], self._own_discount_cursor)
                else:
                    items = self._top_discount_slice(store_id)
                if recheck is not None:   # releer una oferta por vencer toma el lugar de la segunda petición
                    return items + [p for p in recheck if p.id not in {i.id for i in items}]
                if store_id in BIG_DISCOUNT_SECTIONS and turn % 2 == 1:
                    extra = self._big_discount_slice(store_id)
                elif store_id in CHEAPEST_FIRST_SECTIONS and turn % 4 == 2:
                    extra = self._cheapest_first_slice(store_id)
                else:
                    extra = self._big_store_hot_slice(store_id)
            else:
                items = self._big_store_hot_slice(store_id)
                big_turn = store_id == "paris" and self._use_paris_cnstrc() and turn % 2 == 1
                extra = self._big_discount_slice(store_id) if big_turn else self._cheapest_first_slice(store_id)
                if store_id == "paris" and self._use_paris_cnstrc():
                    # Su servicio de listados es liviano: además, 60% a 70%, lo propio de 40% o más y lo de otros
                    extra = extra + self._paris_sweep_page("60", PARIS_HIGH_SWEEP)
                    extra = extra + self._paris_sweep_page("propio", PARIS_OWN_SWEEP)
                    for _ in range(PARIS_MARKET_PAGES_PER_TURN):
                        extra = extra + self._paris_sweep_page("vendedores", PARIS_MARKET_SWEEP)
            seen = {p.id for p in items}
            return items + list({p.id: p for p in extra if p.id not in seen}.values())
        if store_id in VTEX_STORES:
            return self._vtex_catalog_slice(store_id, 0, lane="hot")
        if store_id in MAGENTO_STORES:
            return self._magento_catalog_slice(store_id, lane="hot")
        if store_id in HTML_STORES:
            return self._html_hot(store_id)
        if store_id == "santaisabel":
            return self._santaisabel_catalog_slice(lane="hot")
        return []

    def fetch_deep(self, store_id: str, pages: int = 10) -> List[ProductItem]:
        """Recorrido: las siguientes páginas del catálogo completo, sin el carril rápido."""
        if store_id in VTEX_STORES:
            return self._vtex_catalog_slice(store_id, min(pages, VTEX_PAGES_PER_CYCLE), lane="deep")
        if store_id in MAGENTO_STORES:
            return self._magento_catalog_slice(store_id, lane="deep")
        if store_id in HTML_STORES:
            return self._html_catalog_slice(store_id)
        if store_id == "santaisabel":
            return self._santaisabel_catalog_slice(lane="deep")
        if store_id in SHOPIFY_STORES:
            return []   # Shopify va por fetch_shopify_next (espaciado global)
        return self.fetch_catalog_slice(store_id, pages)

    def fetch_catalog_slice(self, store_id: str, pages: int = 10) -> List[ProductItem]:
        """
        Siguiente tramo del catálogo completo de la tienda (rotación por páginas).
        Lo permiten PC Factory (su API lista todo con search=*) y las tiendas VTEX.
        """
        if store_id in VTEX_STORES:
            return self._vtex_catalog_slice(store_id, min(pages, VTEX_PAGES_PER_CYCLE))
        if store_id in SHOPIFY_STORES:
            return self._shopify_catalog_slice(store_id)
        if store_id in MAGENTO_STORES:
            return self._magento_catalog_slice(store_id)
        if store_id in HTML_STORES:
            return self._html_catalog_slice(store_id)
        if store_id in SECTION_CATALOGS:
            return self._section_catalog_slice(store_id)
        if store_id == "spdigital":
            return self._spdigital_catalog_slice()
        if store_id == "santaisabel":
            return self._santaisabel_catalog_slice()
        if store_id != "pcfactory":
            return []
        items: List[ProductItem] = []
        start = self._catalog_cursor.get(store_id, 0)
        total = self._catalog_pages.get(store_id)
        page = start
        for _ in range(max(1, pages)):
            content = self._pcfactory_query({"page": page, "size": PCFACTORY_PAGE_SIZE, "search": "*"})
            if content is None:
                break
            total = (content.get("pageable") or {}).get("totalPages") or total
            items.extend(self._pcfactory_items(content))
            page += 1
            if total and page >= total:
                page = 0
                break
        if total:
            self._catalog_pages[store_id] = total
        self._catalog_cursor[store_id] = page
        return items

    def _get_html(self, store_id: str, url: str, allow_empty: bool = False) -> Optional[str]:
        """
        Descarga la página; ante bloqueo activa la pausa de la tienda y retorna None.
        allow_empty: una página sin productos (búsqueda sin resultados) no cuenta como bloqueo,
        salvo que sea una verificación anti-bot.
        """
        html, outcome = self._get_page(store_id, url, allow_empty)
        self._empty_page[store_id] = outcome == "empty"
        return html if outcome == "ok" else None

    def _get_page(self, store_id: str, url: str, allow_empty: bool) -> Tuple[Optional[str], str]:
        """
        Página y resultado: "ok"; "empty" (respondió sin productos ni precio; se entrega igual), "gone" (404 o 410) o
        "failed" (bloqueo, pausa o error). Ver `_get_html`.
        """
        if self.backoff.is_paused(store_id):
            logger.debug("Lectura directa de %s en pausa (%.0f s restantes).", store_id, self.backoff.remaining_seconds(store_id))
            return None, "failed"
        try:
            resp = self.client.get(url, timeout=self.timeout)
        except Exception as exc:
            logger.debug("Error de red en lectura directa de %s: %s", store_id, exc)
            return None, "failed"
        status = getattr(resp, "status_code", 0)
        if status in (403, 429):
            self.backoff.record_block(store_id, f"HTTP {status} en {urllib.parse.urlparse(url).path[:70]}")
            return None, "failed"
        if status >= 500:
            logger.debug("Error temporal HTTP %s en lectura directa de %s (%s).", status, store_id, url)
            return None, "failed"
        if status != 200:
            return None, "gone" if status in (404, 410) else "failed"
        html = resp.text or ""
        data_marker = {
            "paris": "self.__next_f", "jumbo": "self.__next_f", "santaisabel": "self.__next_f", "abc": "data-pid",
            "hp": "data-price-amount", "winpy": "/venta/", "spdigital": "Fractal-",
            **{sid: "data-price-amount" for sid in MAGENTO_STORES},
        }.get(store_id, "__NEXT_DATA__")
        if data_marker not in html:
            lower = html[:20000].lower()
            challenged = any(m in lower for m in _BOT_CHALLENGE_MARKERS)
            if allow_empty and not challenged:
                return html, "empty"
            self.backoff.record_block(store_id, "verificación anti-bot" if challenged else "página sin datos")
            return None, "failed"
        return html, "ok"

    def _listing(self, store_id: str, url: str, category_hint: str, tolerant: bool = False) -> List[ProductItem]:
        """tolerant (búsquedas): sin resultados o con un formato distinto no pausa la tienda."""
        html = self._get_html(store_id, url, allow_empty=tolerant)
        if html is None:
            return []
        try:
            items = LISTING_PARSERS[store_id](html, category_hint)
        except (BlockedError, ValueError, KeyError) as exc:
            if not tolerant:
                self.backoff.record_block(store_id, f"formato inesperado: {exc}")
            return []
        self.backoff.record_success(store_id)
        return items

    def fetch_category(self, store_id: str, category_key: str) -> List[ProductItem]:
        if store_id == "paris" and self._use_paris_cnstrc() and category_key in PARIS_CNSTRC_CATEGORY_GROUPS:
            key = ("paris", category_key)
            page = self._category_cursor.get(key, 1)
            group_id = PARIS_CNSTRC_CATEGORY_GROUPS[category_key]
            sort_by = "best-discount" if page % 2 == 1 else "relevance"
            api_page = (page + 1) // 2
            only_1p = category_key not in ("vestuario", "hogar")
            items = self._paris_cnstrc_query(
                group_id, category_key, page=api_page, sort_by=sort_by, only_1p=only_1p,
            )
            self._category_cursor[key] = page + 1 if items and page < 4 else 1
            return items
        path = CATEGORY_PATHS.get(store_id, {}).get(category_key)
        if not path:
            return []
        paginated_stores = ("falabella", "ripley", "sodimac", "jumbo", "abc")
        key = (store_id, category_key)
        base_url = STORE_BASE[store_id] + path

        # Paris ignora ?page= en SSR, pero sí respeta ?sortby=best-discount+desc: alternamos orden por defecto y mejor descuento.
        if store_id == "paris":
            page = self._category_cursor.get(key, 1)
            if page == 2 and "sortby=" not in base_url:
                sep = "&" if "?" in base_url else "?"
                url = f"{base_url}{sep}sortby=best-discount+desc"
            else:
                url = base_url
            items = self._listing(store_id, url, category_key, tolerant=(page > 1))
            self._category_cursor[key] = 2 if page == 1 else 1
            return items

        page = self._category_cursor.get(key, 1) if store_id in paginated_stores else 1
        url = self._paginated_listing_url(store_id, base_url, page)
        items = self._listing(store_id, url, category_key, tolerant=(page > 1))
        if store_id in paginated_stores:
            cur_ids = {i.id for i in items}
            prev_ids = self._category_prev_ids.get(key, set())
            repeated_page = page > 1 and len(cur_ids) >= 3 and cur_ids.issubset(prev_ids)
            if items and not repeated_page and page < CATEGORY_MAX_PAGES:
                self._category_prev_ids[key] = cur_ids
                self._category_cursor[key] = page + 1
            else:
                self._category_prev_ids.pop(key, None)
                self._category_cursor[key] = 1
        return items

    def search(self, store_id: str, keyword: str) -> List[ProductItem]:
        q = urllib.parse.quote(keyword.strip())
        if store_id in VTEX_STORES:
            result = self._vtex_query(store_id, params={"ft": keyword.strip(), "_from": 0, "_to": VTEX_PAGE_SIZE - 1})
            return result[0] if result else []
        if not supports_live_search(store_id):
            return []
        if store_id == "ripley":
            url = f"{STORE_BASE['ripley']}/search/{q}"
        elif store_id == "paris":
            url = f"{STORE_BASE['paris']}/search?q={q}"
        elif store_id in ("abc", "sodimac"):
            return []   # su robots.txt excluye el buscador: se cubren con sus categorías
        elif store_id in ("jumbo", "santaisabel"):
            return []   # la búsqueda de Jumbo responde 404 a peticiones directas
        elif store_id in ("hp", "winpy", "spdigital"):
            return []   # catálogos chicos: basta con las categorías
        elif store_id in SHOPIFY_STORES:
            return []   # cada petición cuenta para el freno de Shopify: basta con el catálogo rotativo
        elif store_id in MAGENTO_STORES:
            if store_id not in MAGENTO_SEARCH_STORES:
                return []   # su robots.txt excluye el buscador
            url = f"{MAGENTO_STORES[store_id][1]}/catalogsearch/result/?q={q}"
            html = self._get_html(store_id, url, allow_empty=True)   # sin resultados no es un bloqueo
            try:
                return parse_magento_listing(store_id, html)[0] if html else []
            except (BlockedError, ValueError, KeyError):
                return []
        elif store_id == "pcfactory":
            return self._pcfactory_items(
                self._pcfactory_query({"page": 0, "size": PCFACTORY_PAGE_SIZE, "search": keyword.strip()})
            )
        else:
            return []
        return self._listing(store_id, url, "tecnologia", tolerant=True)

    def queue_recheck(self, store_id: str, urls: List[str]) -> None:
        """Fichas por releer en los próximos turnos del carril rápido, sin aumentar las peticiones a la tienda."""
        pending = self._recheck_queue.setdefault(store_id, [])
        pending.extend(u for u in urls if u not in pending)
        del pending[RECHECK_QUEUE_MAX:]

    def recheck_pending(self, store_id: str) -> int:
        return len(self._recheck_queue.get(store_id) or ())

    def _recheck_next(self, store_id: str) -> Optional[List[ProductItem]]:
        """Relee la siguiente ficha en espera (un turno de cada dos). None si no hay o no le toca."""
        pending = self._recheck_queue.get(store_id)
        if not pending or self._hot_turn.get(store_id, 0) % 2 == 0 or self.backoff.is_paused(store_id):
            return None
        item, _ = self.recheck_product(store_id, pending.pop(0))
        return [item] if item else []

    def recheck_product(self, store_id: str, url: str) -> Tuple[Optional[ProductItem], bool]:
        """
        Relee la ficha de una oferta publicada. Retorna (producto, si la tienda ya no lo vende). Muchas de estas ofertas
        se agotaron y su ficha queda sin precio: eso no es un bloqueo ni pausa la tienda.
        """
        parser = partial(parse_magento_product, store_id) if store_id in MAGENTO_STORES else PRODUCT_PARSERS.get(store_id)
        if store_id in VTEX_STORES or store_id in NO_PRODUCT_PAGE_STORES or parser is None:
            return self.fetch_product(store_id, url), False
        html, outcome = self._get_page(store_id, url, allow_empty=True)
        is_product_page = store_id not in MAGENTO_STORES or _MAGENTO_PRODUCT_PAGE in (html or "")
        if outcome != "ok":
            return None, outcome == "gone" or (outcome == "empty" and store_id in MAGENTO_STORES and is_product_page)
        if not is_product_page:
            return None, False   # la tienda envió a un listado: esos precios son de otros productos
        try:
            item = parser(html, url)
        except (BlockedError, ValueError, KeyError) as exc:
            logger.debug("Ficha de %s sin datos al releerla (%s): %s", store_id, url, exc)
            return None, False
        self.backoff.record_success(store_id)
        return item, False

    def paris_by_ids(self, product_ids: List[str]) -> Optional[Dict[str, ProductItem]]:
        """
        Precio actual de productos de Paris por id ('paris-…'), hasta 100 en una sola petición. Los que no vienen en la
        respuesta ya no tienen stock. None si el servicio no respondió.
        """
        if not product_ids or not self._use_paris_cnstrc() or self.backoff.is_paused("paris"):
            return None
        params = [("key", PARIS_CNSTRC_KEY), ("num_results_per_page", PARIS_IDS_PER_QUERY)]
        params += [("filters[stockLevelForServiceableComunas]", c) for c in PARIS_CNSTRC_STOCK_COMUNAS]
        params += [("ids", pid.split("-", 1)[-1].upper()) for pid in product_ids[:PARIS_IDS_PER_QUERY]]
        url = f"{PARIS_CNSTRC_BASE.rsplit('/', 1)[0]}/items?{urllib.parse.urlencode(params)}"
        try:
            resp = self.client.get(url, timeout=self.timeout)
            if getattr(resp, "status_code", 0) in (403, 429):
                self.backoff.record_block("paris", f"HTTP {resp.status_code}")
                return None
            if getattr(resp, "status_code", 0) != 200:
                return None
            data = resp.json()
            if "results" not in (data.get("response") or {}):
                return None
            return {p.id: p for p in parse_paris_cnstrc_products(data, OTHER_CATEGORY)}
        except Exception as exc:
            logger.debug("No se pudieron releer productos de Paris: %s", exc)
            return None

    def fetch_product(self, store_id: str, url: str) -> Optional[ProductItem]:
        """Precio en tiempo real de un producto. None si la tienda no responde o está en pausa."""
        if store_id in NO_PRODUCT_PAGE_STORES:
            return None
        if store_id == "pcfactory":
            pid = (canonical_product_id("pcfactory", url) or "").split("-", 1)[-1]
            if not pid.isdigit():
                return None
            content = self._pcfactory_query({"page": 0, "size": 5, "search": pid})
            matches = [i for i in self._pcfactory_items(content) if i.id == f"pcfactory-{pid}"]
            return matches[0] if matches else None
        if store_id in VTEX_STORES:
            slug = (canonical_product_id(store_id, url) or "").split("-", 1)[-1]
            result = self._vtex_query(store_id, path=f"/{urllib.parse.quote(slug)}/p") if slug else None
            matches = [i for i in (result[0] if result else []) if i.id == f"{store_id}-{slug}"]
            return matches[0] if matches else None
        if store_id in SHOPIFY_STORES:
            handle = (canonical_product_id(store_id, url) or "").split("-", 1)[-1]
            data = self._shopify_get(store_id, f"/products/{urllib.parse.quote(handle)}.json") if handle else None
            product = (data or {}).get("product")
            items = parse_shopify_products(store_id, [product]) if product else []
            return items[0] if items else None
        if store_id in MAGENTO_STORES:
            html = self._get_html(store_id, url)
            if not html:
                return None
            try:
                item = parse_magento_product(store_id, html, url)
                self.backoff.record_success(store_id)
                return item
            except (BlockedError, ValueError, KeyError) as exc:
                self.backoff.record_block(store_id, f"formato inesperado: {exc}")
                return None
        if store_id in HTML_STORES:
            soup = self._html_soup(store_id, url)
            rows = [{**HTML_STORES[store_id].product(soup), "url": url}] if soup is not None else []
            items = self._html_items(store_id, rows)
            return items[0] if items else None
        if store_id not in PRODUCT_PARSERS:
            return None
        html = self._get_html(store_id, url)
        if html is None:
            return None
        try:
            item = PRODUCT_PARSERS[store_id](html, url)
        except (BlockedError, ValueError, KeyError) as exc:
            self.backoff.record_block(store_id, f"formato inesperado: {exc}")
            return None
        self.backoff.record_success(store_id)
        return item


default_direct_reader = DirectStoreReader()
