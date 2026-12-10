"""Scrapy downloader middleware (optional extra: ``pip install "aipref-resolver[scrapy]"``).

Enable in ``settings.py``::

    DOWNLOADER_MIDDLEWARES = {
        "aipref_resolver.contrib.scrapy.AiprefMiddleware": 590,
    }
    AIPREF_PURPOSE = "train-ai"        # purpose to enforce
    AIPREF_PRODUCT_TOKEN = "MyBot"     # robots.txt product token (default: BOT_NAME)
    AIPREF_ACTION = "drop"             # "drop" (IgnoreRequest) or "annotate"
    AIPREF_SITE_FILES = True           # fetch robots.txt + tdmrep.json per origin

The decision is stored in ``request.meta["aipref"]`` / ``response.meta["aipref"]``
as a dict (``Decision.to_dict()``).

Note: site files are fetched with the blocking stdlib :class:`~aipref_resolver.fetch.Fetcher`
once per origin and then cached. Set ``AIPREF_SITE_FILES = False`` to rely on
response headers and HTML only (e.g. when Scrapy's own RobotsTxtMiddleware runs).
"""

from __future__ import annotations

import contextlib
from typing import Any

from ..fetch import Fetcher, _is_document
from ..resolve import Signals, resolve
from ..robots import RobotsTxt
from ..tdmdoc import parse_document, sniff_format
from ..tdmrep import TdmRepFile
from ..vocab import Pref, Purpose

try:  # pragma: no cover - exercised only when scrapy is installed
    from scrapy.exceptions import IgnoreRequest
except ImportError:  # pragma: no cover

    class IgnoreRequest(Exception):  # type: ignore[no-redef]
        """Fallback used when Scrapy is not installed (tests, type checking)."""


__all__ = ["AiprefMiddleware", "IgnoreRequest"]


class AiprefMiddleware:
    """Drop or annotate requests/responses whose use is disallowed for a purpose."""

    def __init__(
        self,
        purpose: Purpose | str = Purpose.TRAIN_AI,
        product_token: str = "*",
        action: str = "drop",
        site_files: bool = True,
        fetcher: Fetcher | None = None,
    ) -> None:
        if action not in ("drop", "annotate"):
            raise ValueError("AIPREF_ACTION must be 'drop' or 'annotate'")
        self.purpose = Purpose.parse(purpose)
        self.product_token = product_token
        self.action = action
        self.site_files = site_files
        self.fetcher = fetcher or Fetcher()
        self.stats: dict[str, int] = {"allowed": 0, "disallowed": 0, "unspecified": 0}

    @classmethod
    def from_crawler(cls, crawler: Any) -> AiprefMiddleware:
        s = crawler.settings
        return cls(
            purpose=s.get("AIPREF_PURPOSE", "train-ai"),
            product_token=s.get("AIPREF_PRODUCT_TOKEN") or s.get("BOT_NAME") or "*",
            action=s.get("AIPREF_ACTION", "drop"),
            site_files=s.getbool("AIPREF_SITE_FILES", True),
            fetcher=Fetcher(http_user_agent=s.get("USER_AGENT") or Fetcher().http_user_agent),
        )

    def _site(self, url: str) -> tuple[RobotsTxt | None, TdmRepFile | None]:
        if not self.site_files or not url.lower().startswith(("http://", "https://")):
            return None, None
        return self.fetcher.robots(url), self.fetcher.tdmrep(url)

    def _apply(self, obj: Any, signals: Signals, url: str) -> Pref:
        d = resolve(url, self.product_token, self.purpose, signals)
        obj.meta["aipref"] = d.to_dict()
        return d.decision

    def process_request(self, request: Any, spider: Any = None) -> None:
        if request.url.rstrip("/").endswith("/robots.txt"):
            return None
        # Only robots.txt is used before downloading: its preferences cannot be
        # superseded later. tdmrep.json can be overridden by the response's
        # header/HTML (TDMRep 6.7), so it is evaluated in process_response.
        robots, _ = self._site(request.url)
        decision = self._apply(request, Signals(robots=robots), request.url)
        if decision is Pref.DISALLOWED and self.action == "drop":
            self.stats["disallowed"] += 1
            raise IgnoreRequest(f"aipref: {self.purpose.value} disallowed for {request.url}")
        return None

    def process_response(self, request: Any, response: Any, spider: Any = None) -> Any:
        if request.url.rstrip("/").endswith("/robots.txt"):
            return response
        robots, tdm = self._site(response.url)
        headers = [
            (_text(k), _text(v))
            for k, values in response.headers.items()
            for v in (values if isinstance(values, list) else [values])
        ]
        html = None
        ctype = _text(response.headers.get("Content-Type") or b"")
        if "html" in ctype.lower():
            html = _text(response.body)
        sig = Signals(robots=robots, tdmrep=tdm, headers=headers, html=html)
        body = response.body if isinstance(response.body, bytes) else b""
        if body and (_is_document(ctype, response.url) or sniff_format(body) == "pdf"):
            sig.document = parse_document(body)  # TDMRep 6.7: EPUB/PDF metadata supersedes the rest
        decision = self._apply(request, sig, response.url)
        with contextlib.suppress(AttributeError):  # Response.meta needs an attached request
            response.meta["aipref"] = request.meta["aipref"]
        self.stats[decision.value] += 1
        if decision is Pref.DISALLOWED and self.action == "drop":
            raise IgnoreRequest(f"aipref: {self.purpose.value} disallowed for {response.url}")
        return response


def _text(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)
