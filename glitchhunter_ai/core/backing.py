"""
Respaldo de una publicación: contra qué se comprobó que el precio de verdad bajó.

El "antes" que declara la tienda no es respaldo. Lo es nuestro propio historial (precio habitual de los 30 días
previos, visto al menos una semana) o la otra tienda más barata que vende el mismo producto.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

HISTORY_WINDOW_DAYS = 30
# Una lectura representa el precio hasta la siguiente, pero no más que esto si dejamos de ver el producto
MAX_HOLD_DAYS = 3.0
MIN_HIGH_HOURS = 6.0   # el historial guarda una muestra cada 12 h si el precio no cambia


def parse_utc(raw: Any) -> Optional[datetime]:
    """Fecha en UTC sin zona, desde los formatos que guarda la base ('2026-12-30 10:00:00' o ISO con zona)."""
    try:
        dt = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo is not None else dt


def usual_price(samples: Iterable[Tuple[Any, Any]], until: datetime) -> Optional[Dict[str, float]]:
    """
    Precio habitual hasta `until`: la mediana según el tiempo que duró cada precio, no según cuántas veces se
    leyó (un precio que cambia mucho deja más muestras). `samples` = (precio, fecha) en orden cronológico.
    Retorna {'price', 'days'} o None con menos de 3 lecturas previas.
    """
    points: List[Tuple[datetime, float]] = []
    for price, raw in samples:
        at = parse_utc(raw)
        if at is not None and at < until and price and float(price) > 0:
            points.append((at, float(price)))
    if len(points) < 3:
        return None
    ends = [at for at, _ in points[1:]] + [until]
    held = sorted(
        (price, min((end - at).total_seconds() / 86400.0, MAX_HOLD_DAYS)) for (at, price), end in zip(points, ends)
    )
    half, acc = sum(d for _, d in held) / 2.0, 0.0
    price = held[-1][0]
    for value, days in held:
        acc += days
        if acc >= half:
            price = value
            break
    return {"price": round(price, 2), "days": (until - points[0][0]).total_seconds() / 86400.0}


def last_sustained_high(samples: Iterable[Tuple[Any, Any]], threshold: float) -> Optional[datetime]:
    """
    Última vez que el precio estuvo en `threshold` o más de forma sostenida: dos lecturas seguidas separadas por
    MIN_HIGH_HOURS. Una lectura alta suelta no es un alza: a veces la tienda responde sin el precio con tarjeta.
    """
    start: Optional[datetime] = None
    found: Optional[datetime] = None
    for price, raw in samples:
        at = parse_utc(raw)
        if at is None:
            continue
        if float(price or 0) < threshold:
            start = None
            continue
        start = start or at
        if (at - start).total_seconds() >= MIN_HIGH_HOURS * 3600.0:
            found = at
    return found


def history_start(until: datetime) -> str:
    return (until - timedelta(days=HISTORY_WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")


def is_backed(best: float, reference: Optional[float]) -> bool:
    """True si `best` está bastante bajo un precio de referencia real."""
    from glitchhunter_ai.config import BACKED_MIN_DISCOUNT, BACKED_MIN_SAVINGS_CLP

    if not reference or best <= 0:
        return False
    savings = float(reference) - best
    return savings >= BACKED_MIN_SAVINGS_CLP and savings / float(reference) * 100.0 >= BACKED_MIN_DISCOUNT
