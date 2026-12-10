"""Path normalization and robots.txt-style pattern matching (RFC 9309 2.2.2/2.2.3).

TDMRep (Section 6.1.1) reuses the same matching rules for ``location``.
"""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlsplit

__all__ = ["normalize_path", "url_match_target", "Pattern", "glob_match"]

_UNRESERVED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_HEX = set("0123456789abcdefABCDEF")


def normalize_path(path: str) -> str:
    """Normalize a URI path (or robots pattern) for octet comparison.

    * Non-ASCII characters, controls and SP are percent-encoded as UTF-8.
    * Percent-encoded unreserved characters are decoded (RFC 9309 2.2.2).
    * Remaining percent-escapes get upper-case hex digits.
    """
    out: list[str] = []
    i = 0
    n = len(path)
    while i < n:
        c = path[i]
        if c == "%" and _is_hex2(path, i + 1):
            ch = chr(int(path[i + 1 : i + 3], 16))
            if ch in _UNRESERVED:
                out.append(ch)
            else:
                out.append("%" + path[i + 1 : i + 3].upper())
            i += 3
            continue
        if ord(c) > 0x7E or ord(c) <= 0x20:
            out.extend(f"%{b:02X}" for b in c.encode("utf-8"))
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _is_hex2(s: str, j: int) -> bool:
    return j + 1 < len(s) and s[j] in _HEX and s[j + 1] in _HEX


def url_match_target(url: str) -> str:
    """Return the normalized path-plus-query of ``url`` used for matching."""
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return normalize_path(path)


@lru_cache(maxsize=4096)
def _split(pattern: str) -> tuple[tuple[str, ...], bool]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    return tuple(body.split("*")), anchored


def glob_match(pattern: str, target: str) -> bool:
    """Does ``target`` start with a match of the robots.txt ``pattern``?

    ``*`` matches any sequence of characters and a trailing ``$`` anchors the end
    (RFC 9309 2.2.3). Runs in roughly linear time: the literal pieces between the
    wildcards are located greedily, leftmost first, which is exact for patterns that
    only contain ``*``. A backtracking regex (``.*a.*a.*b``) is exponential in the
    number of wildcards, so a hostile robots.txt could stall a crawler.
    """
    pieces, anchored = _split(pattern)
    first = pieces[0]
    if not target.startswith(first):
        return False
    if len(pieces) == 1:
        return not anchored or len(target) == len(first)
    pos = len(first)
    middle = pieces[1:-1] if anchored else pieces[1:]
    for piece in middle:
        if not piece:
            continue
        found = target.find(piece, pos)
        if found < 0:
            return False
        pos = found + len(piece)
    if anchored:
        last = pieces[-1]
        return len(target) - len(last) >= pos and target.endswith(last)
    return True


class Pattern:
    """A robots.txt path pattern supporting ``*`` and a trailing ``$``."""

    __slots__ = ("norm", "raw")

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.norm = normalize_path(raw)

    @property
    def specificity(self) -> int:
        """Length in octets of the normalized pattern (most octets = most specific)."""
        return len(self.norm)

    def matches(self, target: str) -> bool:
        """Match a normalized path from :func:`url_match_target`."""
        if not self.norm:
            return True
        if "*" not in self.norm and not self.norm.endswith("$"):
            return target.startswith(self.norm)
        return glob_match(self.norm, target)

    def __repr__(self) -> str:
        return f"Pattern({self.raw!r})"
