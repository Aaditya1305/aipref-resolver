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


def _safe_xml(raw: bytes) -> ET.Element | None:
    """Parse XML; refuse entity declarations (no entity expansion bombs)."""
    if b"<!ENTITY" in raw:
        return None
    try:
        return ET.fromstring(raw)
    except (ET.ParseError, ValueError, LookupError):  # LookupError: unknown encoding in the declaration
        return None


def _local(tag: str) -> tuple[str, str]:
    """Split ``{ns}local`` into ``(ns, local)``."""
    if tag.startswith("{"):
        ns, _, local = tag[1:].partition("}")
        return ns, local
    return "", tag


def _inflate(data: bytes, raw_deflate: bool) -> bytes | None:
    """Decompress up to the XML cap; ``None`` if the data is not valid deflate."""
    try:
        d = zlib.decompressobj(-15 if raw_deflate else 15)
        out = d.decompress(data, _MAX_XML_BYTES)
        return out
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
    # Truncated or damaged archive: walk the local file headers from the start.
    # OCF puts mimetype, container.xml and usually the OPF first.
    members: dict[str, bytes] = {}
    pos = 0
    while len(members) < 4096:
        pos = data.find(b"PK\x03\x04", pos)
        if pos < 0 or pos + 30 > len(data):
            break
        _, _, flags, method, _, _, _, csize, _, nlen, xlen = struct.unpack_from("<IHHHHHIIIHH", data, pos)
        start = pos + 30 + nlen + xlen
        name = data[pos + 30 : pos + 30 + nlen].decode("utf-8" if flags & 0x800 else "cp437", "replace")
        known_size = csize if not flags & 0x08 else 0
        chunk = data[start : start + known_size] if known_size else data[start:]
        payload: bytes | None = None
        if method == 0 and known_size:
            payload = chunk[:_MAX_XML_BYTES]
        elif method == 8:
            payload = _inflate(chunk, raw_deflate=True)
        if payload is not None and name not in members:
            members[name] = payload
        pos = max(pos + 4, start + known_size)
    return members.get, list(members)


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

_XMP_RE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?xmpmeta\b.*?</(?:[A-Za-z_][\w.-]*:)?xmpmeta\s*>", re.S)
_RDF_RE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?RDF\b.*?</(?:[A-Za-z_][\w.-]*:)?RDF\s*>", re.S)
_META_TYPE_RE = re.compile(rb"/Type\s*/Metadata\b")
_STREAM_RE = re.compile(rb"stream(?:\r\n|\n|\r)")


def _pdf_metadata_streams(data: bytes, warnings: list[str]) -> list[tuple[int, bytes]]:
    """Decode compressed ``/Type /Metadata`` streams; returns ``(offset, xml bytes)``."""
    out: list[tuple[int, bytes]] = []
    for count, m in enumerate(_META_TYPE_RE.finditer(data)):
        if count >= _MAX_PDF_STREAMS:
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
            xml = _inflate(data[s.end() :], raw_deflate=False)
            if xml is None:
                warnings.append(f"PDF metadata stream at byte {s.end()} could not be inflated")
            else:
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


def parse_pdf(data: bytes) -> TdmDocument:
    """Read ``tdm:reservation`` / ``tdm:policy`` from the XMP metadata of a PDF.

    Uncompressed XMP packets are found by scanning the file; ``FlateDecode``
    metadata streams are inflated. If several packets carry TDMRep values,
    the last one in file order wins (incremental updates are appended).
    """
    doc = TdmDocument("pdf")
    packets: list[tuple[int, bytes]] = [(m.start(), m.group()) for m in _XMP_RE.finditer(data)]
    if not packets:
        packets = [(m.start(), m.group()) for m in _RDF_RE.finditer(data)]
    for off, xml in _pdf_metadata_streams(data, doc.warnings):
        inner = _XMP_RE.search(xml) or _RDF_RE.search(xml)
        packets.append((off, inner.group() if inner else xml))
    packets.sort(key=lambda p: p[0])
    hits: list[tuple[int, dict[str, str]]] = []
    for off, xml in packets:
        root = _safe_xml(xml)
        if root is None:
            doc.warnings.append(f"XMP packet at byte {off} is not well-formed XML; ignored")
            continue
        found = _xmp_tdm(root)
        if "reservation" in found:
            hits.append((off, found))
        elif "policy" in found:
            doc.warnings.append(f"XMP packet at byte {off}: tdm:policy without tdm:reservation; ignored")
    if not hits:
        if b"/Encrypt" in data and not packets:
            doc.warnings.append("PDF is encrypted; its XMP metadata may be encrypted and was not read")
        return doc
    if len({parse_reservation(h[1]["reservation"]) for h in hits}) > 1:
        doc.warnings.append(
            f"{len(hits)} XMP packets carry different tdm:reservation values; the last one is used"
        )
    off, found = hits[-1]
    raw = found["reservation"]
    doc.value = _value("pdf", raw, found.get("policy"), f"XMP tdm:reservation {raw.strip()!r} at byte {off}")
    return doc
