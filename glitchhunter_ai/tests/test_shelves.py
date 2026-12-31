"""Rubros de la página (core/shelves.py): cada producto donde alguien lo buscaría, y el filtro igual a la etiqueta."""

import pytest

from glitchhunter_ai.core.categories import classify_category
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.shelves import SHELF_VERSION, shelf_category
from glitchhunter_ai.web.server import format_feed_post


@pytest.mark.parametrize("store, title, shelf", [
    # Manda la primera palabra que nombra el producto
    ("falabella", "Cartera de cuero para notebook 14\"", "bolsos_joyas"),
    ("ripley", "FUNDA ANTIGOLPES PARA MOTOROLA G55", "accesorios"),
    ("paris", "Notebook Gamer ASUS TUF RTX 4060", "notebooks"),
    ("abc", "Batería de Cocina 11 Piezas Aluminio", "hogar"),
    ("abc", "Smart TV QLED 65\" UHD 4K", "televisores"),
    # Singular y plural, con o sin tilde
    ("sodimac", "Pañales de Adulto Plus", "salud"),
    ("lider", "Pañal Recién Nacido 40 un", "bebes"),
    ("hites", "AROS DE PLATA", "bolsos_joyas"),
    # Equipos descritos por sus partes
    ("falabella", "Galaxy S26 256GB + 12GB RAM", "smartphones"),
    ("falabella", "17T Negro 12GB RAM 512GB ROM", "smartphones"),
    ("solotodo", "HP 15-DB1022LA (4PF46LA / 12 GB RAM / 512 GB SSD)", "notebooks"),
    ("pcfactory", "Monitor BenQ 31.5\", 4K UHD", "monitores"),
    # Un juego de PS5 no es una consola
    ("weplay", "SILENT HILL: TOWNFALL - PS5", "gaming"),
    ("paris", "Sony PlayStation 5 Slim Digital", "consolas"),
    # La misma palabra según la tienda
    ("vans", "Jardinera Mujer Chore Stripe Azul Vans", "ropa_calzado"),
    ("sodimac", "Jardinera rectangular de madera", "hogar"),
    ("audiomusica", "Parche Remo 13\" Ambassador", "instrumentos"),
    # Si el título no nombra el producto, el rubro de la tienda
    ("nike", "Nike Tiempo Streetgato", "ropa_calzado"),
    ("weplay", "POP Animation: Dragon Ball Super - Kale", "juguetes"),
    ("lavinoteca", "Casa Silva Los Lingues", "vinos_licores"),
    ("antartica", "Vestido De Novia", "libros"),
    ("bathandbodyworks", "Champaign", "belleza"),
    ("falabella", "Xyz 123", "otros"),
    ("", "", "otros"),
])
def test_shelf(store, title, shelf):
    assert shelf_category(title, store) == shelf


def test_radar_recognizes_phones_and_headphones_without_the_usual_word():
    """En 'otros' el radar no los compara con las demás tiendas."""
    assert classify_category("Galaxy S26 256GB + 12GB RAM") == "smartphones"
    assert classify_category("Samsung Galaxy A57 128 GB") == "smartphones"
    assert classify_category("Audífono JBL Wave Buds") == "audio"
    assert classify_category("Funda Galaxy S26") == "accesorios"


def _publish(db, pid, store, title, category="otros"):
    return db.publish_feed_offer(
        kind="deal", product_id=pid, store_id=store, best_price=5000, discount_pct=50.0,
        payload={"product_id": pid, "store_id": store, "title": title, "category": category, "url": f"https://x.cl/{pid}",
                 "current_price": 5000, "normal_price": 10000})


def test_filter_counts_and_label_agree(tmp_path):
    db = PriceDatabase(db_path=str(tmp_path / "g.db"))
    _publish(db, "a", "lavinoteca", "Perez Cruz Pircas")
    _publish(db, "b", "mk", "Porcelanato Dolcevita 20x20 cm")
    _publish(db, "c", "zapatos", "Botin Cuero Ronan Negro", category="televisores")   # rótulo cruzado
    counts = db.get_feed_counts()["categories"]
    assert counts == {"vinos_licores": 1, "construccion": 1, "ropa_calzado": 1}
    for shelf in counts:
        posts = db.get_feed(category=shelf)
        assert [format_feed_post(p)["product"]["category"] for p in posts] == [shelf]


def test_old_posts_are_classified_when_rules_change(tmp_path):
    path = str(tmp_path / "g.db")
    db = PriceDatabase(db_path=path)
    _publish(db, "a", "lavinoteca", "Perez Cruz Pircas")
    with db.get_connection() as conn:
        conn.execute("UPDATE offer_feed SET shelf = 'otros';")
        conn.commit()
    PriceDatabase(db_path=path)
    assert db.get_feed_counts()["categories"] == {"otros": 1}   # mismas reglas: no se repite el trabajo
    db.set_state("shelf_version", "0")
    PriceDatabase(db_path=path)
    assert db.get_feed_counts()["categories"] == {"vinos_licores": 1}
    assert db.get_state("shelf_version") == str(SHELF_VERSION)
