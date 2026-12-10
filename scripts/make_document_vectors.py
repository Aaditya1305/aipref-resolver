"""Generate the EPUB/PDF test files in testdata/documents/.

Run from the repository root: ``python scripts/make_document_vectors.py``.
ZIP timestamps are fixed, but deflate output depends on the zlib build (zlib vs
zlib-ng, as in Python 3.14 on Windows), so regenerated files are not guaranteed
to be byte-identical across Python builds. Their decoded content, and therefore
the expected results in documents.json, is the same; do not commit files that
only changed byte-wise.
The metadata snippets follow TDMRep Examples 6, 7 and 8
(https://www.w3.org/community/reports/tdmrep/CG-FINAL-tdmrep-20240510/).
"""

from __future__ import annotations

import zipfile
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "testdata" / "documents"
POLICY = "https://provider.com/policies/policy.json"
CONTAINER = b"""<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def opf(version: str, meta: str, prefix: str = "") -> bytes:
    pfx = f' prefix="{prefix}"' if prefix else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="{version}" unique-identifier="id"{pfx}>
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:00000000-0000-0000-0000-000000000000</dc:identifier>
    <dc:title>Document title</dc:title>
    {meta}
  </metadata>
  <manifest><item id="c" href="c.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine><itemref idref="c"/></spine>
</package>
""".encode()


def epub(name: str, opf_bytes: bytes, compress: bool = True, mimetype: bool = True) -> None:
    path = OUT / name
    with zipfile.ZipFile(path, "w") as zf:

        def add(member: str, data: bytes, method: int) -> None:
            info = zipfile.ZipInfo(member, date_time=(2026, 12, 10, 0, 0, 0))
            info.compress_type = method
            zf.writestr(info, data)

        deflate = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
        if mimetype:
            add("mimetype", b"application/epub+zip", zipfile.ZIP_STORED)
        add("META-INF/container.xml", CONTAINER, deflate)
        add("OEBPS/content.opf", opf_bytes, deflate)
        add(
            "OEBPS/c.xhtml",
            b"<html xmlns='http://www.w3.org/1999/xhtml'><body>" + b"x" * 4000 + b"</body></html>",
            deflate,
        )


def xmp(body: str) -> bytes:
    return f"""<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
{body}
</rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>""".encode()


def pdf(name: str, metadata: bytes | None, flate: bool = False, extra_update: bytes | None = None) -> None:
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R" + (b" /Metadata 4 0 R" if metadata else b"") + b" >>"
    ]
    objs.append(b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>")
    if metadata is not None:
        data = zlib.compress(metadata) if flate else metadata
        filt = b" /Filter /FlateDecode" if flate else b""
        objs.append(
            b"<< /Type /Metadata /Subtype /XML /Length "
            + str(len(data)).encode()
            + filt
            + b" >>\nstream\n"
            + data
            + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    if extra_update is not None:  # incremental update replacing the metadata object
        off = len(out)
        out += b"4 0 obj\n<< /Type /Metadata /Subtype /XML /Length " + str(len(extra_update)).encode()
        out += b" >>\nstream\n" + extra_update + b"\nendstream\nendobj\n"
        x2 = len(out)
        out += f"xref\n4 1\n{off:010d} 00000 n \n".encode()
        out += f"trailer\n<< /Size 5 /Root 1 0 R /Prev {xref} >>\nstartxref\n{x2}\n%%EOF\n".encode()
    (OUT / name).write_bytes(bytes(out))


def tdm_desc(res: str, policy: str | None = POLICY, ns: str = "http://www.w3.org/ns/tdmrep/") -> str:
    pol = f"\n  <tdm:policy>{policy}</tdm:policy>" if policy else ""
    return f"""<rdf:Description rdf:about="" xmlns:tdm="{ns}">
  <tdm:reservation>{res}</tdm:reservation>{pol}
</rdf:Description>"""


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    # EPUB 2, TDMRep Example 6
    epub(
        "epub2-reserved.epub",
        opf(
            "2.0",
            f'<meta name="tdm:reservation" content="1" />\n    <meta name="tdm:policy" content="{POLICY}" />',
        ),
    )
    # EPUB 3, TDMRep Example 7
    epub(
        "epub3-reserved.epub",
        opf(
            "3.0",
            f'<meta property="tdm:reservation">1</meta>\n    <meta property="tdm:policy">{POLICY}</meta>',
            "tdm: http://www.w3.org/ns/tdmrep#",
        ),
    )
    # EPUB 3 with another prefix name bound to the TDMRep IRI, stored (uncompressed) members
    epub(
        "epub3-custom-prefix-not-reserved.epub",
        opf("3.0", '<meta property="tr:reservation">0</meta>', "tr: http://www.w3.org/ns/tdmrep#"),
        compress=False,
    )
    # EPUB 3 using tdm: without declaring the prefix
    epub("epub3-undeclared-prefix.epub", opf("3.0", '<meta property="tdm:reservation">1</meta>'))
    # EPUB 3 where the tdm prefix is bound to some other vocabulary: not TDMRep
    epub(
        "epub3-foreign-prefix.epub",
        opf("3.0", '<meta property="tdm:reservation">1</meta>', "tdm: http://example.com/other#"),
    )
    epub("epub-no-tdm.epub", opf("3.0", ""))
    epub("epub2-invalid-value.epub", opf("2.0", '<meta name="tdm:reservation" content="yes" />'))
    # PDF, TDMRep Example 8 (uncompressed XMP)
    pdf("pdf-reserved.pdf", xmp(tdm_desc("1")))
    pdf("pdf-flate-not-reserved.pdf", xmp(tdm_desc("0", None)), flate=True)
    # XMP simple properties may also be written as attributes of rdf:Description
    pdf(
        "pdf-attribute-form.pdf",
        xmp(
            '<rdf:Description rdf:about="" xmlns:tdm="http://www.w3.org/ns/tdmrep/" '
            f'tdm:reservation="1" tdm:policy="{POLICY}"/>'
        ),
    )
    pdf("pdf-hash-namespace.pdf", xmp(tdm_desc("1", None, "http://www.w3.org/ns/tdmrep#")))
    pdf("pdf-no-tdm.pdf", xmp('<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"/>'))
    pdf("pdf-no-metadata.pdf", None)
    pdf("pdf-incremental-update.pdf", xmp(tdm_desc("1")), extra_update=xmp(tdm_desc("0", None)))


if __name__ == "__main__":
    main()
