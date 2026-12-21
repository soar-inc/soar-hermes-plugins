"""The one HTTP helper: stdlib only, no redirects (a bearer must never follow one), a timeout and a
body cap. Tests replace it with a fake transport of the same shape."""
from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass, field

TIMEOUT_S = 10.0
MAX_BODY = 64 * 1024


class TransportError(Exception):
    """No HTTP answer at all (DNS, refused, reset, timeout, TLS)."""


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""

    def header(self, name: str) -> str | None:
        name = name.lower()
        for key, value in self.headers.items():
            if key.lower() == name:
                return value
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None  # the 3xx comes back as an HTTPError and is treated as a refusal


_OPENER = urllib.request.build_opener(_NoRedirect())


def request(method: str, url: str, headers: dict, body: bytes | None = None,
            timeout: float = TIMEOUT_S) -> Response:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as res:  # noqa: S310 (https or loopback only: config.safe_base_url)
            return Response(res.status, dict(res.headers.items()), res.read(MAX_BODY))
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read(MAX_BODY)
        except Exception:  # noqa: BLE001
            data = b""
        return Response(exc.code, dict(exc.headers.items()) if exc.headers else {}, data)
    except Exception as exc:  # noqa: BLE001 - every other failure is "no answer"
        raise TransportError(type(exc).__name__) from None
