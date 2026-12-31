"""
Interpretación de lo que se escribe en el buscador, para el catálogo guardado y para la búsqueda en vivo.

- Los números cuentan: "playstation 5" no es "PlayStation 4".
- Las formas de escribir lo mismo se encuentran entre sí: "ps5" = "playstation 5", "iphone 16" = "iPhone16".
- El producto va antes que sus accesorios: "notebook lenovo" no parte por una batería de notebook Lenovo.
"""

from functools import lru_cache
import re
import unicodedata
from typing import Any, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

MAX_WORDS = 8
MIN_PREFIX_LEN = 4           # con 3 letras o menos la palabra va completa: "cat" no es "catre"
NUMBER_PREFIX_LEN = 3        # "4070" encuentra "4070Ti", pero "5" no encuentra "512"
HEAD_POSITION = 2            # el producto se nombra en las primeras palabras: "Consola Sony PlayStation 5"

PRODUCT, MENTION, ACCESSORY = 0, 1, 2   # orden de los resultados

# Una forma de decir una palabra: partes seguidas en el título, y si la última puede continuar ("notebook" → "notebooks")
Pattern = Tuple[Tuple[str, ...], bool]


class Term(NamedTuple):
    patterns: Tuple[Pattern, ...]   # basta una
    is_number: bool


_STOPWORDS = {"de", "del", "la", "las", "el", "los", "en", "con", "para", "por", "y", "o", "a", "un", "una"}
_SYNONYMS = {
    "tv": "televisor", "televisor": "tv", "notebook": "laptop", "laptop": "notebook",
    "celular": "smartphone", "smartphone": "celular",
}
_ACCESSORIES = {
    "funda", "carcasa", "case", "cover", "estuche", "lamina", "mica", "vidrio", "cable", "adaptador", "correa",
    "protector", "cargador", "soporte", "bolso", "mochila", "maletin", "cooler", "tinta", "toner", "cartucho",
    "repuesto", "bateria", "skin", "holder", "portacelular", "sticker", "hub", "docking",
    "para", "compatible", "p",      # "teclado para...", "control compatible con...", "bateria p/ notebook"
}


def normalize(text: Any) -> str:
    """Minúsculas y sin tildes, para que 'cafe' encuentre 'Café'."""
    decomposed = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def tokens(text: Any) -> List[str]:
    return re.findall(r"[a-z0-9]+", normalize(text))


def _singular(word: str) -> str:
    if len(word) < 5 or word[0].isdigit() or word.endswith("ss"):
        return word
    if len(word) > 6 and word.endswith(("ores", "ales", "ones", "eles", "enes", "ades", "ines")):
        return word[:-2]
    return word[:-1] if word.endswith("s") else word


def _pattern(*parts: str) -> Pattern:
    """Un número corto va exacto ("iphone 1" no es "iPhone 12"); una palabra larga puede continuar."""
    last = parts[-1]
    digits = re.search(r"\d+$", last)
    return parts, len(digits.group()) >= NUMBER_PREFIX_LEN if digits else len(last) >= MIN_PREFIX_LEN


def _joined(a: str, b: str) -> List[Pattern]:
    """'iphone' + '16' también se escribe 'iphone16', '16' + 'gb' es '16gb' y 'playstation' + '5' es 'ps5'."""
    if not (a.isalpha() and b[0].isdigit() or a.isdigit() and b.isalpha()):
        return []
    forms = [_pattern(a + b)]
    if a in ("playstation", "play"):
        forms.append(_pattern("ps" + b))
    return forms


def _split(word: str) -> List[Pattern]:
    """Lo contrario: 'ps5' también se escribe 'ps 5' o 'playstation 5'."""
    m = re.fullmatch(r"([a-z]+)(\d[a-z0-9]*)|(\d+)([a-z]+)", word)
    if not m:
        return []
    a, b = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    forms = [_pattern(a, b)]
    if a == "ps":
        forms.append(_pattern("playstation", b))
    elif a in ("playstation", "play"):
        forms.append(_pattern("ps" + b))
    return forms


def parse_query(query: Any, typing: bool = False) -> List[Term]:
    """
    Lo que debe estar en el título: todos los términos, cada uno en cualquiera de sus formas.
    Con `typing` la última palabra puede estar a medio escribir ("ip" → "ipad").
    """
    written = tokens(query)
    words = ([w for w in written if w not in _STOPWORDS] or written)[:MAX_WORDS]
    terms = []
    for i, word in enumerate(words):
        patterns = [_pattern(_singular(word))]
        if typing and i == len(words) - 1:
            patterns = [((word,), True)]
        if _singular(word) in _SYNONYMS:
            patterns.append(_pattern(_SYNONYMS[_singular(word)]))
        patterns += _split(word)
        if i:
            patterns += _joined(words[i - 1], word)
        if i + 1 < len(words):
            patterns += _joined(word, words[i + 1])
        terms.append(Term(tuple(dict.fromkeys(patterns)), any(ch.isdigit() for ch in word)))
    return terms


def fts_expression(terms: Sequence[Term]) -> str:
    """Los términos en la sintaxis de búsqueda de texto de SQLite (FTS5)."""
    def one(pattern: Pattern) -> str:
        parts, continues = pattern
        return f'"{" ".join(parts)}"' + ("*" if continues else "")

    return " AND ".join(f"({' OR '.join(one(p) for p in term.patterns)})" for term in terms)


def _position(words: Sequence[str], term: Term) -> Optional[int]:
    found = []
    for parts, continues in term.patterns:
        n = len(parts)
        for i in range(len(words) - n + 1):
            last = words[i + n - 1]
            if tuple(words[i:i + n - 1]) == parts[:-1] and (last.startswith(parts[-1]) if continues else last == parts[-1]):
                found.append(i)
                break
    return min(found) if found else None


def relevance(title: Any, terms: Sequence[Term], asked: Iterable[str] = ()) -> Optional[int]:
    """
    PRODUCT si el título parte por lo buscado, MENTION si lo nombra más adelante, ACCESSORY si es algo para lo
    buscado ("Funda iPhone 16") y None si no calza. `asked`: palabras escritas, para no castigar a quien busca la funda.
    """
    words = tokens(title)
    positions = [_position(words, t) for t in terms]
    if not positions or None in positions:
        return None
    wanted: Set[str] = {_singular(w) for w in asked}
    before = {_singular(w) for w in words[:max(positions)]}
    if (before & _ACCESSORIES) - wanted:
        return ACCESSORY
    return PRODUCT if positions[0] <= HEAD_POSITION else MENTION


@lru_cache(maxsize=2048)
def watch_pattern(keyword: str) -> str:
    """
    Expresión regular con que una palabra vigilada calza con un título (ver `watch_text`): palabras completas y en
    orden, con a lo más una entre medio. Buscándola por pedazos, "ps5" calzaba con "FPS50", "levis" con "televisores"
    y "cat" con "Cat6". La página usa la misma expresión.
    """
    words = tokens(watch_text(keyword))
    if not words:
        return r"(?!)"
    out = r"(?:^|[^a-z0-9])"
    for i, word in enumerate(words):
        if word.isalpha() and len(word) >= MIN_PREFIX_LEN:
            out += _singular(word) + r"(?:e?s)?"
        else:
            out += word
        if i + 1 < len(words):
            touching = word[-1].isalpha() != words[i + 1][0].isalpha()     # "iphone16", "2tb"
            between = r"[^a-z0-9]+(?:[a-z0-9]+[^a-z0-9]+)?"
            out += f"(?:{between})?" if touching else f"(?:{between})"
        elif word[-1].isdigit():
            digits = len(re.search(r"\d+$", word).group())
            out += r"(?![0-9])" if digits >= NUMBER_PREFIX_LEN else r"(?![a-z0-9])"
        else:
            out += r"(?![a-z])" if len(word) >= MIN_PREFIX_LEN else r"(?![a-z0-9])"
    return out


def watch_text(text: Any) -> str:
    """Título o palabra vigilada sin tildes, mayúsculas ni apóstrofos: "Levi's" es "levis"."""
    return re.sub(r"['’`´]", "", normalize(text))


def watches(keyword: str, text: str) -> bool:
    """Si una palabra vigilada nombra lo que dice el título (`text` ya pasado por `watch_text`)."""
    return re.search(watch_pattern(keyword), text) is not None


def loosely_matches(title: Any, terms: Sequence[Term]) -> bool:
    """Para lo que devuelve el buscador de una tienda: todos los números y al menos la mitad de las palabras."""
    words = tokens(title)
    if any(t.is_number and _position(words, t) is None for t in terms):
        return False
    plain = [t for t in terms if not t.is_number]
    hits = sum(1 for t in plain if _position(words, t) is not None)
    return bool(terms) and hits >= (len(plain) + 1) // 2
