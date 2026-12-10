# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow SemVer.

## [0.3.2] - 2026-12-10

### Fixed
- An HTML page is no longer parsed as a PDF because `%PDF-` appears in its first 1024 bytes (for example in a
  `<title>` or a code sample); that let XMP shown on the page override the page's own `tdm-reservation`.
  `Fetcher.fill_resource()` and the Scrapy middleware now sniff content only when the declared type is generic
  or missing, and only for a body that starts with `%PDF-`. New helper `aipref_resolver.fetch.wants_document()`.
- PDF: an XMP packet of an object that a later incremental update redefines (same object number) is stale
  and ignored, so an update that removes `tdm:reservation` is honoured. Without a visible Catalog, a later
  packet with no reservation now produces a warning instead of passing silently. The golden vector
  "PDF incremental update" now expects the "replaced by an incremental update" warning.
- TDM Policy: single-element JSON-LD arrays (`"action": ["compensate"]`, `"rightOperand": ["tdm:research"]`,
  operands, `target`) are unwrapped instead of being dropped with misleading warnings; of several values the
  first is used, with a warning.

### Tests
- Regression tests for the above, for the reported `'[' * 200000 + ']' * 200000` policy input, and a
  Fetcher-level test for the robots.txt truncation warning (RFC 9309 2.5).

## [0.3.1] - 2026-12-10

### Security
- Damaged or truncated EPUBs (no usable central directory) no longer inflate every member: local headers are
  indexed only, and `mimetype`, `container.xml` and the OPF are decompressed lazily under a 12 MiB total cap.
  A 618 KB file with 150 deflated 4 MiB members used to peak at about 600 MiB. Members with a data descriptor
  no longer copy the rest of the file. FlateDecode metadata streams in a PDF share a 16 MiB total cap.
- `parse_tdm_policy()` and `parse_tdmrep()` no longer raise `RecursionError` on deeply nested JSON (a hostile
  tdmrep.json or policy could end a `batch` run); the error is reported in `.error`.
- XML that declares entities is rejected in any encoding; the byte search for `<!ENTITY` missed UTF-16.
- `--fetch-policy` / `Fetcher.fill_policies()` do not fetch a policy on another host that is or resolves to a
  private, loopback or link-local address (`Fetcher(allow_private_policy_hosts=True)` to allow). New helper
  `aipref_resolver.fetch.is_private_host()`. The README documents the remaining SSRF limits.

### Fixed
- PDF: only the document-level XMP (the stream referenced by the Catalog's `/Metadata`) is used. An image,
  page or form `/Metadata` packet placed after it could lift the document's reservation. Without a visible
  Catalog, a later packet can no longer lift an earlier `tdm:reservation` 1.
- TDM Policy: top-level `uid`, `profile` and `assigner` (and the assigner's `uid`) are accepted as `odrl:`
  compact IRIs and full IRIs too, as documented; this removes false MUST warnings.

### Documentation
- `scripts/make_document_vectors.py` output is not byte-identical across zlib builds; documented.

## [0.3.0] - 2026-12-10

### Added
- TDMRep metadata in EPUB 2, EPUB 3 and PDF files (TDMRep Sections 6.4, 6.5, 6.6): new
  `parse_document()` / `TdmDocument` (`aipref_resolver.tdmdoc`). Per Section 6.7 these values supersede
  tdmrep.json, the HTTP header and HTML `<meta>`. Handles the EPUB 3 `package/@prefix` mapping, both TDMRep
  namespace spellings, XMP element and attribute forms, `FlateDecode` metadata streams, PDF incremental
  updates and truncated EPUBs (read from the local file headers). `Signals.document` carries the result.
- The fetcher reads EPUB/PDF responses up to 16 MiB (`Fetcher(max_document_bytes=...)`) and parses them;
  the Scrapy middleware parses EPUB/PDF responses too. CLI: `--document-file`.
- TDM Policy support (TDMRep Section 7): `parse_tdm_policy()` / `TdmPolicy` validate the ODRL Offer
  (context, uid, type, profile, assigner vCard, permissions, `tdm:mine`, `obtainConsent` / `compensate`
  duties, `tdm:research` / `tdm:non-research` constraints) and summarise it. `Fetcher.policy()`,
  `Fetcher.fill_policies()`, `Fetcher.signals(fetch_policy=True)`, `Signals.policies` and
  `tdm_policy_urls()`. CLI: `--fetch-policy` (check, explain, batch) and `--policy-file`. The summary is
  shown next to the TDMRep signal and in `explain`; a policy never changes the decision.
- Shared vectors `testdata/documents.json` (+ 14 generated EPUB/PDF files, `scripts/make_document_vectors.py`)
  and `testdata/tdm_policy.json`; fuzz tests for the new parsers.

### Fixed
- A robots.txt cut at the 500 KiB limit by the fetcher now carries the "truncated" warning (the fetcher
  read exactly the limit, so the parser never noticed).

## [0.2.1] - 2026-12-10

### Fixed
- `batch` / `check`: a URL containing a space or control character (for example `http://host/a b`) crashed
  with an uncaught `http.client.InvalidURL`, aborting the whole batch with exit code 1 (the same code as
  `--fail-on disallowed`). `batch` now reports such lines as `INVALID` (exit 2) and carries on; `check` exits 2
  with a usage error. `Fetcher.get` also catches `http.client.HTTPException` and never raises for a bad URL.
- Output no longer raises `UnicodeEncodeError` on a legacy console encoding (cp1252 stdout when piped on
  Windows): stdout/stderr are switched to backslash escapes for unencodable characters.
- Non-ASCII URLs (`http://host/café`, IDN hosts) are now fetched as IRIs converted per RFC 3987 instead of
  failing inside `urllib` and silently yielding `unspecified`. A resource that could not be fetched now adds a
  warning to the decision (new `Signals.warnings`, `Fetcher.fill_resource`).
- `batch` text output: control characters such as TAB inside a URL line are escaped, so every row has exactly
  three TAB-separated fields.
- `--timeout` and `--delay` reject nan, inf and negative values (exit 2). `--delay` now spaces out every request,
  including the robots.txt and tdmrep.json fetches of a new origin (it was only applied before resource fetches).

### Changed
- Documented that an invalid URL line (exit 2) wins over `--fail-on`.
- Fuzz tests: `AIPREF_FUZZ_ROUNDS` and `AIPREF_FUZZ_SEED` environment variables select the round count and
  seed; new fuzz and regression tests cover `batch` lines with spaces, control characters and non-ASCII text.

## [0.2.0] - 2026-12-10

### Added
- CLI `aipref-resolver batch FILE|-`: check a list of URLs (one per line, `#` comments allowed, `-` for
  stdin) with one shared robots.txt / tdmrep.json cache per origin. Prints `DECISION<TAB>url<TAB>rule`
  or JSON Lines (`--json`), a summary on stderr, `--fail-on disallowed|unspecified` for CI use,
  `--no-resource` and `--delay`. Invalid lines are reported and make the exit code 2.
- Seeded fuzz tests (`tests/test_fuzz.py`): random bytes, grammar token soups and mutations of the
  shared test vectors are fed to every parser and to `resolve`/`explain`. They must never raise
  (the RFC 9651 parser may only raise `SFVParseError`). No crashes were found.

## [0.1.1] - 2026-12-10

### Fixed
- CLI: a missing or unreadable `--robots-file`, `--tdmrep-file` or `--html-file` now prints a clean
  error and exits 2 instead of a traceback.
- CLI: a malformed `--header` now exits 2 (usage error) instead of 1, which meant "disallowed".
  All exit codes are documented in the README and `--help`.
- TDMRep: a rule whose `location` is not a string now warns "invalid 'location' (expected
  non-empty string)" instead of "missing 'location'"; rule numbers in messages and `index` are 1-based.

## [0.1.0] - 2026-12-10

### Added
- Pure, network-free core: `resolve(url, product_token, purpose, signals)` returning
  allowed / disallowed / unspecified, the contributing signals and the precedence rule.
- Parsers: robots.txt (RFC 9309) with `Content-Usage` (draft-ietf-aipref-attach-05) and
  `Content-Signal` (Cloudflare Content Signals) rules; RFC 9651 Dictionary parser for the
  draft-ietf-aipref-vocab-08 statement format (with optional fallback for labels of earlier
  drafts); W3C TDMRep `tdmrep.json`, `tdm-reservation` header and HTML `<meta>`.
- Optional stdlib fetcher with per-origin caching of robots.txt and tdmrep.json.
- Optional Scrapy downloader middleware (`aipref-resolver[scrapy]`).
- CLI `aipref-resolver check` / `aipref-resolver explain` with JSON output and offline mode.
- Shared JSON test vectors in `testdata/`.
- Real-world survey script and results for 42 well-known sites.
