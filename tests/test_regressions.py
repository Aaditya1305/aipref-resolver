"""Regression tests for defects reported against v0.3.0 / v0.3.1."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from aipref_resolver import Pref, parse_document, parse_tdm_policy, parse_tdmrep, resolve
from aipref_resolver.fetch import Fetcher, wants_document
from aipref_resolver.robots import MAX_ROBOTS_BYTES

TDM = b"http://www.w3.org/ns/tdmrep/"


def _xmp(res: str | None) -> bytes:
    prop = b"" if res is None else b"<tdm:reservation>" + res.encode() + b"</tdm:reservation>"
    return (
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        b'<rdf:Description rdf:about="" xmlns:tdm="' + TDM + b'" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b"<dc:format>application/pdf</dc:format>" + prop + b"</rdf:Description></rdf:RDF></x:xmpmeta>"
    )


def _meta_obj(num: int, xml: bytes) -> bytes:
    return b"%d 0 obj\n<< /Type /Metadata /Subtype /XML /Length %d >>\nstream\n%s\nendstream\nendobj\n" % (
        num,
        len(xml),
        xml,
    )


HTML_WITH_PDF_MARKER = (
    b"<!doctype html><html><head><title>Embedding %PDF-1.7 XMP</title>"
    b'<meta name="tdm-reservation" content="0"></head><body><pre>'
    b'&lt;x:xmpmeta xmlns:x="adobe:ns:meta/"&gt;</pre>' + _xmp("1") + b"</body></html>"
)

_ROUTES: dict[str, tuple[int, dict[str, str], bytes]] = {
    "/robots.txt": (
        200,
        {"Content-Type": "text/plain"},
        b"User-agent: *\nDisallow: /a\n" + b"#" * (MAX_ROBOTS_BYTES + 10) + b"\nDisallow: /b\n",
    ),
    "/page.html": (200, {"Content-Type": "text/html; charset=utf-8"}, HTML_WITH_PDF_MARKER),
}


class _Handler(BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        status, headers, body = _ROUTES.get(self.path, (404, {}, b""))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


# -- HTML must not be sniffed as PDF -------------------------------------------


def test_html_page_mentioning_pdf_header_is_not_a_pdf(server: str) -> None:
    url = server + "/page.html"
    sig = Fetcher(timeout=5).signals(url)
    assert sig.document is None
    d = resolve(url, "*", "train-ai", sig)
    assert d.decision is Pref.ALLOWED  # the page's own tdm-reservation 0 applies
    assert "pdf" not in d.rule.lower() and "pdf" not in d.reason.lower()


def test_scrapy_middleware_does_not_read_html_as_pdf() -> None:
    from aipref_resolver.contrib.scrapy import AiprefMiddleware

    class Req:
        def __init__(self, url: str) -> None:
            self.url = url
            self.meta: dict[str, object] = {}

    class Resp:
        def __init__(self, url: str, headers: dict[str, bytes], body: bytes) -> None:
            self.url, self.headers, self.body = url, headers, body

    mw = AiprefMiddleware(purpose="train-ai", product_token="MyBot", site_files=False, action="drop")
    req = Req("https://p.example/page.html")
    mw.process_response(req, Resp(req.url, {"Content-Type": b"text/html"}, HTML_WITH_PDF_MARKER))
    assert req.meta["aipref"]["decision"] == "allowed"


def test_wants_document_sniffing_rules() -> None:
    pdf = b"%PDF-1.7\n1 0 obj"
    assert wants_document("application/pdf", "https://e.com/x", b"junk")
    assert wants_document("", "https://e.com/x", pdf)
    assert wants_document("application/octet-stream", "https://e.com/x", pdf)
    assert not wants_document("text/html; charset=utf-8", "https://e.com/x", pdf)
    assert not wants_document("text/html", "https://e.com/x", HTML_WITH_PDF_MARKER)
    assert not wants_document("", "https://e.com/x", b"<html>%PDF-1.7")  # not a leading header
    assert not wants_document("application/pdf", "https://e.com/x", b"")


# -- PDF: stale packets of a redefined object -----------------------------------


def test_pdf_incremental_update_removing_reservation_is_honoured() -> None:
    # No Catalog visible; object 1 is redefined by an incremental update without tdm keys.
    data = b"%PDF-1.7\n" + _meta_obj(1, _xmp("1")) + b"trailer\n<< >>\n%%EOF\n"
    data += _meta_obj(1, _xmp(None)) + b"trailer\n<< /Prev 9 >>\n%%EOF\n"
    doc = parse_document(data)
    assert doc.value is None
    assert any("incremental update" in w for w in doc.warnings), doc.warnings


def test_pdf_later_packet_without_reservation_is_reported() -> None:
    data = b"%PDF-1.7\n" + _meta_obj(1, _xmp("1")) + _meta_obj(2, _xmp(None)) + b"trailer\n<< >>\n%%EOF\n"
    doc = parse_document(data)
    assert doc.value is not None and doc.value.reservation == 1
    assert any("has no tdm:reservation" in w for w in doc.warnings), doc.warnings


def test_pdf_incremental_update_changing_reservation_uses_latest() -> None:
    data = b"%PDF-1.7\n" + _meta_obj(1, _xmp("1")) + _meta_obj(1, _xmp("0")) + b"%%EOF\n"
    doc = parse_document(data)
    assert doc.value is not None and doc.value.reservation == 0


# -- TDM Policy: arrays and deep nesting ----------------------------------------


def _policy(perm: dict[str, object]) -> str:
    return json.dumps(
        {
            "@context": ["http://www.w3.org/ns/odrl.jsonld", "http://www.w3.org/ns/tdmrep.jsonld"],
            "@type": "Offer",
            "uid": "https://provider.com/policies/1",
            "profile": "http://www.w3.org/ns/tdmrep",
            "assigner": {"uid": "https://provider.com", "vcard:fn": "Provider"},
            "permission": [perm],
        }
    )


def test_odrl_single_element_arrays_are_unwrapped() -> None:
    pol = parse_tdm_policy(
        _policy(
            {
                "action": "tdm:mine",
                "target": ["https://provider.com/book"],
                "duty": [{"action": ["compensate"]}],
                "constraint": [
                    {"leftOperand": ["purpose"], "operator": "eq", "rightOperand": ["tdm:research"]}
                ],
            }
        )
    )
    assert pol.error is None
    perm = pol.permissions[0]
    assert perm.duties == ["compensate"]
    assert perm.purposes == ["tdm:research"]
    assert perm.constraints == ["purpose eq tdm:research"]
    assert perm.target == "https://provider.com/book"
    assert pol.warnings == []


def test_odrl_multi_value_array_warns() -> None:
    pol = parse_tdm_policy(
        _policy({"action": "tdm:mine", "duty": [{"action": ["obtainConsent", "compensate"]}]})
    )
    assert pol.permissions[0].duties == ["obtainConsent"]
    assert any("array of 2 values" in w for w in pol.warnings)


@pytest.mark.parametrize("depth", [200_000])
def test_reported_deep_nesting_input_never_raises(depth: int) -> None:
    text = "[" * depth + "]" * depth
    assert parse_tdm_policy(text).error is not None
    assert parse_tdmrep(text).error is not None


# -- robots.txt truncation through the fetcher ----------------------------------


def test_fetcher_warns_on_truncated_robots(server: str) -> None:
    robots = Fetcher(timeout=5).robots(server + "/x")
    assert any("truncated" in w for w in robots.warnings), robots.warnings
    assert not robots.crawl(server + "/a", "bot").allowed
    assert robots.crawl(server + "/b", "bot").allowed  # rule beyond the limit is not seen
