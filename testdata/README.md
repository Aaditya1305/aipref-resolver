# Shared test vectors

Language-neutral JSON files for ports of aipref-resolver. Every file has a `description`
field explaining its format; values use the strings `allowed`, `disallowed`, `unspecified`.

| File | What it tests |
|------|---------------|
| `content_usage.json` | Statement of preference parsing (draft-ietf-aipref-vocab-08, RFC 9651 Dictionary), legacy labels |
| `robots.json` | RFC 9309 group selection and Allow/Disallow matching; `Content-Usage` and `Content-Signal` rule selection |
| `tdmrep.json` | `/.well-known/tdmrep.json` parsing and first-match lookup |
| `resolve.json` | End-to-end decisions and the precedence rule applied |

URLs in the vectors are never fetched.
