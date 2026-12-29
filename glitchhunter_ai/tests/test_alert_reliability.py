"""Fiabilidad de las alertas: sin repetidas, sin caídas perdidas, sin lecturas borradas y sin esperas con el cerrojo."""

import logging
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import glitchhunter_ai.core.pipeline as pipeline_module
from glitchhunter_ai.ai_detector.semantic_filter import SemanticGlitchFilter
from glitchhunter_ai.core.database import PriceDatabase
from glitchhunter_ai.core.forwarder import Forwarder
from glitchhunter_ai.core.models import ProductItem
from glitchhunter_ai.core.pipeline import GlitchHuntingPipeline, PipelineBusyError


def _tv(price, normal=999990, pid="falabella-123456", title="Smart TV Samsung 65 QLED 4K QN65Q60", ts=None):
    return ProductItem(
        id=pid, store_id="falabella", store_name="Falabella", title=title, category="televisores",
        current_price=price, normal_price=normal, in_stock=True, timestamp=ts or datetime.now(timezone.utc),
        url=f"https://www.falabella.com/falabella-cl/product/{pid}",
    )


@pytest.fixture
def market(monkeypatch):
    ref = MagicMock(return_value=None)
    monkeypatch.setattr(pipeline_module.default_market_reference, "get_market_reference", ref)
    return ref


@pytest.fixture
def pipe(tmp_path, market):
    db = PriceDatabase(db_path=tmp_path / "r.db")
    db.init_db()
    telegram = MagicMock(is_simulation=False, simulation_mode=False)
    telegram.send_alert.return_value = True
    return GlitchHuntingPipeline(
        db=db, telegram_dispatcher=telegram, on_glitch_callback=MagicMock(), confirm_with_store=False,
    )


# --- Alertas repetidas -------------------------------------------------------------

def test_unverified_offer_alerts_once(pipe):
    counts = [len(pipe.process_store_products("falabella", [_tv(299990)])[0]) for _ in range(4)]
    assert counts == [1, 0, 0, 0]
    assert len(pipe.db.get_recent_glitches()) == 1
    pipe.telegram_dispatcher.send_alert.assert_not_called()


def test_unverified_offer_notifies_once_when_verified_later(pipe, market):
    pipe.process_product(_tv(299990))
    pipe.telegram_dispatcher.send_alert.assert_not_called()
    market.return_value = SimpleNamespace(
        is_fake_inflation=False, market_discount_pct=65.0, median_price=850000.0, median_normal_price=950000.0,
        stores_count=3, match_method="solotodo", matched_model="QN65Q60",
    )
    assert pipe.process_product(_tv(299990)) is not None
    assert pipe.process_product(_tv(299990)) is None
    assert pipe.telegram_dispatcher.send_alert.call_count == 1


def test_llm_rejection_is_final(pipe):
    pipe.semantic_filter.verify_glitch_with_llm = MagicMock(return_value={"approved": False, "reason": "x"})
    assert pipe.process_product(_tv(99990)) is not None
    assert pipe.process_product(_tv(99990)) is None
    pipe.telegram_dispatcher.send_alert.assert_not_called()


# --- Caídas perdidas en lote -------------------------------------------------------

def test_batch_detects_drop_after_single_previous_reading(pipe):
    pipe.db.upsert_product(_tv(999990, ts=datetime.now(timezone.utc) - timedelta(days=2)))
    alerts, _ = pipe.process_store_products("falabella", [_tv(299990)])
    assert len(alerts) == 1


# --- Reenvío -----------------------------------------------------------------------

@pytest.mark.parametrize("code", [401, 403])
def test_forwarder_keeps_queue_when_key_is_rejected(tmp_path, caplog, code):
    codes = [code, code, 200]
    fw = Forwarder("http://x", "mala", post=lambda *a: codes.pop(0), queue_dir=tmp_path)
    fw.submit("ripley", [{"id": "1"}])
    with caplog.at_level(logging.ERROR):
        assert not fw.send_one() and not fw.send_one()
    assert fw.pending() == 1 and fw.dropped == 0 and len(list(tmp_path.glob("*.json"))) == 1
    assert sum("FORWARD_API_KEY" in r.getMessage() for r in caplog.records) == 1   # avisa una sola vez
    assert fw.send_one() and fw.sent == 1 and fw.pending() == 0


def test_ingest_returns_503_when_busy(monkeypatch):
    from fastapi.testclient import TestClient
    import glitchhunter_ai.web.server as server

    monkeypatch.setattr(server, "API_AUTH_KEY", "k")
    monkeypatch.setattr(server.pipeline, "process_store_products", MagicMock(side_effect=PipelineBusyError("ocupado")))
    body = {"store_id": "falabella", "products": [_tv(299990).model_dump(mode="json")]}
    assert TestClient(server.app).post("/api/ingest", json=body, headers={"X-API-Key": "k"}).status_code == 503


def test_busy_pipeline_raises_only_when_asked(pipe):
    with pipe._scan_lock:
        assert pipe.process_store_products("falabella", [_tv(1)], lock_timeout=0.01) == ([], 0)
        with pytest.raises(PipelineBusyError):
            pipe.process_store_products("falabella", [_tv(1)], lock_timeout=0.01, raise_if_busy=True)


# --- Cerrojo -----------------------------------------------------------------------

def _run_blocked(pipe, blocker, product):
    """Procesa `product` en otro hilo y espera a que quede detenido dentro de `blocker` (la red)."""
    entered, release, out = threading.Event(), threading.Event(), []

    def slow(*_a, **_k):
        entered.set()
        assert release.wait(5)
        return blocker.result

    blocker.mock.side_effect = slow
    thread = threading.Thread(target=lambda: out.append(pipe.process_store_products("falabella", [product])))
    thread.start()
    assert entered.wait(5)
    return thread, release, out


def test_lock_is_free_while_waiting_for_market(pipe, market):
    thread, release, out = _run_blocked(pipe, SimpleNamespace(mock=market, result=None), _tv(99990))
    try:
        assert pipe._scan_lock.acquire(timeout=1)
        try:
            # El producto en análisis no se adelanta al canal como simple oferta
            assert pipe.publish_new_deals() == 0
        finally:
            pipe._scan_lock.release()
    finally:
        release.set()
        thread.join(5)
    assert len(out[0][0]) == 1
    assert [p["kind"] for p in pipe.db.get_feed()] == ["glitch"]
    assert not pipe._scan_lock.locked() and not pipe._in_progress


def test_lock_is_free_and_no_duplicate_while_sending(pipe):
    send = pipe.telegram_dispatcher.send_alert
    thread, release, out = _run_blocked(pipe, SimpleNamespace(mock=send, result=True), _tv(99990))
    try:
        # Otra lectura del mismo producto entra sin esperar y no repite el aviso
        assert pipe.process_store_products("falabella", [_tv(99990)], lock_timeout=1, raise_if_busy=True)[0] == []
    finally:
        release.set()
        thread.join(5)
    assert len(out[0][0]) == 1 and send.call_count == 1
    assert not pipe._scan_lock.locked() and not pipe._dispatching


def test_network_error_restores_lock(pipe, market):
    market.side_effect = RuntimeError("red caída")
    with pytest.raises(RuntimeError):
        pipe.process_store_products("falabella", [_tv(99990)])
    assert not pipe._scan_lock.locked() and not pipe._in_progress


# --- Verificación con Claude -------------------------------------------------------

@pytest.fixture
def claude(monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    client = MagicMock()
    monkeypatch.setattr(anthropic, "Anthropic", MagicMock(return_value=client))
    monkeypatch.setattr(SemanticGlitchFilter, "_llm_verdict_cache", {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "clave-de-prueba")
    monkeypatch.delenv("ANTHROPIC_FILTER_MODEL", raising=False)
    return client


def test_claude_verdict_skips_non_text_blocks(claude):
    claude.messages.create.return_value = SimpleNamespace(stop_reason="end_turn", content=[
        SimpleNamespace(type="thinking", thinking=""),
        SimpleNamespace(type="text", text='{"approved": false, "reason": "accesorio"}'),
    ])
    assert SemanticGlitchFilter().verify_glitch_with_llm(_tv(99990), "x") == {"approved": False, "reason": "accesorio"}
    assert claude.messages.create.call_args.kwargs["model"] == "claude-haiku-5-5"


def test_claude_failures_are_logged(claude, caplog, monkeypatch):
    claude.messages.create.side_effect = RuntimeError("x")
    with caplog.at_level(logging.WARNING):
        assert SemanticGlitchFilter().verify_glitch_with_llm(_tv(99990), "x") is None
        monkeypatch.setitem(sys.modules, "anthropic", None)   # paquete no instalado
        assert SemanticGlitchFilter().verify_glitch_with_llm(_tv(99990), "x") is None
    text = caplog.text
    assert "Error inesperado" in text and "requirements.txt" in text and "clave-de-prueba" not in text
