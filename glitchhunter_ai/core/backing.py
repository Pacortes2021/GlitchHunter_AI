"""
Respaldo de una publicación: contra qué se comprobó que el precio de verdad bajó.

El "antes" que declara la tienda no es respaldo. Lo es nuestro propio historial (precio habitual de los 30 días
previos, visto al menos una semana, o tres días si conocemos el producto hace poco) o la otra tienda más barata que
vende el mismo producto.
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
    Retorna {'price', 'days', 'seen'} o None con menos de 3 lecturas previas. `days` va desde la primera lectura;
    `seen` son los días que de verdad estuvo a ese precio o más: un alza de dos días no es un precio habitual.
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
    seen = 0.0
    for i, ((at, value), end) in enumerate(zip(points, ends)):
        if value < price * 0.98:
            continue
        gap = (end - at).total_seconds() / 86400.0
        # Si la lectura siguiente también está a ese precio, se mantuvo entre las dos aunque pasaran semanas
        kept = i + 1 < len(points) and points[i + 1][1] >= price * 0.98
        seen += gap if kept else min(gap, MAX_HOLD_DAYS)
    return {"price": round(price, 2), "days": (until - points[0][0]).total_seconds() / 86400.0, "seen": seen}


def _spell_start(points: List[Tuple[datetime, float]], best: float) -> int:
    """Desde qué lectura está al precio `best` (con 2% de margen). `points` = (fecha, precio) en orden."""
    start = len(points)
    while start > 0 and abs(points[start - 1][1] - best) <= best * 0.02:
        start -= 1
    return start


def usual_before_drop(samples: Iterable[Tuple[Any, Any]], best: float, until: datetime) -> Optional[Dict[str, Any]]:
    """
    Precio habitual antes de que quedara en `best`, con `since`: cuándo bajó. Los días que ya lleva rebajado no cuentan
    como precio habitual: si no, una baja de hace una semana dejaba de serlo. Si no estuvo más caro en los últimos
    HISTORY_WINDOW_DAYS, es el habitual hasta `until` y `since` queda en None.
    """
    points = [(at, float(price)) for price, raw in samples
              if price and float(price) > 0 and (at := parse_utc(raw)) is not None and at < until]
    window = timedelta(days=HISTORY_WINDOW_DAYS)
    start = _spell_start(points, best)
    since = points[start][0] if start < len(points) else until
    if start and until - since <= window:
        usual = usual_price([(price, at.isoformat()) for at, price in points[:start] if at >= since - window], since)
        if usual:
            return {**usual, "since": since}
    usual = usual_price([(price, at.isoformat()) for at, price in points if at >= until - window], until)
    return {**usual, "since": None} if usual else None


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


STORY_WINDOW_DAYS = 90
STORY_MIN_DROP = 10.0       # % bajo su precio habitual para decir que de verdad bajó
STORY_FLAT_DAYS = 7.0       # desde aquí, un precio que no cambia no es una rebaja


LAP_MAX_GAP_HOURS = 12.0   # sin una vuelta completa en este tiempo, el tramo deja de estar cubierto


def covered_sweep(store_id: str, discount_pct: float, seller: Any) -> Optional[str]:
    """
    Recorrido por descuento que lee completo ese tramo (scrapers/direct_reader.py). Solo Paris: las demás tiendas se leen
    enteras, con o sin rebaja, y ahí responde el historial. Entre 40% y 60%, solo lo que vende la propia tienda.
    """
    if store_id != "paris":
        return None
    if discount_pct >= 60.0:
        return "70" if discount_pct >= 70.0 else "60"
    return "propio" if discount_pct >= 40.0 and str(seller or "").strip().lower() == "paris" else None


def price_story(samples: Iterable[Tuple[Any, Any]], best: float, now: datetime) -> Dict[str, Any]:
    """
    Qué dice nuestro historial de un precio que la tienda anuncia rebajado. `samples` = (precio, fecha) en orden.
    Retorna {'kind', 'since', 'days', 'usual', 'drop_pct'}:
    - 'real': en los últimos 30 días bajó STORY_MIN_DROP % o más desde su precio habitual;
    - 'flat': lleva STORY_FLAT_DAYS o más a este precio, o antes estuvo igual o más barato;
    - 'new': lo conocemos hace muy poco para saberlo.
    """
    points = [(at, float(price)) for price, raw in samples
              if price and float(price) > 0 and (at := parse_utc(raw)) is not None and at <= now]
    start = _spell_start(points, best)
    since = points[start][0] if start < len(points) else now
    days = (now - since).total_seconds() / 86400.0
    story: Dict[str, Any] = {"kind": "new", "since": since, "days": round(days, 1), "usual": None, "drop_pct": None}
    before = points[:start]
    if before:
        # Solo lo inmediatamente anterior: hace tres meses pudo estar a otro precio de temporada
        recent = [(price, at.isoformat()) for at, price in before if at >= since - timedelta(days=HISTORY_WINDOW_DAYS)]
        usual = usual_price(recent, since)
        if usual and usual["days"] >= 1.0:
            drop = (usual["price"] - best) / usual["price"] * 100.0
            story["usual"], story["drop_pct"] = usual["price"], round(max(0.0, drop), 1)
            story["kind"] = "real" if drop >= STORY_MIN_DROP and days <= HISTORY_WINDOW_DAYS else "flat"
    if days >= STORY_FLAT_DAYS and story["kind"] == "new":
        story["kind"] = "flat"
    return story
