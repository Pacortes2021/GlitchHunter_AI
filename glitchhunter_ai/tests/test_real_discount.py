"""La rebaja de cada tarjeta se mide contra el precio habitual que vimos, no contra el "antes" de la tienda."""

from datetime import datetime, timedelta, timezone

import pytest

from glitchhunter_ai.core.best_deals import BestDealsCurator, score_post
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.web.server import format_feed_post

NOW = datetime(2026, 12, 30, 4, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path):
    base = PriceDatabase(db_path=tmp_path / "real.db")
    base.init_db()
    return base


def _history(db, pid, prices):
    """prices: [(días antes de publicar, precio)]."""
    db.upsert_product(ProductItem(id=pid, store_id="mk", store_name="MK", title=f"Mueble {pid}", category="otros",
                                  current_price=prices[-1][1], normal_price=237570, url=f"https://x.cl/{pid}"))
    with db.get_connection() as conn:
        conn.execute("DELETE FROM price_history WHERE product_id = ?", (pid,))
        conn.executemany("INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?)", [
            (pid, price, (NOW - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")) for days, price in prices])
        conn.commit()


def _post(pid, best=24990, before=237570, **extra):
    payload = {"product_id": pid, "store_id": "mk", "title": f"Mueble {pid}", "current_price": best,
               "normal_price": before, "discount_pct": 100 * (1 - best / before), "savings_clp": before - best, **extra}
    return {"id": 1, "kind": "deal", "product_id": pid, "store_id": "mk", "best_price": best,
            "discount_pct": payload["discount_pct"], "received_at": NOW.isoformat(), "payload": payload}


def _card(db, post):
    return format_feed_post(db.attach_real_references([post])[0])


def test_card_uses_our_history(db):
    _history(db, "a", [(20, 53790), (15, 53790), (10, 53790), (0, 24990)])
    card = _card(db, _post("a"))
    real = card["real_discount"]
    assert (real["reference"], real["days"], round(real["discount_pct"])) == (53790, 20, 54)
    assert real["savings_clp"] == 28800
    assert real["store_before"] == 237570 and round(real["store_discount_pct"]) == 89
    assert card["verdict"]["verified_drop"] is True and card["verdict"]["is_missing_zero"] is False


def test_price_that_never_dropped(db):
    _history(db, "b", [(20, 24990), (15, 24990), (10, 24990), (0, 24990)])
    card = _card(db, _post("b"))
    assert card["real_discount"]["discount_pct"] == 0 and card["real_discount"]["savings_clp"] == 0
    assert card["verdict"]["verified_drop"] is False


def test_short_or_later_history_is_not_enough(db):
    _history(db, "c", [(1, 53790), (0.8, 53790), (0.5, 53790)])
    _history(db, "d", [(0, 24990), (-5, 60000), (-6, 60000), (-7, 60000)])   # precios posteriores a publicar
    for pid in "cd":
        card = _card(db, _post(pid))
        assert card["real_discount"] is None and card["before_source"] == "tienda"


def test_stored_reference_is_not_blamed_on_the_store(db):
    _history(db, "e", [(20, 50000), (15, 50000), (10, 50000)])
    card = _card(db, _post("e", before=53000, evidence_source="historial_30d"))
    assert card["real_discount"]["store_before"] is None and card["before_source"] == "habitual"
    assert _card(db, _post("z", evidence_source="mercado"))["before_source"] == "otras_tiendas"


def test_ranking_prefers_real_drops(db):
    for pid, prices in (("flat", [(20, 24990), (10, 24990), (5, 24990)]), ("drop", [(20, 53790), (10, 53790), (5, 53790)])):
        _history(db, pid, prices)
        post = _post(pid)
        db.publish_feed_offer(kind="deal", product_id=pid, store_id="mk", best_price=24990,
                              discount_pct=post["discount_pct"], payload=post["payload"])
    with db.get_connection() as conn:
        conn.execute("UPDATE offer_feed SET received_at = ?", (NOW.isoformat(),))
        conn.commit()
    top = BestDealsCurator(db, clock=lambda: NOW + timedelta(hours=1)).rank(days=1)
    assert [p["product_id"] for p in top] == ["drop", "flat"]
    assert not any("212.580" in r for r in top[0]["best_reasons"])


def test_missing_zero_needs_history_to_agree():
    post = {"kind": "glitch", "best_price": 24990, "discount_pct": 89, "payload": {
        "product": {"normal_price": 237570}, "verdict": {"is_missing_zero": True}}}
    assert "Parece que le falta un cero" in score_post(post)[1]
    post["real_reference"] = {"price": 53790, "days": 20}
    assert "Parece que le falta un cero" not in score_post(post)[1]
