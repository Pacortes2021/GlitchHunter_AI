"""
Cliente HTTP Stealth con evasión de bloqueos Cloudflare / Akamai / DataDome
utilizando curl_cffi para suplantación de huella TLS (JA3/JA4) y HTTP/2 de Chrome.
"""
import logging
import threading
import urllib.parse
from typing import Optional, Dict, Any

logger = logging.getLogger("GlitchHunter.StealthClient")

# Intentar importar curl_cffi para máxima evasión anti-bot y requests como fallback
_CURL_CFFI_AVAILABLE = False
try:
    from curl_cffi import requests as curl_requests
    _CURL_CFFI_AVAILABLE = True
except ImportError:
    curl_requests = None
    _CURL_CFFI_AVAILABLE = False

try:
    import requests as std_requests
except ImportError:
    std_requests = None

DEFAULT_CHROME_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "es-CL,es;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Cache-Control": "max-age=0",
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"macOS"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}


def _is_timeout(exc: Exception) -> bool:
    """Tiempo de espera agotado (curl 28 / Timeout): la tienda está lenta o nos está frenando."""
    text = str(exc).lower()
    return "timed out" in text or "curl: (28)" in text or "timeout" in type(exc).__name__.lower()


def _is_bad_encoding(exc: Exception) -> bool:
    """El servidor declara una compresión que no existe (Wei envía "content-encoding: utf-8")."""
    return "curl: (61)" in str(exc)


class StealthHTTPClient:
    """Cliente HTTP sigiloso para scraping en retail con bypass TLS."""

    def __init__(self, impersonate: str = "chrome124", timeout: int = 12):
        self.impersonate = impersonate
        self.timeout = timeout
        self.use_curl_cffi = _CURL_CFFI_AVAILABLE
        # Una sesión por hilo: las sesiones de curl_cffi/requests no son seguras entre hilos,
        # y el escaneo directo consulta varias tiendas en paralelo.
        self._local = threading.local()
        self._bad_encoding_hosts: set = set()   # curl no puede leerlos: van directo a requests
        self._init_session()

    @property
    def _session(self):
        if not hasattr(self._local, "session"):
            self._init_session()
        return self._local.session

    @_session.setter
    def _session(self, session):
        self._local.session = session   # reemplaza la sesión del hilo actual

    def _init_session(self):
        if self.use_curl_cffi and curl_requests is not None:
            session = curl_requests.Session(impersonate=self.impersonate)
            session.headers.update(DEFAULT_CHROME_HEADERS)
            logger.debug("StealthHTTPClient inicializado con curl_cffi (impersonate=%s)", self.impersonate)
        elif std_requests is not None:
            session = std_requests.Session()
            session.headers.update(DEFAULT_CHROME_HEADERS)
            logger.warning("curl_cffi no disponible; usando requests estándar con cabeceras Chrome emuladas.")
        else:
            session = None
            logger.error("Ni curl_cffi ni requests estándar se encuentran disponibles.")
        self._local.session = session

    def get(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: Optional[int] = None, **kwargs) -> Any:
        merged_headers = dict(DEFAULT_CHROME_HEADERS)
        if headers:
            merged_headers.update(headers)
        
        req_timeout = timeout or self.timeout

        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host in self._bad_encoding_hosts and std_requests is not None:
            return std_requests.get(url, headers=merged_headers, timeout=req_timeout, **kwargs)

        if self.use_curl_cffi and curl_requests is not None:
            try:
                return self._session.get(url, headers=merged_headers, timeout=req_timeout, impersonate=self.impersonate, **kwargs)
            except Exception as e:
                # Una tienda lenta no se reintenta ni se consulta con otro cliente: reintentar duplica la
                # carga sobre un sitio que ya va lento, y el cliente de respaldo (sin huella de navegador)
                # recibe páginas sin productos que se confundían con un bloqueo y pausaban la tienda.
                # El error sube al lector, que espacia sus visitas a esa tienda.
                if _is_timeout(e):
                    logger.debug("Tiempo agotado en get(%s): %s", url, e)
                    raise
                if _is_bad_encoding(e) and std_requests is not None:
                    self._bad_encoding_hosts.add(host)
                    logger.info("%s declara una compresión inválida: se lee con requests estándar.", host)
                    return std_requests.get(url, headers=merged_headers, timeout=req_timeout, **kwargs)
                logger.warning("Fallo en sesión curl_cffi; reintentando petición directa get(%s): %s", url, e)
                try:
                    return curl_requests.get(url, headers=merged_headers, timeout=req_timeout, impersonate=self.impersonate, **kwargs)
                except Exception as e2:
                    if std_requests is not None:
                        logger.warning("Fallo en curl_requests directo; fallback a requests estándar get(%s): %s", url, e2)
                        return std_requests.get(url, headers=merged_headers, timeout=req_timeout, **kwargs)
                    raise
        else:
            if self._session is not None:
                return self._session.get(url, headers=merged_headers, timeout=req_timeout, **kwargs)
            elif std_requests is not None:
                return std_requests.get(url, headers=merged_headers, timeout=req_timeout, **kwargs)
            raise RuntimeError("No hay cliente HTTP disponible para ejecutar la petición GET.")

    def post(self, url: str, data: Any = None, json: Any = None, headers: Optional[Dict[str, str]] = None, timeout: Optional[int] = None, **kwargs) -> Any:
        merged_headers = dict(DEFAULT_CHROME_HEADERS)
        if headers:
            merged_headers.update(headers)
            
        req_timeout = timeout or self.timeout

        if self.use_curl_cffi and curl_requests is not None:
            try:
                return self._session.post(url, data=data, json=json, headers=merged_headers, timeout=req_timeout, impersonate=self.impersonate, **kwargs)
            except Exception as e:
                # Una tienda lenta no se reintenta ni se consulta con otro cliente: reintentar duplica la
                # carga sobre un sitio que ya va lento, y el cliente de respaldo (sin huella de navegador)
                # recibe páginas sin productos que se confundían con un bloqueo y pausaban la tienda.
                # El error sube al lector, que espacia sus visitas a esa tienda.
                if _is_timeout(e):
                    logger.debug("Tiempo agotado en post(%s): %s", url, e)
                    raise
                logger.warning("Fallo en sesión curl_cffi; reintentando petición directa post(%s): %s", url, e)
                try:
                    return curl_requests.post(url, data=data, json=json, headers=merged_headers, timeout=req_timeout, impersonate=self.impersonate, **kwargs)
                except Exception as e2:
                    if std_requests is not None:
                        logger.warning("Fallo en curl_requests directo; fallback a requests estándar post(%s): %s", url, e2)
                        return std_requests.post(url, data=data, json=json, headers=merged_headers, timeout=req_timeout, **kwargs)
                    raise
        else:
            if self._session is not None:
                return self._session.post(url, data=data, json=json, headers=merged_headers, timeout=req_timeout, **kwargs)
            elif std_requests is not None:
                return std_requests.post(url, data=data, json=json, headers=merged_headers, timeout=req_timeout, **kwargs)
            raise RuntimeError("No hay cliente HTTP disponible para ejecutar la petición POST.")


# Instancia singleton para reuso en toda la suite de scrapers
default_stealth_client = StealthHTTPClient()
