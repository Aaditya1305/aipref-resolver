"""Regression tests for the 0.3.1 review findings (resource limits, document metadata, SSRF)."""

from __future__ import annotations

import json
import struct
import tracemalloc
import zlib
from pathlib import Path

import pytest

from aipref_resolver import Signals, parse_document, parse_tdm_policy, parse_tdmrep
from aipref_resolver.cli import main
from aipref_resolver.fetch import Fetcher, is_private_host
from aipref_resolver.tdmdoc import TdmDocument, _safe_xml
from aipref_resolver.tdmrep import TdmValue

TDM = "http://www.w3.org/ns/tdmrep/"
CONTAINER = (
    b'<?xml version="1.0"?><container version="1.0" '
    b'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    b'<rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
    b"</rootfiles></container>"
)
OPF = (
    b'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
    b'<metadata><meta name="tdm:reservation" content="1"/></metadata></package>'
)


def _raw_deflate(data: bytes) -> bytes:
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return c.compress(data) + c.flush()


def _local(name: str, payload: bytes, method: int, flags: int = 0) -> bytes:
    """One ZIP local file header + data (no central directory is ever written)."""
    nb = name.encode()
    size = 0 if flags & 0x08 else len(payload)
    head = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, flags, method, 0, 0, 0, size, 0, len(nb), 0)
    return head + nb + payload


def _bomb_epub(flags: int) -> bytes:
    big = _raw_deflate(b"\0" * (4 * 1024 * 1024))
    parts = [_local("mimetype", b"application/epub+zip", 0)]
    parts += [_local(f"OEBPS/f{i}.bin", big, 8, flags) for i in range(150)]
    parts += [_local("META-INF/container.xml", _raw_deflate(CONTAINER), 8)]
    parts += [_local("content.opf", _raw_deflate(OPF), 8)]
    return b"".join(parts)


@pytest.mark.parametrize("flags", [0, 0x08], ids=["sizes-known", "data-descriptor"])
def test_damaged_epub_inflates_only_needed_members(flags: int) -> None:
    data = _bomb_epub(flags)
    assert len(data) < 1024 * 1024  # ~600 MiB of members once inflated
    tracemalloc.start()
    try:
        doc = parse_document(data)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 48 * 1024 * 1024, f"peak {peak / 2**20:.0f} MiB"
    assert doc.format == "epub" and doc.value is not None and doc.value.reservation == 1


def test_damaged_epub_member_output_is_capped() -> None:
    # The OPF itself inflates to more than the per-member cap: reading stops at the cap.
    huge_opf = OPF[:-21] + b"<!--" + b"x" * (5 * 1024 * 1024) + b"-->" + OPF[-21:]
    data = (
        _local("mimetype", b"application/epub+zip", 0)
        + _local("META-INF/container.xml", _raw_deflate(CONTAINER), 8)
        + _local("content.opf", _raw_deflate(huge_opf), 8)
    )
    doc = parse_document(data)
    assert doc.value is None and any("not well-formed" in w for w in doc.warnings)


DEEP = "[" * 100_000


def test_deeply_nested_json_never_raises(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pol = parse_tdm_policy(DEEP)
    assert pol.error is not None and "nested too deeply" in pol.error
    assert parse_tdm_policy(DEEP.encode()).error is not None
    tdm = parse_tdmrep(DEEP)
    assert tdm.error is not None and "nested too deeply" in tdm.error
    f = tmp_path / "deep.json"
    f.write_text(DEEP, encoding="utf-8")
    url = "https://example.com/a"
    main(["check", url, "--offline", "--policy-file", str(f)])
    main(["check", url, "--offline", "--tdmrep-file", str(f)])
    capsys.readouterr()


def _xmp(res: str) -> bytes:
    return (
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        b'<rdf:Description rdf:about="" xmlns:tdm="'
        + TDM.encode()
        + b'"><tdm:reservation>'
        + res.encode()
        + b"</tdm:reservation></rdf:Description></rdf:RDF></x:xmpmeta>"
    )


def _pdf(objs: list[bytes]) -> bytes:
    out = b"%PDF-1.7\n"
    for i, body in enumerate(objs, start=1):
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    return out + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"


def _meta(xml: bytes, flate: bool = False) -> bytes:
    data = zlib.compress(xml) if flate else xml
    filt = b" /Filter /FlateDecode" if flate else b""
    return b"<< /Type /Metadata /Subtype /XML /Length %d%s >>\nstream\n%s\nendstream" % (
        len(data),
        filt,
        data,
    )


PAGES = b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"
PAGE = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>"


@pytest.mark.parametrize("flate", [False, True])
def test_pdf_component_metadata_does_not_override_catalog(flate: bool) -> None:
    catalog = b"<< /Type /Catalog /Pages 2 0 R /Metadata 4 0 R >>"
    image = b"<< /Type /XObject /Subtype /Image /Metadata 6 0 R /Length 0 >>\nstream\n\nendstream"
    data = _pdf([catalog, PAGES, PAGE, _meta(_xmp("1"), flate), image, _meta(_xmp("0"), flate)])
    doc = parse_document(data)
    assert doc.value is not None and doc.value.reservation == 1
    assert "Catalog /Metadata" in doc.value.detail
    assert any("only the document metadata" in w for w in doc.warnings)


def test_pdf_catalog_without_metadata_ignores_component_packets() -> None:
    catalog = b"<< /Type /Catalog /Pages 2 0 R >>"
    doc = parse_document(_pdf([catalog, PAGES, PAGE, _meta(_xmp("0"))]))
    assert doc.value is None and any("component metadata" in w for w in doc.warnings)


def test_pdf_without_visible_catalog_never_loosens() -> None:
    # Catalog hidden (e.g. in an object stream): a later packet with 0 cannot lift a 1.
    doc = parse_document(_pdf([_meta(_xmp("1")), _meta(_xmp("0"))]))
    assert doc.value is not None and doc.value.reservation == 1
    assert any("last packet with tdm:reservation 1" in w for w in doc.warnings)
    later = parse_document(_pdf([_meta(_xmp("0")), _meta(_xmp("1"))]))
    assert later.value is not None and later.value.reservation == 1


def test_odrl_compact_iri_top_level_keys() -> None:
    pol = parse_tdm_policy(
        json.dumps(
            {
                "@context": ["http://www.w3.org/ns/odrl.jsonld", "http://www.w3.org/ns/tdmrep.jsonld"],
                "@type": "Offer",
                "odrl:uid": "https://provider.com/policies/1",
                "odrl:profile": "http://www.w3.org/ns/tdmrep",
                "odrl:assigner": {"odrl:uid": "https://provider.com", "vcard:fn": "Provider"},
                "odrl:permission": [{"odrl:action": "tdm:mine"}],
            }
        )
    )
    assert pol.error is None
    assert pol.uid == "https://provider.com/policies/1"
    assert not [w for w in pol.warnings if "uid" in w or "profile" in w or "assigner" in w], pol.warnings
    assert pol.contact == ["Provider"] and pol.assigner["uid"] == "https://provider.com"
    full = parse_tdm_policy(
        '{"http://www.w3.org/ns/odrl/2/profile": {"@id": "http://www.w3.org/ns/tdmrep"}, "uid": "u"}'
    )
    assert not [w for w in full.warnings if "profile" in w]


ENTITY_XML = (
    '<?xml version="1.0" encoding="UTF-16"?>\n<!DOCTYPE p [<!ENTITY a "1"><!ENTITY b "&a;&a;">]>\n'
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata>'
    '<meta name="tdm:reservation" content="&b;"/></metadata></package>'
)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-8"])
def test_entity_declarations_rejected_in_any_encoding(encoding: str) -> None:
    raw = ENTITY_XML.replace("UTF-16", encoding.upper()).encode(encoding)
    if encoding == "utf-16-le":
        raw = b"\xff\xfe" + raw
    assert _safe_xml(raw) is None
    assert _safe_xml('<?xml version="1.0" encoding="UTF-16"?><a>x</a>'.encode("utf-16")) is not None


def test_private_policy_hosts_are_not_fetched() -> None:
    for host in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "[::1]", "[fd00::1]", "100.64.0.1", "0.0.0.0"):
        assert is_private_host(f"http://{host}/p.json"), host
    assert not is_private_host("http://93.184.215.14/p.json")
    pol_url = "http://127.0.0.1:9/p.json"
    sig = Signals(document=TdmDocument("pdf", TdmValue("pdf", 1, pol_url, "test")))
    Fetcher(timeout=1).fill_policies("https://example.com/a.pdf", sig)
    err = sig.policies[pol_url].error
    assert err is not None and "private" in err
    sig = Signals(document=TdmDocument("pdf", TdmValue("pdf", 1, pol_url, "test")))
    Fetcher(timeout=1, allow_private_policy_hosts=True).fill_policies("https://example.com/a.pdf", sig)
    err = sig.policies[pol_url].error
    assert err is not None and "private" not in err  # fetched (connection refused on port 9)
