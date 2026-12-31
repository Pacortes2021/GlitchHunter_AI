"""
Extractor de Código de Modelo para Retail Chileno.
Permite identificar con alta precisión el modelo exacto del producto (televisores,
procesadores, tarjetas de video, consolas, smartphones y laptops) para evitar
comparaciones erróneas entre variantes de hardware o capacidades distintas.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

# Patrones regex de alta especificidad para hardware tecnológico
MODEL_PATTERNS = [
    # 1. Televisores Samsung (ej: QN65S90C, UN55CU7000)
    re.compile(r"\b(QN\d{2}[A-Za-z0-9]+)\b", re.IGNORECASE),
    re.compile(r"\b(UN\d{2}[A-Za-z0-9]+)\b", re.IGNORECASE),

    # 2. Televisores LG (ej: OLED55C3PSA, 65QNED80SRA, 55UR7800PSB)
    re.compile(r"\b(OLED\d{2}[A-Za-z0-9]+)\b", re.IGNORECASE),
    re.compile(r"\b(\d{2}[A-Za-z]{2,4}\d{3,4}[A-Za-z0-9]*)\b", re.IGNORECASE),

    # 3. Tarjetas de Video NVIDIA / AMD
    re.compile(r"\b(RTX\s*\d{4}(?:\s*(?:Super|Ti|SUPER|TI))?)\b", re.IGNORECASE),
    re.compile(r"\b(RX\s*\d{4}(?:\s*XTX|\s*XT)?)\b", re.IGNORECASE),

    # 4. Procesadores AMD / Intel (solo válidos si el producto ES el procesador, ver HOST_DEVICE_KEYWORDS)
    #    Apple M1-M4 no se usa: no se vende suelto y aparece en MacBook, iPad, iMac y Mac mini.
    re.compile(r"\b(Ryzen\s*[3579]\s*\d{4}[A-Za-z]*(?:\s*3D)?)\b", re.IGNORECASE),
    re.compile(r"\b(i[3579]-?\d{4,5}[A-Za-z]*)\b", re.IGNORECASE),

    # 5. Audio Profesional / Cancelación de Ruido (Sony WH-1000XM5, WF-1000XM4)
    re.compile(r"\b([Ww][HhFf]-\d{3,4}[A-Za-z0-9]+)\b", re.IGNORECASE),

    # 6. Smartphones Samsung / Apple
    re.compile(r"\b(SM-[A-Za-z]\d{3}[A-Za-z0-9]*)\b", re.IGNORECASE),
    # iPhone solo junto a su capacidad (ej: "iPhone 15 Pro 256GB"): sin ella, 128GB y 1TB tendrían la misma mediana
    re.compile(r"\b(iPhone\s*1[1-9](?:\s*(?:Pro(?:\s*Max)?|Plus|Mini|Air|e))?)\b(?:(?!\d+\s*(?:GB|TB)).){0,40}?(\d{2,4}\s*(?:GB|TB))", re.IGNORECASE),

    # 7. Consolas: "PlayStation 5" / "Xbox Series X" son nombres de línea, no de modelo (aparecen en
    #    controles, juegos y ediciones distintas), por lo que no se usan para comparar precios.

    # 8. Códigos de parte explícitos entre corchetes: [A0DH7LA], [QN65S90C], etc.
    re.compile(r"\[([A-Za-z0-9\-]{4,15})\]"),

    # 9. Monitores y Laptops específicas (ej: AW3423DWF, 14-FB0004LA), evitando códigos de unidad/estándar
    re.compile(
        r"\b(?!(?:DDR|PCI|USB|LED|OLED|QLED|UHD|FHD|RGB|FPS|DPI|SPF|ISO|SKU|MOD|VER|REV|ATX)\d)"
        r"([A-Za-z]{1,4}\d{2,4}(?!\s*(?:ML|MG|GR|KG|CM|MM|OZ|LB|HZ|GB|TB|MB)\b)[A-Za-z0-9\-]{2,10})\b",
        re.IGNORECASE,
    ),
]

IGNORED_TAG_KEYWORDS = {
    "pro", "max", "slim", "plus", "mini", "oled", "uhd", "test", "demo",
    "reacondicionado", "refurbished", "outlet", "oferta", "cyber", "cyberday",
    "nuevo", "pack", "combo", "promo", "envio", "gratis", "despacho",
    "original", "garantia", "cuotas", "sin interes", "open box", "segunda seleccion",
}

IGNORED_TAG_PREFIXES = ("test-", "demo-", "pack-", "promo-")

# Códigos de chip (GPU / CPU) que identifican un componente, no el producto completo
COMPONENT_CODE_RE = re.compile(r"^(rtx|gtx|rx|ryzen|i[3579])", re.IGNORECASE)

# Si el título describe un equipo que CONTIENE el chip, el código del chip no identifica el producto:
# un notebook con RTX 4060 no vale lo mismo que una tarjeta de video RTX 4060.
HOST_DEVICE_KEYWORDS = (
    "notebook", "laptop", "portatil", "portátil", "computador", "pc gamer", "pc gaming",
    "all in one", "all-in-one", "desktop", "torre", "macbook", "imac", "mac mini",
    "ipad", "tablet", "consola", "mini pc",
)


CHIPSET_CODE_RE = re.compile(r"^(?:[ABHQWXZ]\d{3}[A-Z]?|TRX\d{2})(?:-[A-Z0-9]{1,2})?$", re.IGNORECASE)
# Velocidades WiFi (AX3000, AC1900, BE6500): son un estándar, no un modelo
WIFI_CLASS_RE = re.compile(r"^(?:AX|AC|BE|AXE)\d{3,5}$", re.IGNORECASE)
_FOOTWEAR_RE = re.compile(r"\b(?:zapatillas?|zapatos?|botas?|botines?|sandalias?|poleras?|pantal[oó]n(?:es)?)\b", re.IGNORECASE)
MOTHERBOARD_RE = re.compile(r"\bplacas?\s+(?:madre|base)|\bmother\s*board|\bmainboard|\bAM[45]\b|\bLGA\s*\d{4}", re.IGNORECASE)


def normalize_model_code(code: str) -> str:
    """Forma canónica para comparar códigos: minúsculas, sin espacios ni guiones."""
    return re.sub(r"[^a-z0-9]", "", (code or "").lower())


# Un repuesto o un servicio lleva en su título el modelo del equipo al que sirve
_PART_RE = re.compile(
    r"\b(?:repuestos?|visita|conexi[oó]n\s+refrigerador|instalaci[oó]n|servicio|garant[ií]a\s+extendida|fusible|plato\s+giratorio|"
    r"balc[oó]n|filtro|manilla|bisagra|burlete|goma|motor|bomba|tarjeta\s+electr[oó]nica|placa\s+electr[oó]nica|perilla|"
    r"control\s+remoto|cargador|adaptador|soporte|funda|carcasa|l[aá]mina|mica|bater[ií]a|toner|t[oó]ner|cartucho|tinta|"
    r"compatible|para\s+(?:notebook|refrigerador|lavadora|microondas|televisor|monitor))\b", re.IGNORECASE)
_BUNDLE_RE = re.compile(r"\b(?:kit|pack|combo|set)\b|\s\+\s", re.IGNORECASE)
_SCREEN_RE = re.compile(r"\b(\d{2}(?:[.,]\d)?)\s*(?:\"|”|“|″|''|’’|´´|pulgadas?\b|pulg\b|inch\b)", re.IGNORECASE)
_LEADING_SIZE_RE = re.compile(r"^\s*(?:(?:smart|tv|led|qled|oled|monitor|televisor|gamer|uhd|4k)\s+)*(\d{2})\s", re.IGNORECASE)
_SCREEN_PRODUCT_RE = re.compile(r"\b(?:tv|televisor|smart\s*tv|monitor|qled|oled|uhd)\b", re.IGNORECASE)
# "1.92TB" (y "1.92T", sin la B) son 1.920 GB; "1.024 GB" lleva separador de miles
_CAPACITY_RE = re.compile(r"(?<![\d.,])(?:(\d[.,]\d{3}|\d{1,4}(?:[.,]\d{1,2})?)\s*(GB|TB)|(\d[.,]\d{1,2})\s*(T))\b", re.IGNORECASE)
_LITERS_RE = re.compile(r"\b(\d{2,3})\s*(?:L|lts?|litros)\b", re.IGNORECASE)


# Número del procesador: "Core Ultra 5 225U" -> 225u, "i5-1334U" -> 1334u, "Ryzen 5 7520U" -> 7520u
_CPU_RE = re.compile(
    r"(?:\bi[3579]|\bcore(?:\s*\(?tm\)?|™)?\s*(?:ultra\s*)?[3579]|\bultra\s*[3579]|\b(?:cu|u|r)[3579]|"
    r"\bryzen(?:\s*\(?tm\)?|™)?\s*(?:ai\s*)?(?:max\+?\s*)?[3579](?:\s*pro)?|\bceleron|\bpentium|\bathlon(?:\s*(?:silver|gold))?)"
    r"[\s\-,™®]*(?!(?:128|256|512|1000|1024|2000|2048)\b)(n?\d{3,5}(?:hx3d|x3d|hx|hs|hq|hk|kf|g\d|[uhpvkftxcye])?)\b(?!\s*(?:gb|tb|mb)\b)", re.IGNORECASE)
_RAM_RE = re.compile(r"\b(\d{1,3})\s*GB\s*(?:de\s+)?(?:RAM|LP?DDR\d)|\bRAM\s*(?:de\s+)?(\d{1,3})\s*GB", re.IGNORECASE)
# "RTX A1000" es la tarjeta de video de una estación de trabajo, no su modelo
_GPU_BEFORE_RE = re.compile(r"\b(?:rtx|gtx|quadro|radeon|arc)\s*$", re.IGNORECASE)


def _capacity_gb(number: str, unit: str) -> float:
    if re.fullmatch(r"\d[.,]\d{3}", number):
        return float(re.sub(r"[.,]", "", number))
    return float(number.replace(",", ".")) * (1000 if unit.upper().startswith("T") else 1)


def product_specs(title: str) -> Dict[str, Any]:
    """Lo que distingue a dos productos con el mismo código de serie: tamaño, capacidad y qué clase de artículo es."""
    t = title or ""
    screen = None
    if _SCREEN_PRODUCT_RE.search(t):
        m = _SCREEN_RE.search(t) or _LEADING_SIZE_RE.search(t)
        screen = round(float(m.group(1).replace(",", "."))) if m else None
    sizes = [_capacity_gb(a or b, u or v) for a, u, b, v in _CAPACITY_RE.findall(t)]
    liters = _LITERS_RE.search(t)
    host = _is_host_device(t)
    cpu, ram = (_CPU_RE.search(t), _RAM_RE.search(t)) if host else (None, None)
    return {
        "screen": screen,
        "capacity": int(max(sizes)) if sizes else None,
        "liters": int(liters.group(1)) if liters else None,
        "part": bool(_PART_RE.search(t)),
        "host": host,
        "cpu": cpu.group(1).lower() if cpu else None,
        "ram": int(ram.group(1) or ram.group(2)) if ram else None,
        "bundle": bool(_BUNDLE_RE.search(t)),
    }


def specs_key(title: str) -> str:
    """Firma corta de las características, para no compartir una referencia guardada entre variantes."""
    s = product_specs(title)
    return "-".join(str(s[k] or "") for k in ("screen", "capacity", "liters", "cpu", "ram")) + "-" + "".join(
        k[0] for k in ("part", "host", "bundle") if s[k])


def comparable_products(title: str, other: str) -> bool:
    """
    True si dos títulos con el mismo código pueden ser el mismo producto. "U8000H" es una serie de televisores
    (43" a 85"), "PC14250" es una serie de notebooks con distintos procesadores, y el servicio de instalación o un
    fusible llevan el código del refrigerador o microondas.
    """
    a, b = product_specs(title), product_specs(other)
    if a["part"] != b["part"] or a["host"] != b["host"]:
        return False
    if a["bundle"] and not b["bundle"]:
        return False   # un pack vale más que el producto suelto, y al revés no hay riesgo de falsa oferta
    if any(a[key] and b[key] and a[key] != b[key] for key in ("cpu", "ram")):
        return False
    for key in ("screen", "capacity"):
        if a[key] and b[key]:
            # 1000 GB y 1024 GB, o 15.6" y 16", son lo mismo dicho de dos maneras
            if abs(a[key] - b[key]) > max(1, a[key] * 0.03):
                return False
    return not (a["liters"] and b["liters"] and abs(a["liters"] - b["liters"]) > max(5, a["liters"] * 0.1))


def _is_host_device(title: str) -> bool:
    t = title.lower()
    return any(re.search(rf"\b{re.escape(k)}\b", t) for k in HOST_DEVICE_KEYWORDS)


def extract_model_code(title: str) -> Optional[str]:
    """
    Extrae el código o identificador de modelo estricto de un título de producto.
    Si el título no contiene un código de modelo reconocible, retorna None
    para evitar agrupaciones erróneas o aproximaciones imprecisas.
    """
    if not title or not isinstance(title, str):
        return None

    clean_title = title.strip()
    is_host = _is_host_device(clean_title)
    for pattern in MODEL_PATTERNS:
        for match in pattern.finditer(clean_title):
            code = match.group(1).strip().strip("-")
            if match.lastindex and match.lastindex >= 2:
                # Patrones con capacidad (iPhone): "iPhone 15 Pro" + "256GB"
                capacity = re.sub(r"\s+", "", match.group(2)).upper()
                code = f"{code} {capacity}"
            lower = code.lower().strip("-")
            # Descartar si el código resultante es demasiado genérico, un tag de marketing o test
            if len(code) < 3 or lower in IGNORED_TAG_KEYWORDS:
                continue
            if any(lower.startswith(p) for p in IGNORED_TAG_PREFIXES):
                continue
            # Un chip dentro de un equipo (notebook, PC, consola) no identifica el equipo
            if is_host and (COMPONENT_CODE_RE.match(normalize_model_code(code)) or _GPU_BEFORE_RE.search(clean_title[:match.start(1)])):
                continue
            # "X870E" o "B650M" es el chipset: lo comparten decenas de placas madre de precios muy distintos
            if WIFI_CLASS_RE.match(code) or _FOOTWEAR_RE.search(clean_title):
                continue
            if CHIPSET_CODE_RE.match(code) and MOTHERBOARD_RE.search(clean_title):
                continue
            # Para códigos entre corchetes, exigir que tengan tanto letras como números
            # (evita falsos positivos como [REACONDICIONADO] o [OFERTA])
            if "[" in pattern.pattern:
                has_digit = any(c.isdigit() for c in code)
                has_alpha = any(c.isalpha() for c in code)
                if not (has_digit and has_alpha):
                    continue
            return code

    return None
