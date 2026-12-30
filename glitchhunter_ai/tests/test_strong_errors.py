"""'Error de precio' queda para caídas excepcionales; las rebajas comunes con respaldo se publican como oferta."""

from datetime import datetime, timedelta, timezone

import pytest

from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline, _is_bad_history, _is_strong_error
from glitchhunter_ai.core.market_reference import default_market_reference
from glitchhunter_ai.web.server import format_feed_post


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    db = PriceDatabase(db_path=tmp_path / "strong.db")
    db.init_db()
    monkeypatch.setattr(default_market_reference, "get_market_reference", lambda **_kw: None)
    pipe = GlitchHuntingPipeline(db=db, confirm_with_store=False)
    pipe.sent = []
    monkeypatch.setattr(pipe, "_send_push", lambda alert: pipe.sent.append(alert) or (True, True, True))
    return pipe


def _item(price, title="Chaqueta Impermeable Hombre Andes", pid="columbia-1", normal=None):
    return ProductItem(id=pid, store_id="columbia", store_name="Columbia", title=title, category="otros",
                       current_price=price, normal_price=normal or price, url=f"https://www.columbia.cl/{pid}")


def _seen_at(pipe, price, **kw):
    item = _item(price, **kw)
    pipe.db.upsert_product(item)
    now = datetime.now(timezone.utc)
    with pipe.db.get_connection() as conn:
        conn.execute("DELETE FROM price_history WHERE product_id = ?", (item.id,))
        conn.executemany("INSERT INTO price_history (product_id, price, timestamp) VALUES (?, ?, ?)", [
            (item.id, price, (now - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S")) for d in (20, 15, 10, 5, 1)])
        conn.commit()


def test_half_price_is_an_offer_without_push(pipeline):
    _seen_at(pipeline, 119990)
    assert pipeline.process_product(_item(59995, normal=119990), send_notifications=True) is None
    post, = pipeline.db.get_feed()
    assert post["kind"] == "deal" and round(post["discount_pct"]) == 50
    assert post["payload"]["verified_drop"] and post["payload"]["evidence_source"] == "historial_30d"
    assert pipeline.sent == []


def test_exceptional_drop_is_still_an_error(pipeline):
    _seen_at(pipeline, 119990)
    alert = pipeline.process_product(_item(29990, normal=119990), send_notifications=True)
    assert alert is not None and len(pipeline.sent) == 1
    assert pipeline.db.get_feed()[0]["kind"] == "glitch"


def test_store_strike_price_does_not_make_it_an_error(pipeline):
    """La tienda dice -89%, pero contra el precio habitual es -54%."""
    _seen_at(pipeline, 53790)
    pipeline.process_product(_item(24990, normal=237570))
    post, = pipeline.db.get_feed()
    assert post["kind"] == "deal" and round(post["discount_pct"]) == 54


def test_unit_change_is_not_published(pipeline):
    title = "Cadena Eslabón Corto 4 Mm (21.0X15.0) T.60 Mts San"
    _seen_at(pipeline, 51369, title=title)
    assert pipeline.process_product(_item(620, title=title)) is None
    assert pipeline.db.get_feed() == []


def test_rules():
    assert _is_strong_error(29990, 99990)
    assert not _is_strong_error(6990, 29990)        # 77%, pero ahorra solo $23.000
    assert not _is_strong_error(59990, 119990)
    assert not _is_bad_history("Cable HDMI 10 m", 5999, 59990)      # puede ser un cero faltante
    assert not _is_strong_error(9990, 44990, "carga_masiva") and _is_strong_error(38990, 549990, "carga_masiva")
    assert _is_bad_history("Jockey infantil", 22990, 41661494)
    assert not _is_bad_history("Smart TV 65 pulgadas", 9990, 599990)


def test_published_errors_are_reviewed_once(pipeline):
    def publish(pid, best, b30, title="Zapatilla Trail Hombre", source="historial_30d"):
        product = _item(best, pid=pid, title=f"{title} {pid}", normal=b30).model_dump(mode="json")
        pipeline.db.upsert_product(_item(best, pid=pid, title=f"{title} {pid}"))   # la tienda no muestra rebaja
        pipeline.db.publish_feed_offer(
            kind="glitch", product_id=pid, store_id="columbia", best_price=best, discount_pct=100 * (1 - best / b30),
            payload={"alert_id": f"ALT-{pid}", "product": product, "verdict": {
                "verified_drop": True, "evidence_source": source, "evidence_label": "x", "baseline_30d": b30}})

    publish("a", 59995, 119990)
    publish("b", 29990, 99990)
    publish("c", 620, 51369, title="Cadena 60 Mts")
    publish("r", 12990, 517975, title="Control Remoto Para Proyector", source="mercado")
    pipeline.refresh_feed_statuses()
    posts = {p["product_id"]: p for p in pipeline.db.get_feed()}
    assert {k: (p["kind"], p["status"]) for k, p in posts.items()} == {"a": ("deal", "active"), "b": ("glitch", "active")}
    card = format_feed_post(posts["a"])
    assert card["product"]["normal_price"] == 119990 and card["verdict"]["verified_drop"] is True
    publish("d", 59995, 119990)
    pipeline.refresh_feed_statuses()
    assert {p["product_id"]: p["kind"] for p in pipeline.db.get_feed()}["d"] == "glitch"   # la revisión corre una vez
