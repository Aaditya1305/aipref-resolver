# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow SemVer.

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
