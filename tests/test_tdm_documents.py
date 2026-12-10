"""EPUB/PDF TDMRep metadata (Sections 6.4-6.6) and TDM Policies (Section 7)."""

from __future__ import annotations

import io
import json
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from aipref_resolver import Pref, Signals, explain, parse_document, parse_tdm_policy, parse_tdmrep, resolve
from aipref_resolver.cli import main
from aipref_resolver.fetch import Fetcher
from aipref_resolver.resolve import tdm_policy_urls

DOCS = Path(__file__).resolve().parent.parent / "testdata" / "documents"
POLICY_URL = "https://provider.com/policies/policy.json"
POLICY = {
    "@context": ["http://www.w3.org/ns/odrl.jsonld", "http://www.w3.org/ns/tdmrep.jsonld"],
    "@type": "Offer",
    "profile": "http://www.w3.org/ns/tdmrep",
    "uid": "https://provider.com/policies/1",
    "assigner": {"vcard:fn": "Provider", "vcard:hasEmail": "mailto:contact@provider.com"},
    "permission": [{"action": "tdm:mine", "duty": [{"action": "compensate"}]}],
}


def _doc(name: str) -> bytes:
    return (DOCS / name).read_bytes()


def test_document_supersedes_html_and_tdmrep_file() -> None:
    """TDMRep 6.7: EPUB/PDF metadata supersedes tdmrep.json, the header and HTML."""
    url = "https://provider.com/a.pdf"
    sig = Signals(
        tdmrep=parse_tdmrep('[{"location": "/", "tdm-reservation": 0}]'),
        headers={"tdm-reservation": "0"},
        document=parse_document(_doc("pdf-reserved.pdf")),
    )
    d = resolve(url, "*", "train-ai", sig)
    assert d.decision is Pref.DISALLOWED
    pdf_sig = [s for s in d.signals if s.source == "TDMRep pdf"]
    assert pdf_sig and pdf_sig[0].effect is Pref.DISALLOWED
    assert all("(superseded)" in s.detail for s in d.signals if s.source != "TDMRep pdf")
    assert resolve(url, "*", "search", sig).decision is Pref.UNSPECIFIED


def test_document_without_metadata_does_not_reset() -> None:
    """Absence never resets the current value (Section 6.7)."""
    sig = Signals(headers={"tdm-reservation": "1"}, document=parse_document(_doc("pdf-no-tdm.pdf")))
    assert resolve("https://p.com/x.pdf", "*", "train-ai", sig).decision is Pref.DISALLOWED


def test_document_warnings_reach_the_decision() -> None:
    sig = Signals(document=parse_document(_doc("epub3-undeclared-prefix.epub")))
    d = resolve("https://p.com/b.epub", "*", "ai-use", sig)
    assert d.decision is Pref.DISALLOWED
    assert any(w.startswith("epub: ") for w in d.warnings)


def test_policy_summary_is_shown_but_does_not_change_the_decision() -> None:
    url = "https://provider.com/book.epub"
    sig = Signals(document=parse_document(_doc("epub3-reserved.epub")))
    assert tdm_policy_urls(url, sig) == [POLICY_URL]
    sig.policies[POLICY_URL] = parse_tdm_policy(json.dumps(POLICY))
    d = resolve(url, "*", "train-ai", sig)
    assert d.decision is Pref.DISALLOWED
    detail = next(s.detail for s in d.signals if s.source == "TDMRep epub")
    assert "offer tdm:mine with duty compensate" in detail and "mailto:contact@provider.com" in detail
    ex = explain(url, "*", sig)
    sources = ex["sources"]
    assert isinstance(sources, dict)
    assert sources["document"]["format"] == "epub"
    assert sources["tdm-policy"][POLICY_URL]["permissions"][0]["duties"] == ["compensate"]


def test_policy_url_only_from_effective_layer() -> None:
    sig = Signals(
        tdmrep=parse_tdmrep(f'[{{"location": "/", "tdm-reservation": 1, "tdm-policy": "{POLICY_URL}"}}]')
    )
    assert tdm_policy_urls("https://provider.com/x", sig) == [POLICY_URL]
    sig.headers = {"tdm-reservation": "0"}
    assert tdm_policy_urls("https://provider.com/x", sig) == []


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"hello",
        b"%PDF-1.4\n" + b"<x:xmpmeta>" * 50,
        b"PK\x03\x04" + b"\x00" * 26,
        b"PK\x03\x04" + b"\xff" * 100,
        b'%PDF-1.7\n<x:xmpmeta xmlns:x="adobe:ns:meta/"><!DOCTYPE a [<!ENTITY a "aaaa">]></x:xmpmeta>',
        b"%PDF-1.7\n1 0 obj\n<< /Type /Metadata /Filter /FlateDecode >>\nstream\nnot deflate\nendstream",
        b"%PDF-1.7\n1 0 obj\n<< /Type /Metadata /Filter /LZWDecode >>\nstream\nxx\nendstream",
        b"%PDF-1.7\n/Encrypt 5 0 R",
        b'%PDF-1.7\n<?xml version="1.0" encoding="UTF0"?><x:xmpmeta></x:xmpmeta>',  # fuzz find: LookupError
    ],
)
def test_garbage_never_raises(data: bytes) -> None:
    doc = parse_document(data)
    assert doc.value is None
    doc.to_dict()


def test_unsupported_filter_and_encryption_are_reported() -> None:
    lzw = parse_document(
        b"%PDF-1.7\n1 0 obj\n<< /Type /Metadata /Filter /LZWDecode >>\nstream\nxx\nendstream"
    )
    assert any("unsupported filter" in w for w in lzw.warnings)
    enc = parse_document(b"%PDF-1.7\ntrailer << /Encrypt 5 0 R >>")
    assert any("encrypted" in w for w in enc.warnings)


def test_zip_without_container_is_not_epub() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w/>")
    doc = parse_document(buf.getvalue())
    assert doc.format is None and "container.xml" in doc.warnings[0]


def test_truncated_flag_is_reported() -> None:
    doc = parse_document(_doc("pdf-no-tdm.pdf"), truncated=True)
    assert any("truncated" in w for w in doc.warnings)


def test_policy_robustness() -> None:
    for raw in (
        "",
        "null",
        "{",
        '{"permission": [1, "x", {"duty": [{}], "constraint": [3]}]}',
        '{"assigner": 5}',
    ):
        pol = parse_tdm_policy(raw)
        pol.to_dict()
        pol.summary()
    pol = parse_tdm_policy('{"assigner": {"vcard:hasEmail": "contact@x", "vcard:hasTelephone": "+1"}}')
    assert any("mailto:" in w for w in pol.warnings) and any("tel:" in w for w in pol.warnings)


# -- fetcher and CLI ------------------------------------------------------------

_ROUTES: dict[str, tuple[int, dict[str, str], bytes]] = {
    "/robots.txt": (200, {"Content-Type": "text/plain"}, b"User-agent: *\nAllow: /\n"),
    "/paper.pdf": (200, {"Content-Type": "application/pdf"}, _doc("pdf-reserved.pdf")),
    "/book": (200, {"Content-Type": "application/epub+zip"}, _doc("epub3-reserved.epub")),
    "/blob.epub": (200, {"Content-Type": "application/octet-stream"}, _doc("epub2-reserved.epub")),
    "/policies/p.json": (200, {"Content-Type": "application/json"}, json.dumps(POLICY).encode()),
    "/rel.html": (
        200,
        {"Content-Type": "text/html"},
        b'<meta name="tdm-reservation" content="1"><meta name="tdm-policy" content="/policies/p.json">',
    ),
}


class _Handler(BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        _Handler.hits.append(self.path)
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
    _Handler.hits = []
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.mark.parametrize(("path", "fmt"), [("/paper.pdf", "pdf"), ("/book", "epub"), ("/blob.epub", "epub")])
def test_fetcher_reads_documents(server: str, path: str, fmt: str) -> None:
    sig = Fetcher(timeout=5).signals(server + path)
    assert sig.document is not None and sig.document.format == fmt
    assert resolve(server + path, "*", "train-ai", sig).decision is Pref.DISALLOWED


def test_fetcher_document_size_limit(server: str) -> None:
    sig = Fetcher(timeout=5, max_document_bytes=200).signals(server + "/paper.pdf")
    assert sig.document is not None and sig.document.value is None
    assert any("truncated" in w for w in sig.document.warnings)


def test_fetcher_relative_policy_and_cache(server: str) -> None:
    f = Fetcher(timeout=5)
    sig = f.signals(server + "/rel.html", fetch_policy=True)
    assert list(sig.policies) == ["/policies/p.json"]
    assert sig.policies["/policies/p.json"].error is None
    f.signals(server + "/rel.html", fetch_policy=True)
    assert _Handler.hits.count("/policies/p.json") == 1


def test_fetcher_policy_404(server: str) -> None:
    pol = Fetcher(timeout=5).policy(server + "/nope.json")
    assert pol.error is not None and "404" in pol.error


def test_cli_offline_document_and_policy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pol = tmp_path / "policy.json"
    pol.write_text(json.dumps(POLICY), encoding="utf-8")
    doc = str(DOCS / "epub2-reserved.epub")
    url = "https://provider.com/b.epub"
    rc = main(["check", url, "--offline", "--document-file", doc, "--policy-file", str(pol)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "TDMRep epub" in out and "with duty compensate" in out
    rc = main(["explain", url, "--offline", "--document-file", doc, "--policy-file", str(pol)])
    out = capsys.readouterr().out
    assert rc == 0 and "document (epub): tdm:reservation 1" in out and f"tdm-policy {POLICY_URL}" in out


def test_cli_policy_file_without_reference_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pol = tmp_path / "policy.json"
    pol.write_text("{}", encoding="utf-8")
    rc = main(["check", "https://p.com/", "--offline", "--policy-file", str(pol), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 3 and any("--policy-file" in w for w in data["warnings"])


def test_cli_missing_document_file_is_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["check", "https://p.com/", "--offline", "--document-file", "nope.pdf"])
    assert exc.value.code == 2


def test_scrapy_middleware_reads_pdf_metadata() -> None:
    from aipref_resolver.contrib.scrapy import AiprefMiddleware, IgnoreRequest

    class Req:
        def __init__(self, url: str) -> None:
            self.url = url
            self.meta: dict[str, object] = {}

    class Resp:
        def __init__(self, url: str, headers: dict[bytes, list[bytes]], body: bytes) -> None:
            self.url, self.headers, self.body = url, headers, body

    mw = AiprefMiddleware(purpose="train-ai", product_token="MyBot", site_files=False)
    req = Req("https://p.example/paper.pdf")
    with pytest.raises(IgnoreRequest):
        mw.process_response(
            req, Resp(req.url, {b"Content-Type": [b"application/pdf"]}, _doc("pdf-reserved.pdf"))
        )
    ok = Req("https://p.example/free.pdf")
    body = _doc("pdf-flate-not-reserved.pdf")
    mw.process_response(ok, Resp(ok.url, {b"Content-Type": [b"application/pdf"]}, body))
    assert ok.meta["aipref"]["decision"] == "allowed"
