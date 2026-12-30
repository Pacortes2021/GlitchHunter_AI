"""
Señales de precio basadas en la experiencia histórica chilena (36 casos documentados y
28 fallos de Cortes de Apelaciones analizados por la UDP, 2007-2024):

- Nivel de riesgo según el descuento: los precios "irrisorios" (~95% o más de descuento,
  ej: una cama a $120) casi siempre se anulan y los tribunales validan la anulación;
  la "zona plausible" (~60%-95%) concentra los casos respetados o compensados,
  sobre todo durante eventos como CyberDay.
- Cifra inusual: el retail chileno fija precios terminados en ...90/...00 (990, 490…).
  Los errores de cálculo de porcentajes dejan cifras arbitrarias ($9.710, $5.872, $179.991).
- Carga masiva: varios productos distintos de una tienda al MISMO precio, con grandes descuentos
  sobre precios normales diferentes (ej: Cencosud vendió camas y sets de dormitorio, todos a
  $38.990), delatan un error al cargar el catálogo.
- Modo evento: la mayoría de los errores ocurre en CyberDay, Cyber Monday, Black Friday y
  Navidad, y dura de minutos a 2 horas, así que durante esos días se escanea más seguido.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None  # type: ignore

logger = logging.getLogger("glitchhunter.core.price_signals")

RISK_IRRISORIO = "irrisorio"
RISK_PLAUSIBLE = "plausible"

IRRISORIO_MIN_DISCOUNT = 95.0
PLAUSIBLE_MIN_DISCOUNT = 60.0
ODD_PRICE_MIN = 20000.0
_USUAL_ENDINGS = {0, 90, 50, 95, 99}   # últimas dos cifras de precios fijados a mano
# En marketplaces cada vendedor fija precios arbitrarios ($104.982), y algunas tiendas calculan sus
# precios en vez de fijarlos (Winpy: $367.840; HP: $825.220): ahí la terminación no indica nada
MARKETPLACE_STORES = {"mercadolibre"}
COMPUTED_PRICE_STORES = {"winpy", "hp", "wei"}


def risk_tier(discount_pct: Optional[float]) -> Optional[str]:
    """'irrisorio' (≥95%), 'plausible' (60%-95%) o None (descuento comercial)."""
    if discount_pct is None:
        return None
    d = float(discount_pct)
    if d >= IRRISORIO_MIN_DISCOUNT:
        return RISK_IRRISORIO
    if d >= PLAUSIBLE_MIN_DISCOUNT:
        return RISK_PLAUSIBLE
    return None


def is_odd_price(price: Optional[float], store_id: Optional[str] = None) -> bool:
    """True si un precio relevante no termina como los precios fijados por el retail (…90, …00)."""
    if (store_id or "").lower() in MARKETPLACE_STORES | COMPUTED_PRICE_STORES:
        return False
    if not price or float(price) < ODD_PRICE_MIN:
        return False
    cents = int(round(float(price))) % 100
    return cents not in _USUAL_ENDINGS


BULK_MIN_PRODUCTS = 4
BULK_MIN_DISCOUNT = 60.0
BULK_MIN_DISTINCT_NORMALS = 3
# Una liquidación con precio único ("todo a $14.990", 60-75% de descuento) también deja muchos productos
# al mismo precio. Para contar como error de carga, el grupo debe tener algún descuento extremo o un
# precio que no parezca fijado por la tienda (los precios de campaña terminan en 990, 900, 500 o 000).
BULK_EXTREME_DISCOUNT = 80.0


# Una tienda en liquidación tiene muchos productos rebajados a varios precios de campaña ($7.990, $9.990,
# $14.990…); un error de carga deja casi todas las rebajas extremas en UN solo precio. Con un precio de
# campaña, el grupo solo cuenta como error si concentra esta parte de los productos con 60%+ de la lectura.
BULK_CAMPAIGN_MIN_SHARE = 0.6


def _is_retail_price_point(price: int) -> bool:
    return price % 1000 in (990, 900, 500, 0) or price % 100 == 90


def detect_bulk_prices(
    products: Iterable[Any],
    excluded_stores: Optional[Iterable[str]] = None,
) -> Dict[str, int]:
    """
    Productos que comparten precio exacto con otros de la misma tienda en un mismo escaneo
    (≥4 productos distintos, ≥60% de descuento, ≥3 precios normales distintos, y algún descuento ≥80%
    o un precio que no sea de campaña).
    `excluded_stores` permite ignorar tiendas con inflación crónica de MSRP en este heurístico.
    Retorna {product_id: cantidad de productos con ese mismo precio}.
    """
    skip_stores = {str(s).strip().lower() for s in (excluded_stores or ()) if s}
    groups: Dict[Tuple[str, int], Dict[str, Any]] = {}
    deep_by_store: Dict[str, set] = {}
    for p in products:
        try:
            store_key = str(p.store_id).lower()
            if store_key in skip_stores:
                continue
            best = float(p.best_price)
            normal = float(p.normal_price or 0)
        except (AttributeError, TypeError, ValueError):
            continue
        if best <= 0 or normal <= 0 or float(p.discount_percentage) < BULK_MIN_DISCOUNT:
            continue
        deep_by_store.setdefault(store_key, set()).add(str(p.id))
        key = (store_key, int(round(best)))
        groups.setdefault(key, {})[str(p.id)] = int(round(normal))
    result: Dict[str, int] = {}
    for (store_key, price), members in groups.items():
        if len(members) < BULK_MIN_PRODUCTS or len(set(members.values())) < BULK_MIN_DISTINCT_NORMALS:
            continue
        max_discount = 100.0 * (1.0 - price / max(members.values()))
        share = len(members) / len(deep_by_store[store_key])
        campaign_error = max_discount >= BULK_EXTREME_DISCOUNT and share >= BULK_CAMPAIGN_MIN_SHARE
        if campaign_error or not _is_retail_price_point(price):
            for pid in members:
                result[pid] = len(members)
    return result


@dataclass(frozen=True)
class EventWindow:
    name: str
    start: date
    end: date

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end


def parse_event_windows(raw: str) -> List[EventWindow]:
    """
    Formato: "Nombre=AAAA-MM-DD:AAAA-MM-DD, Otro=AAAA-MM-DD:AAAA-MM-DD" (fechas inclusive).
    El nombre es opcional. Entradas inválidas se ignoran con un aviso en el log.
    """
    windows: List[EventWindow] = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, _, span = chunk.rpartition("=")
        try:
            start_s, end_s = span.split(":")
            start, end = date.fromisoformat(start_s.strip()), date.fromisoformat(end_s.strip())
        except ValueError:
            logger.warning(f"Ventana de evento inválida ignorada: '{chunk}' (formato Nombre=AAAA-MM-DD:AAAA-MM-DD)")
            continue
        if end < start:
            start, end = end, start
        windows.append(EventWindow(name=name.strip() or "Evento", start=start, end=end))
    return windows


def chile_now() -> datetime:
    """Hora local de Chile (los eventos y horarios de carga de catálogo son locales)."""
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("America/Santiago"))
        except Exception:
            pass
    return datetime.now()


AGGREGATOR_SOURCES = {"solotodo", "knasta"}   # sus precios se vieron en la tienda antes de llegar aquí
PRICE_LAG_NOTICE_MINUTES = 30


def _as_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def price_lag_label(seen_at: Any, notified_at: Any = None, source: Optional[str] = None) -> Optional[str]:
    """
    "Precio visto a las 14:05 (3 h antes de este aviso), según SoloTodo", en hora de Chile.
    None si la hora no se conoce o el precio es de los últimos PRICE_LAG_NOTICE_MINUTES minutos.
    """
    seen = _as_utc(seen_at) if seen_at else None
    notified = _as_utc(notified_at) if notified_at else datetime.now(timezone.utc)
    if seen is None or notified is None:
        return None
    minutes = int((notified - seen).total_seconds() // 60)
    if minutes < PRICE_LAG_NOTICE_MINUTES:
        return None
    if minutes < 60:
        lag = f"{minutes} min"
    elif minutes < 48 * 60:
        lag = f"{round(minutes / 60)} h"
    else:
        lag = f"{round(minutes / 1440)} días"
    local, local_now = seen, notified
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo("America/Santiago")
            local, local_now = seen.astimezone(tz), notified.astimezone(tz)
        except Exception:
            pass
    when = f"a las {local:%H:%M}" if local.date() == local_now.date() else f"el {local:%d-%m} a las {local:%H:%M}"
    origin = ", según SoloTodo" if source == "solotodo" else ""
    return f"Precio visto {when} ({lag} antes de este aviso){origin}"


def active_event(windows: List[EventWindow], mode: str = "auto", now: Optional[datetime] = None) -> Optional[str]:
    """
    Nombre del evento activo, o None. mode: 'auto' (según ventanas), 'on' (siempre), 'off' (nunca).
    """
    mode = (mode or "auto").strip().lower()
    if mode == "off":
        return None
    if mode == "on":
        return "Modo evento manual"
    today = (now or chile_now()).date()
    for w in windows:
        if w.contains(today):
            return w.name
    return None
