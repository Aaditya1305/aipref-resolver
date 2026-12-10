"""TDM Reservation Protocol (W3C TDMRep Community Group Final Report, 2024-05-10).

Covers the three web techniques: ``/.well-known/tdmrep.json`` (Section 6.1),
the ``tdm-reservation``/``tdm-policy`` HTTP header fields (Section 6.2) and
HTML ``<meta>`` elements (Section 6.3), plus the processing priority of
Section 6.7 (file < header < HTML; absence never resets a value).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from html.parser import HTMLParser

from .pathmatch import Pattern, url_match_target

__all__ = [
    "TDMREP_VERSION",
    "TdmRule",
    "TdmRepFile",
    "TdmValue",
    "parse_tdmrep",
    "parse_reservation",
    "tdm_from_headers",
    "tdm_from_html",
]

TDMREP_VERSION = "W3C TDMRep Community Group Final Report 2024-05-10"


def parse_reservation(value: object) -> int | None:
    """Return 0 or 1, or ``None`` if the value is a protocol error (Section 5.1).

    Tolerant: accepts the JSON numbers 0/1 and the strings "0"/"1" (with
    surrounding whitespace). Booleans and anything else are rejected.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value in (0, 1):
        return value
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return int(value.strip())
    return None


@dataclass
class TdmValue:
    """tdm-reservation / tdm-policy found at one layer (file, header or HTML)."""

    source: str
    reservation: int | None
    policy: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "tdm-reservation": self.reservation,
            "tdm-policy": self.policy,
            "detail": self.detail,
        }


@dataclass
class TdmRule:
    """One entry of tdmrep.json."""

    location: Pattern
    reservation: int | None
    policy: str | None
    index: int

    def to_dict(self) -> dict[str, object]:
        return {
            "location": self.location.raw,
            "tdm-reservation": self.reservation,
            "tdm-policy": self.policy,
            "index": self.index,
        }


@dataclass
class TdmRepFile:
    """A parsed ``/.well-known/tdmrep.json``."""

    rules: list[TdmRule] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    def lookup(self, url: str) -> TdmValue | None:
        """Return the first matching rule's value (Section 6.1: first in sequence)."""
        target = url_match_target(url)
        for rule in self.rules:
            if rule.location.matches(target):
                return TdmValue(
                    "tdmrep.json",
                    rule.reservation,
                    rule.policy if rule.reservation == 1 else None,
                    f"rule #{rule.index} location {rule.location.raw!r}",
                )
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "rules": [r.to_dict() for r in self.rules],
            "warnings": list(self.warnings),
            "error": self.error,
        }


def parse_tdmrep(content: str | bytes) -> TdmRepFile:
    """Parse tdmrep.json. Never raises; a broken file yields ``error`` and no rules."""
    out = TdmRepFile()
    try:
        text = content.decode("utf-8-sig") if isinstance(content, bytes) else content.lstrip("﻿")
        data = json.loads(text)
    except (ValueError, UnicodeDecodeError) as exc:
        out.error = f"invalid JSON: {exc}"
        return out
    except RecursionError:  # deeply nested arrays/objects: the json decoder recurses
        out.error = "invalid JSON: nested too deeply"
        return out
    if isinstance(data, dict):
        out.warnings.append("top-level object instead of array; treated as a one-rule array")
        data = [data]
    if not isinstance(data, list):
        out.error = "top-level value is not an array"
        return out
    for i, entry in enumerate(data, start=1):  # 1-based rule numbers in messages
        if not isinstance(entry, dict):
            out.warnings.append(f"rule #{i}: not an object, ignored")
            continue
        loc = entry.get("location")
        if loc is None:
            out.warnings.append(f"rule #{i}: missing 'location', ignored")
            continue
        if not isinstance(loc, str) or not loc:
            out.warnings.append(f"rule #{i}: invalid 'location' {loc!r} (expected non-empty string), ignored")
            continue
        if "tdm-reservation" not in entry:
            out.warnings.append(f"rule #{i}: missing 'tdm-reservation' (treated as unset)")
        res = parse_reservation(entry.get("tdm-reservation"))
        if "tdm-reservation" in entry and res is None:
            out.warnings.append(f"rule #{i}: invalid tdm-reservation {entry['tdm-reservation']!r}")
        policy = entry.get("tdm-policy")
        if policy is not None and not isinstance(policy, str):
            out.warnings.append(f"rule #{i}: tdm-policy is not a string, ignored")
            policy = None
        out.rules.append(TdmRule(Pattern(loc), res, policy, i))
    return out


def tdm_from_headers(headers: dict[str, str]) -> TdmValue | None:
    """Read ``tdm-reservation``/``tdm-policy`` from lower-cased header names."""
    raw = headers.get("tdm-reservation")
    if raw is None:
        return None
    res = parse_reservation(raw)
    policy = headers.get("tdm-policy")
    detail = f"tdm-reservation: {raw.strip()}" + ("" if res is not None else " (invalid, unset)")
    return TdmValue("http-header", res, policy.strip() if policy and res == 1 else None, detail)


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        name = a.get("name", "").strip().lower()
        if name in ("tdm-reservation", "tdm-policy") and name not in self.meta:
            self.meta[name] = a.get("content", "")


def tdm_from_html(html: str) -> TdmValue | None:
    """Read TDMRep ``<meta>`` elements from an HTML document (first occurrence wins)."""
    parser = _MetaParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # pragma: no cover - HTMLParser is very lenient
        return None
    raw = parser.meta.get("tdm-reservation")
    if raw is None:
        return None
    res = parse_reservation(raw)
    policy = parser.meta.get("tdm-policy")
    detail = f'<meta name="tdm-reservation" content="{raw}">' + (
        "" if res is not None else " (invalid, unset)"
    )
    return TdmValue("html-meta", res, policy.strip() if policy and res == 1 else None, detail)
