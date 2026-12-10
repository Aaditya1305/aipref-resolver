"""TDMRep metadata embedded in EPUB and PDF files (TDMRep Sections 6.4 to 6.6).

* EPUB 2 (Section 6.4): ``<meta name="tdm:reservation" content="1"/>`` in the
  metadata of the Package Document (OPF).
* EPUB 3 (Section 6.5): ``<meta property="tdm:reservation">1</meta>``; the
  ``tdm`` prefix maps to ``http://www.w3.org/ns/tdmrep#``.
* PDF (Section 6.6): ``<tdm:reservation>1</tdm:reservation>`` in the XMP
  metadata; the ``tdm`` prefix maps to ``http://www.w3.org/ns/tdmrep/``.

Per Section 6.7 these values supersede tdmrep.json, the HTTP header and HTML
``<meta>``. Everything here is pure (bytes in, result out) and never raises.
"""

from __future__ import annotations

import io
import re
import struct
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET
from xml.parsers import expat

from .tdmrep import TdmValue, parse_reservation

__all__ = [
    "TDM_NAMESPACES",
    "TdmDocument",
    "parse_document",
    "parse_epub",
    "parse_pdf",
    "sniff_format",
]

#: The spec uses ``...tdmrep#`` for EPUB 3 and ``...tdmrep/`` for PDF; both are accepted everywhere.
TDM_NAMESPACES = ("http://www.w3.org/ns/tdmrep#", "http://www.w3.org/ns/tdmrep/")

_MAX_XML_BYTES = 4 * 1024 * 1024  # cap for one decompressed OPF / container.xml / XMP packet
_MAX_PDF_STREAMS = 64  # metadata streams inspected per PDF
#: Total decompressed output of all FlateDecode metadata streams scanned in one PDF.
_MAX_PDF_OUTPUT = 4 * _MAX_XML_BYTES
_MAX_ZIP_MEMBERS = 4096  # local headers indexed in a damaged EPUB
#: Total decompressed output of a damaged EPUB: mimetype, container.xml and the OPF at most.
_MAX_ZIP_OUTPUT = 3 * _MAX_XML_BYTES
_OPF_NS = "http://www.idpf.org/2007/opf"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"


@dataclass
class TdmDocument:
    """TDMRep metadata found in one EPUB or PDF file."""

    #: ``"epub"``, ``"pdf"`` or ``None`` (not recognised).
    format: str | None
    value: TdmValue | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "value": self.value.to_dict() if self.value else None,
            "warnings": list(self.warnings),
        }


def sniff_format(data: bytes) -> str | None:
    """Return ``"pdf"``, ``"zip"`` (EPUB candidate) or ``None`` from the magic bytes."""
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return "zip"
    return None


def parse_document(data: bytes, truncated: bool = False) -> TdmDocument:
    """Detect EPUB or PDF from the content and read its TDMRep metadata.

    ``truncated`` says that ``data`` is only the first part of the file; this
    is reported as a warning when no metadata could be read.
    """
    kind = sniff_format(data)
    if kind == "pdf":
        doc = parse_pdf(data)
    elif kind == "zip":
        doc = parse_epub(data)
    else:
        doc = TdmDocument(None, warnings=["not an EPUB or PDF file (unknown magic bytes)"])
    if truncated and doc.value is None:
        doc.warnings.append("file was truncated by the size limit; TDMRep metadata may be missing")
    return doc


# -- helpers -----------------------------------------------------------------


class _Reject(Exception):
    """Raised from the expat pre-scan when the XML declares entities."""


class _RootSeen(Exception):
    """Raised from the expat pre-scan at the root element: no DTD follows."""


def _declares_entities(raw: bytes) -> bool:
    """True if the prolog declares entities, in any encoding expat understands (UTF-8, UTF-16, ...).

    A byte search for ``<!ENTITY`` misses UTF-16 input, so expat itself decodes the
    prolog; the scan stops at the root element, where the internal DTD subset ends.
    """

    def reject(*_: object) -> None:
        raise _Reject

    def root(*_: object) -> None:
        raise _RootSeen

    p = expat.ParserCreate()
    p.EntityDeclHandler = reject
    p.StartElementHandler = root
    try:
        p.Parse(raw, True)
    except _Reject:
        return True
    except (_RootSeen, expat.ExpatError, ValueError, LookupError):
        return False
    return False


def _safe_xml(raw: bytes) -> ET.Element | None:
    """Parse XML; refuse entity declarations (no entity expansion bombs)."""
    if b"<!ENTITY" in raw or _declares_entities(raw):
        return None
    try:
        return ET.fromstring(raw)
    except (ET.ParseError, ValueError, LookupError, RecursionError):  # LookupError: unknown encoding
        return None


def _local(tag: str) -> tuple[str, str]:
    """Split ``{ns}local`` into ``(ns, local)``."""
    if tag.startswith("{"):
        ns, _, local = tag[1:].partition("}")
        return ns, local
    return "", tag


def _inflate(data: bytes | memoryview, raw_deflate: bool, limit: int = _MAX_XML_BYTES) -> bytes | None:
    """Decompress at most ``limit`` bytes; ``None`` if the data is not valid deflate."""
    try:
        d = zlib.decompressobj(-15 if raw_deflate else 15)
        return d.decompress(data, max(limit, 1))
    except zlib.error:
        return None


def _value(source: str, raw_res: str | None, raw_policy: str | None, detail: str) -> TdmValue | None:
    if raw_res is None:
        return None
    res = parse_reservation(raw_res)
    policy = raw_policy.strip() if raw_policy and res == 1 else None
    return TdmValue(source, res, policy, detail + ("" if res is not None else " (invalid, unset)"))


# -- EPUB --------------------------------------------------------------------


def _zip_reader(data: bytes) -> tuple[Callable[[str], bytes | None], list[str]]:
    """Return a member reader and the member names, from the central directory or local headers."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        names = zf.namelist()

        def read_zip(name: str) -> bytes | None:
            try:
                with zf.open(name) as fh:
                    return fh.read(_MAX_XML_BYTES)
            except Exception:  # zipfile raises many types on damaged archives (ValueError, EOFError, ...)
                return None

        return read_zip, names
    except Exception:  # damaged or truncated archive: fall back to the local headers
        pass
    # Truncated or damaged archive: index the local file headers from the start, without
    # decompressing anything. Members are inflated lazily, only when parse_epub asks for
    # them (mimetype, container.xml, the OPF), under a total output budget, so a crafted
    # archive with many large members cannot exhaust memory. memoryview slices avoid
    # copying the rest of the file for members with a data descriptor (flag 0x08).
    view = memoryview(data)
    index: dict[str, tuple[int, int, int | None]] = {}  # name -> (method, data start, size or None)
    pos = 0
    while len(index) < _MAX_ZIP_MEMBERS:
        pos = data.find(b"PK", pos)
        if pos < 0 or pos + 30 > len(data):
            break
        _, _, flags, method, _, _, _, csize, _, nlen, xlen = struct.unpack_from("<IHHHHHIIIHH", data, pos)
        start = pos + 30 + nlen + xlen
        name = data[pos + 30 : pos + 30 + nlen].decode("utf-8" if flags & 0x800 else "cp437", "replace")
        size = None if flags & 0x08 else csize
        index.setdefault(name, (method, start, size))
        pos = max(pos + 4, start + (size or 0))
    budget = [_MAX_ZIP_OUTPUT]

    def read_local(name: str) -> bytes | None:
        entry = index.get(name)
        if entry is None or budget[0] <= 0:
            return None
        method, start, size = entry
        chunk = view[start : start + size] if size is not None else view[start:]
        limit = min(_MAX_XML_BYTES, budget[0])
        payload: bytes | None = None
        if method == 0 and size is not None:
            payload = bytes(chunk[:limit])
        elif method == 8:
            payload = _inflate(chunk, raw_deflate=True, limit=limit)
        if payload is not None:
            budget[0] -= len(payload)
        return payload

    return read_local, list(index)


def _prefix_map(prefix_attr: str) -> dict[str, str]:
    """Parse the EPUB 3 ``package/@prefix`` attribute (``"name: IRI name: IRI"``)."""
    out: dict[str, str] = {}
    for m in re.finditer(r"([A-Za-z_][\w.-]*):\s+(\S+)", prefix_attr):
        out[m.group(1)] = m.group(2)
    return out


def parse_epub(data: bytes) -> TdmDocument:
    """Read ``tdm:reservation`` / ``tdm:policy`` from an EPUB 2 or EPUB 3 Package Document."""
    doc = TdmDocument("epub")
    read, names = _zip_reader(data)
    if not names:
        return TdmDocument(None, warnings=["ZIP archive could not be read"])
    mimetype = read("mimetype")
    if mimetype is None or mimetype.strip() != b"application/epub+zip":
        doc.warnings.append("no 'mimetype' member with application/epub+zip (OCF); reading it as EPUB anyway")
    container = read("META-INF/container.xml")
    if container is None:
        return TdmDocument(None, warnings=["ZIP archive without META-INF/container.xml: not an EPUB"])
    croot = _safe_xml(container)
    if croot is None:
        doc.warnings.append("META-INF/container.xml is not well-formed XML")
        return doc
    opf_path = None
    for rf in croot.iter(f"{{{_CONTAINER_NS}}}rootfile"):
        if rf.get("media-type", "application/oebps-package+xml") == "application/oebps-package+xml":
            opf_path = rf.get("full-path")
            break
    if not opf_path:
        doc.warnings.append("container.xml names no Package Document (rootfile full-path)")
        return doc
    opf = read(opf_path)
    if opf is None:
        doc.warnings.append(f"Package Document {opf_path!r} not found in the archive")
        return doc
    root = _safe_xml(opf)
    if root is None:
        doc.warnings.append(f"Package Document {opf_path!r} is not well-formed XML")
        return doc
    prefixes = _prefix_map(root.get("prefix", ""))
    version = root.get("version", "")
    found: dict[str, tuple[str, str]] = {}  # key -> (value, technique)
    metadata = root.find(f"{{{_OPF_NS}}}metadata")
    if metadata is None:
        metadata = root.find("metadata")
    for meta in metadata.iter() if metadata is not None else []:
        ns, local = _local(meta.tag)
        if local != "meta" or ns not in ("", _OPF_NS):
            continue
        name = (meta.get("name") or "").strip()
        prop = (meta.get("property") or "").strip()
        if name in ("tdm:reservation", "tdm:policy"):
            found.setdefault(name[4:], (meta.get("content") or "", f'<meta name="{name}">'))
        elif ":" in prop:
            pfx, _, key = prop.partition(":")
            iri = prefixes.get(pfx)
            if iri is None and pfx == "tdm":
                if version.startswith("3"):
                    doc.warnings.append(
                        "EPUB 3 uses the 'tdm' prefix without declaring it in package/@prefix"
                    )
                iri = TDM_NAMESPACES[0]
            if iri in TDM_NAMESPACES and key in ("reservation", "policy"):
                if meta.get("refines"):
                    doc.warnings.append(f'<meta property="{prop}"> refines a sub-resource; ignored')
                    continue
                found.setdefault(key, ("".join(meta.itertext()), f'<meta property="{prop}">'))
    if "reservation" not in found:
        if "policy" in found:
            doc.warnings.append("tdm:policy without tdm:reservation; ignored")
        return doc
    raw, technique = found["reservation"]
    policy = found.get("policy", ("", ""))[0] or None
    detail = f"EPUB {version or '?'} {technique} {raw.strip()!r} in {opf_path}"
    doc.value = _value("epub", raw, policy, detail)
    return doc


# -- PDF ---------------------------------------------------------------------

_XMP_TAGS = (
    re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?xmpmeta\b"),
    re.compile(rb"</(?:[A-Za-z_][\w.-]*:)?xmpmeta\s*>"),
)
_RDF_TAGS = (
    re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?RDF\b"),
    re.compile(rb"</(?:[A-Za-z_][\w.-]*:)?RDF\s*>"),
)
#: XMP packets considered per PDF when no Catalog is visible (the last ones are kept).
_MAX_PDF_PACKETS = 256


def _elements(data: bytes, tags: tuple[re.Pattern[bytes], re.Pattern[bytes]]) -> list[tuple[int, bytes]]:
    """Return ``(offset, bytes)`` of each non-overlapping ``<tag ...> ... </tag>`` span.

    Same spans as the lazy regex ``<tag\\b.*?</tag\\s*>``, but in linear time: that regex
    rescans to the end of the input for every unclosed start tag, so a 200 KB run of
    ``<x:xmpmeta`` took over 20 seconds. Once no closing tag follows, no later start tag
    can have one either, so the scan stops there.
    """
    start_re, end_re = tags
    out: list[tuple[int, bytes]] = []
    pos = 0
    while (start := start_re.search(data, pos)) is not None:
        end = end_re.search(data, start.end())
        if end is None:
            break
        out.append((start.start(), data[start.start() : end.end()]))
        pos = end.end()
    return out


def _first_packet(xml: bytes) -> bytes | None:
    """The first XMP (``x:xmpmeta``) or, failing that, ``rdf:RDF`` element in ``xml``."""
    for start_re, end_re in (_XMP_TAGS, _RDF_TAGS):
        start = start_re.search(xml)
        end = end_re.search(xml, start.end()) if start else None
        if start and end:
            return xml[start.start() : end.end()]
    return None


_META_TYPE_RE = re.compile(rb"/Type\s*/Metadata\b")
_STREAM_RE = re.compile(rb"stream(?:\r\n|\n|\r)")


def _pdf_metadata_streams(data: bytes, warnings: list[str]) -> list[tuple[int, bytes]]:
    """Decode compressed ``/Type /Metadata`` streams; returns ``(offset, xml bytes)``."""
    out: list[tuple[int, bytes]] = []
    view = memoryview(data)
    budget = _MAX_PDF_OUTPUT
    for count, m in enumerate(_META_TYPE_RE.finditer(data)):
        if count >= _MAX_PDF_STREAMS or budget <= 0:
            break
        s = _STREAM_RE.search(data, m.end(), m.end() + 4096)
        if s is None:
            continue
        obj_start = data.rfind(b"obj", 0, m.start())
        dictionary = data[obj_start if obj_start >= 0 else m.start() : s.start()]
        if b"endobj" in dictionary[3:]:
            continue  # the stream belongs to a later object
        if b"/Filter" not in dictionary:
            continue  # uncompressed: found by the raw scan
        if re.search(
            rb"/Filter\s*(?:\[\s*)?/FlateDecode\s*\]?\s*[/>]", dictionary
        ) and b"/DecodeParms" not in (dictionary):
            xml = _inflate(view[s.end() :], raw_deflate=False, limit=min(_MAX_XML_BYTES, budget))
            if xml is None:
                warnings.append(f"PDF metadata stream at byte {s.end()} could not be inflated")
            else:
                budget -= len(xml)
                out.append((s.end(), xml))
        else:
            warnings.append(f"PDF metadata stream at byte {s.end()} uses an unsupported filter; not read")
    return out


def _xmp_tdm(root: ET.Element) -> dict[str, str]:
    """Collect tdm:reservation / tdm:policy (element or attribute form) from one XMP tree."""
    found: dict[str, str] = {}
    for el in root.iter():
        ns, local = _local(el.tag)
        if ns in TDM_NAMESPACES and local in ("reservation", "policy"):
            found.setdefault(local, "".join(el.itertext()))
        for attr, val in el.attrib.items():
            ans, alocal = _local(attr)
            if ans in TDM_NAMESPACES and alocal in ("reservation", "policy"):
                found.setdefault(alocal, val)
    return found


_CATALOG_RE = re.compile(rb"/Type\s*/Catalog\b")
_META_REF_RE = re.compile(rb"/Metadata\s+(\d{1,10})\s+(\d{1,5})\s+R\b")
_FLATE_RE = re.compile(rb"/Filter\s*(?:\[\s*)?/FlateDecode\s*\]?\s*[/>]")


def _catalog_metadata_ref(data: bytes) -> tuple[bool, tuple[int, int] | None]:
    """Find the last Catalog dictionary; return ``(catalog found, /Metadata object reference)``.

    The document-level metadata is the stream the Catalog's ``/Metadata`` entry points to
    (ISO 32000-1, Table 28 and Section 14.3.2). Incremental updates append a new Catalog,
    so the last one in file order is used. A Catalog inside a compressed object stream is
    not visible to this byte scan; then ``(False, None)`` is returned.
    """
    last = None
    for last in _CATALOG_RE.finditer(data):  # noqa: B007 - only the last match is used
        pass
    if last is None:
        return False, None
    obj = data.rfind(b"obj", max(0, last.start() - 65536), last.start())
    begin = obj if obj >= 0 else last.start()
    end = data.find(b"endobj", last.end(), last.end() + 65536)
    region = data[begin : end if end >= 0 else last.end() + 65536]
    m = _META_REF_RE.search(region)
    return True, ((int(m.group(1)), int(m.group(2))) if m else None)


def _pdf_object_xml(data: bytes, num: int, gen: int, warnings: list[str]) -> tuple[int, bytes] | None:
    """Return ``(offset, XMP bytes)`` of the stream object ``num gen`` (last definition wins)."""
    last = None
    for last in re.finditer(rb"(?<![0-9])%d\s+%d\s+obj\b" % (num, gen), data):  # noqa: B007
        pass
    if last is None:
        return None
    s = _STREAM_RE.search(data, last.end(), last.end() + 4096)
    if s is None or b"endobj" in data[last.end() : s.start()]:
        return None
    dictionary = data[last.end() : s.start()]
    if b"/Filter" in dictionary:
        if not _FLATE_RE.search(dictionary) or b"/DecodeParms" in dictionary:
            warnings.append(f"PDF metadata stream at byte {s.end()} uses an unsupported filter; not read")
            return None
        xml = _inflate(memoryview(data)[s.end() :], raw_deflate=False)
        if xml is None:
            warnings.append(f"PDF metadata stream at byte {s.end()} could not be inflated")
            return None
    else:
        stop = data.find(b"endstream", s.end(), s.end() + _MAX_XML_BYTES)
        xml = data[s.end() : stop if stop >= 0 else s.end() + _MAX_XML_BYTES]
    return s.end(), _first_packet(xml) or xml


_OBJ_HEADER_RE = re.compile(rb"(?<![0-9])(\d{1,10})\s+(\d{1,5})\s+obj\b")


def _enclosing_object(data: bytes, offset: int) -> tuple[int, int] | None:
    """Return ``(num, gen)`` of the indirect object whose body contains ``offset``, if visible."""
    last = None
    for last in _OBJ_HEADER_RE.finditer(data, max(0, offset - 8192), offset):  # noqa: B007
        pass
    if last is None or b"endobj" in data[last.end() : offset]:
        return None
    return int(last.group(1)), int(last.group(2))


def parse_pdf(data: bytes) -> TdmDocument:
    """Read ``tdm:reservation`` / ``tdm:policy`` from the document-level XMP metadata of a PDF.

    TDMRep Section 6.6 puts the values in the document's XMP metadata, which is the
    stream referenced by the Catalog's ``/Metadata`` entry. XMP packets of components
    (pages, images, forms) are therefore ignored. If no Catalog is visible (for example
    inside a compressed object stream), every packet is considered: uncompressed packets
    are found by scanning, ``FlateDecode`` metadata streams are inflated, the last packet
    in file order wins, but a packet without a reservation never overrides one with
    ``tdm:reservation`` 1 (a component cannot lift the document's reservation). A packet
    of an object that a later incremental update redefines is stale and ignored; a later
    packet without a reservation that is not such a redefinition is reported as a warning.
    """
    doc = TdmDocument("pdf")
    packets = _elements(data, _XMP_TAGS) or _elements(data, _RDF_TAGS)
    if len(packets) > _MAX_PDF_PACKETS:
        doc.warnings.append(
            f"{len(packets)} XMP packets found; only the last {_MAX_PDF_PACKETS} are considered "
            "when no Catalog /Metadata stream is visible"
        )
        packets = packets[-_MAX_PDF_PACKETS:]
    stream_warnings: list[str] = []
    for off, xml in _pdf_metadata_streams(data, stream_warnings):
        packets.append((off, _first_packet(xml) or xml))
    packets.sort(key=lambda p: p[0])
    parsed: list[tuple[int, dict[str, str], tuple[int, int] | None]] = []
    for off, xml in packets:
        root = _safe_xml(xml)
        if root is None:
            doc.warnings.append(f"XMP packet at byte {off} is not well-formed XML; ignored")
            continue
        parsed.append((off, _xmp_tdm(root), _enclosing_object(data, off)))
    # An incremental update redefines an object under the same number (ISO 32000-1, 7.5.6);
    # only the last definition is current, so an earlier packet of that object is stale.
    current = {obj: off for off, _, obj in parsed if obj is not None}
    hits: list[tuple[int, dict[str, str]]] = []
    for off, found, obj in parsed:
        if obj is not None and current[obj] != off:
            if "reservation" in found:
                doc.warnings.append(
                    f"XMP packet at byte {off} (object {obj[0]} {obj[1]}) was replaced by an incremental "
                    "update; its tdm:reservation is not current and is ignored"
                )
            continue
        if "reservation" in found:
            hits.append((off, found))
        elif "policy" in found:
            doc.warnings.append(f"XMP packet at byte {off}: tdm:policy without tdm:reservation; ignored")
    distinct = {parse_reservation(h[1]["reservation"]) for h in hits}

    has_catalog, ref = _catalog_metadata_ref(data)
    if has_catalog:
        if ref is None:
            if hits:
                doc.warnings.append(
                    "the Catalog has no /Metadata entry; tdm:reservation found only in component "
                    "metadata (pages, images, forms) is ignored"
                )
            return doc
        got = _pdf_object_xml(data, ref[0], ref[1], doc.warnings)
        if got is not None:
            off, xml = got
            root = _safe_xml(xml)
            found = _xmp_tdm(root) if root is not None else {}
            if root is None:
                doc.warnings.append(f"XMP packet at byte {off} is not well-formed XML; ignored")
            if len(distinct) > 1:
                doc.warnings.append(
                    f"{len(hits)} XMP packets carry different tdm:reservation values; only the document "
                    f"metadata (Catalog /Metadata, object {ref[0]} {ref[1]}) is used"
                )
            if "reservation" in found:
                raw = found["reservation"]
                doc.value = _value(
                    "pdf",
                    raw,
                    found.get("policy"),
                    f"XMP tdm:reservation {raw.strip()!r} in the Catalog /Metadata stream at byte {off}",
                )
            return doc
        doc.warnings.append(
            f"Catalog /Metadata object {ref[0]} {ref[1]} could not be located or decoded; "
            "scanning all XMP packets instead"
        )
    doc.warnings.extend(stream_warnings)
    if not hits:
        if b"/Encrypt" in data and not packets:
            doc.warnings.append("PDF is encrypted; its XMP metadata may be encrypted and was not read")
        return doc
    chosen = hits[-1]
    if len(distinct) > 1:
        if parse_reservation(chosen[1]["reservation"]) != 1 and 1 in distinct:
            chosen = [h for h in hits if parse_reservation(h[1]["reservation"]) == 1][-1]
            note = "the last packet with tdm:reservation 1 is used (a later packet may be component metadata)"
        else:
            note = "the last one is used"
        doc.warnings.append(f"{len(hits)} XMP packets carry different tdm:reservation values; {note}")
    off, found = chosen
    later = [
        p for p, f, obj in parsed if p > off and "reservation" not in f and (obj is None or current[obj] == p)
    ]
    if later:
        doc.warnings.append(
            f"XMP packet at byte {later[-1]} comes after the one used and has no tdm:reservation; without a "
            "visible Catalog it cannot be told whether it is newer document metadata (which would remove "
            "the reservation) or component metadata"
        )
    raw = found["reservation"]
    doc.value = _value("pdf", raw, found.get("policy"), f"XMP tdm:reservation {raw.strip()!r} at byte {off}")
    return doc
