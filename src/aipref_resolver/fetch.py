"""Optional network layer (stdlib ``urllib`` only).

The pure core in :mod:`aipref_resolver.resolve` never touches the network;
this module gathers :class:`~aipref_resolver.resolve.Signals` for a URL.
robots.txt and tdmrep.json are cached per origin (scheme, host, port).
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.message import Message
from urllib.parse import urlsplit, urlunsplit

from . import __version__
from .resolve import Signals
from .robots import MAX_ROBOTS_BYTES, RobotsTxt, parse_robots
from .tdmrep import TdmRepFile, parse_tdmrep

__all__ = ["Fetcher", "FetchResult", "DEFAULT_HTTP_USER_AGENT", "origin_of"]

#: Generic HTTP User-Agent. It is *not* the robots.txt product token.
DEFAULT_HTTP_USER_AGENT = f"aipref-resolver/{__version__} (+https://github.com/Xeltic69/aipref-resolver)"

_MAX_RESOURCE_BYTES = 1024 * 1024
_MAX_TDMREP_BYTES = 512 * 1024


def origin_of(url: str) -> str:
    """Return ``scheme://host[:port]`` for ``url`` (lower-cased scheme and host)."""
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"not an absolute http(s) URL: {url!r}")
    host = p.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{p.port}" if p.port else ""
    return urlunsplit((p.scheme.lower(), host.lower() + port, "", "", ""))


@dataclass
class FetchResult:
    """Raw HTTP result. ``status`` is 0 on network errors."""

    url: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    error: str | None = None


class Fetcher:
    """Fetch robots.txt, tdmrep.json and the resource itself, politely.

    Parameters
    ----------
    http_user_agent:
        Value of the HTTP ``User-Agent`` header (generic by default).
    timeout:
        Socket timeout in seconds for each request.
    cache_ttl:
        Seconds to cache robots.txt / tdmrep.json per origin (RFC 9309 allows
        up to 24 hours).
    """

    def __init__(
        self,
        http_user_agent: str = DEFAULT_HTTP_USER_AGENT,
        timeout: float = 10.0,
        cache_ttl: float = 24 * 3600,
    ) -> None:
        self.http_user_agent = http_user_agent
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self._robots: dict[str, tuple[float, RobotsTxt]] = {}
        self._tdmrep: dict[str, tuple[float, TdmRepFile | None]] = {}

    # -- low level -----------------------------------------------------------
    def get(self, url: str, max_bytes: int, method: str = "GET") -> FetchResult:
        """Perform one request; never raises for HTTP or network errors."""
        req = urllib.request.Request(url, method=method, headers={"User-Agent": self.http_user_agent})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read(max_bytes) if method != "HEAD" else b""
                return FetchResult(resp.geturl(), resp.status, list(resp.headers.items()), body)
        except urllib.error.HTTPError as exc:
            hdrs = list(exc.headers.items()) if isinstance(exc.headers, Message) else []
            return FetchResult(url, exc.code, hdrs, b"", f"HTTP {exc.code}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            return FetchResult(url, 0, [], b"", f"{type(exc).__name__}: {reason}")

    # -- site-wide files -----------------------------------------------------
    def robots(self, url: str) -> RobotsTxt:
        """Return the (cached) robots.txt for the origin of ``url``.

        2xx: parsed. 4xx except 429: unavailable (allow all). 429, 5xx and
        network errors: unreachable (disallow all), per RFC 9309 2.3.1.
        """
        origin = origin_of(url)
        hit = self._robots.get(origin)
        if hit and time.monotonic() - hit[0] < self.cache_ttl:
            return hit[1]
        res = self.get(origin + "/robots.txt", MAX_ROBOTS_BYTES)
        if 200 <= res.status < 300:
            robots = parse_robots(res.body)
            robots.http_status = res.status
        elif 400 <= res.status < 500 and res.status != 429:
            robots = RobotsTxt.unavailable(res.status)
            if res.status not in (404, 410):
                robots.warnings.append(
                    f"robots.txt answered HTTP {res.status}: RFC 9309 treats this as 'unavailable' "
                    "(no restrictions), but it may be bot protection"
                )
        else:
            robots = RobotsTxt.unreachable(res.status or None)
            if res.error:
                robots.warnings.append(f"robots.txt fetch failed: {res.error}")
        self._robots[origin] = (time.monotonic(), robots)
        return robots

    def tdmrep(self, url: str) -> TdmRepFile | None:
        """Return the (cached) ``/.well-known/tdmrep.json`` or ``None`` if absent."""
        origin = origin_of(url)
        hit = self._tdmrep.get(origin)
        if hit and time.monotonic() - hit[0] < self.cache_ttl:
            return hit[1]
        res = self.get(origin + "/.well-known/tdmrep.json", _MAX_TDMREP_BYTES)
        tdm: TdmRepFile | None = None
        if 200 <= res.status < 300 and res.body.strip():
            tdm = parse_tdmrep(res.body)
        self._tdmrep[origin] = (time.monotonic(), tdm)
        return tdm

    def resource(self, url: str) -> tuple[list[tuple[str, str]], str | None, int]:
        """GET the resource; return (headers, html text or None, status)."""
        res = self.get(url, _MAX_RESOURCE_BYTES)
        html: str | None = None
        ctype = next((v for k, v in res.headers if k.lower() == "content-type"), "")
        if res.body and "html" in ctype.lower():
            charset = "utf-8"
            if "charset=" in ctype.lower():
                charset = ctype.lower().split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
            try:
                html = res.body.decode(charset, errors="replace")
            except LookupError:
                html = res.body.decode("utf-8", errors="replace")
        return res.headers, html, res.status

    def signals(self, url: str, fetch_resource: bool = True, product_token: str = "*") -> Signals:
        """Collect all signals for ``url``.

        The resource itself is fetched only if ``fetch_resource`` is true *and*
        robots.txt allows ``product_token`` to crawl it.
        """
        robots = self.robots(url)
        tdm = self.tdmrep(url)
        sig = Signals(robots=robots, tdmrep=tdm)
        if fetch_resource and robots.crawl(url, product_token).allowed:
            headers, html, _ = self.resource(url)
            sig.headers = headers
            sig.html = html
        return sig
