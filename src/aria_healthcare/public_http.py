"""Bounded, read-only JSON access to fixed public biomedical API origins."""
from __future__ import annotations

import os
import ssl
import sys
import threading
import time
from pathlib import Path
import urllib.error
import urllib.request

from .pubmed import NoRedirect

MAX_RESPONSE = 4_000_000
USER_AGENT = "AriaHealthcare/0.1.0"


class PublicJsonClient:
    """GET-only client pinned to one HTTPS origin, with bounded retries and no redirects."""

    source_name = "Public source"

    def __init__(self, *, enabled=False, opener=None, sleep=time.sleep, clock=time.monotonic, min_interval=0.3):
        self.enabled = enabled
        ca = None
        if (sys.platform == "darwin" and not os.getenv("SSL_CERT_FILE")
                and not os.getenv("SSL_CERT_DIR") and ssl.get_default_verify_paths().cafile is None
                and Path("/etc/ssl/cert.pem").is_file()):
            ca = "/etc/ssl/cert.pem"
        self.opener = opener or urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca)))
        self.sleep, self.clock, self.min_interval = sleep, clock, min_interval
        self.last_request = None
        self.lock = threading.Lock()

    def _request(self, url, *, not_found_ok=False):
        """Return (status, bytes). The URL is always built by the subclass from fixed paths."""
        if not self.enabled:
            raise ValueError("Public search is disabled; set ARIA_HEALTH_ALLOW_NETWORK=1 locally")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with self.lock:
            for attempt in range(3):
                if self.last_request is not None:
                    self.sleep(max(0, self.min_interval - (self.clock() - self.last_request)))
                self.last_request = self.clock()
                try:
                    with self.opener.open(request, timeout=15) as response:
                        if response.geturl() != url:
                            raise ValueError("Unexpected source redirect")
                        data = response.read(MAX_RESPONSE + 1)
                        if len(data) > MAX_RESPONSE:
                            raise ValueError("Source response exceeds size limit")
                        return response.getcode() or 200, data
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    retry = code in {429, 500, 502, 503, 504}
                    delay = exc.headers.get("Retry-After", "") if exc.headers else ""
                    body = b""
                    if not_found_ok and code == 404:
                        try:
                            body = exc.read(MAX_RESPONSE + 1)
                        except OSError:
                            body = b""
                    exc.close()
                    if not_found_ok and code == 404:
                        return 404, body[:MAX_RESPONSE]
                    if not retry or attempt == 2:
                        if code == 429:
                            raise ValueError(f"{self.source_name} rate limit reached (HTTP 429); retry later, no result was fabricated") from None
                        if code == 404:
                            raise LookupError(f"{self.source_name} did not find the requested record") from None
                        raise ValueError(f"{self.source_name} HTTP {code}; no result was fabricated") from None
                    self.sleep(min(30, max(1, int(delay))) if delay.isdigit() else 2 ** attempt)
                except (urllib.error.URLError, TimeoutError, OSError):
                    if attempt == 2:
                        raise ValueError(f"{self.source_name} network unavailable; retry later") from None
                    self.sleep(2 ** attempt)

    def _json(self, data):
        if not isinstance(data, bytes) or len(data) > MAX_RESPONSE:
            raise ValueError("Invalid source response size")
        from .service import parse_json  # local import avoids a circular dependency
        try:
            value = parse_json(data.decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError(f"{self.source_name} returned invalid JSON") from None
        if not isinstance(value, dict):
            raise ValueError(f"{self.source_name} returned an unexpected JSON shape")
        return value


def clip(value, maximum=4000):
    """Return provider text clipped to a bound, or None when absent or not a string."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:maximum] if value else None


def strings(value, maximum=50, item_maximum=500):
    if not isinstance(value, list):
        return []
    return [item.strip()[:item_maximum] for item in value[:maximum] if isinstance(item, str) and item.strip()]


def mapping(value):
    return value if isinstance(value, dict) else {}


def optional_term(value, label, maximum=300):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"Invalid {label}")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"Invalid {label}")
    return value.strip()


def check_limit(limit, maximum=20):
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError(f"limit must be 1..{maximum}")
    return limit
