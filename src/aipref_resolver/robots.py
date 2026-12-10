"""robots.txt parser (RFC 9309) with AI-preference extension rules.

Besides Allow/Disallow, two group rules are understood:

* ``Content-Usage`` from draft-ietf-aipref-attach-05 Section 3, whose value
  is an optional path followed by a vocab-08 statement of preference.
* ``Content-Signal`` from Cloudflare's Content Signals Policy
  (https://contentsignals.org/), whose value is an optional path followed by
  ``search=yes|no, ai-input=yes|no, ai-train=yes|no``.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field

from .pathmatch import Pattern, url_match_target
from .vocab import Pref, Purpose, UsageStatement, combine, parse_usage_statement

__all__ = [
    "RobotsStatus",
    "RobotsTxt",
    "Group",
    "PathRule",
    "PrefRule",
    "ContentSignal",
    "CrawlResult",
    "PrefMatch",
    "parse_robots",
    "parse_content_signal",
    "MAX_ROBOTS_BYTES",
]

#: Parsing limit from RFC 9309 Section 2.5 (500 kibibytes).
MAX_ROBOTS_BYTES = 500 * 1024

_UA_KEYS = {"user-agent", "useragent", "user agent"}
_ALLOW_KEYS = {"allow"}
_DISALLOW_KEYS = {"disallow", "dissallow", "dissalow", "disalow", "diasllow", "disallaw"}
_CU_KEYS = {"content-usage"}
_CS_KEYS = {"content-signal"}
_KNOWN_OTHER = {"sitemap", "crawl-delay", "host", "clean-param", "request-rate", "visit-time"}
_PRODUCT_TOKEN = re.compile(r"[A-Za-z_-]+")


class RobotsStatus(str, enum.Enum):
    """How the robots.txt fetch went (RFC 9309 Section 2.3.1)."""

    PARSED = "parsed"  #: 2xx, content parsed
    UNAVAILABLE = "unavailable"  #: 4xx: crawler MAY access any resource
    UNREACHABLE = "unreachable"  #: 5xx / network error: assume complete disallow


# --- Content-Signal -----------------------------------------------------------

_CS_KEYS_TO_PURPOSE = {
    "search": Purpose.SEARCH,
    "ai-input": Purpose.AI_USE,
    "ai-train": Purpose.TRAIN_AI,
}


@dataclass
class ContentSignal:
    """A parsed Content-Signal value."""

    raw: str
    signals: dict[str, Pref] = field(default_factory=dict)
    ignored: list[str] = field(default_factory=list)

    def preference(self, purpose: Purpose) -> tuple[Pref, str | None]:
        for key, p in _CS_KEYS_TO_PURPOSE.items():
            if p is purpose and key in self.signals:
                return self.signals[key], key
        return Pref.UNSPECIFIED, None

    def to_dict(self) -> dict[str, object]:
        return {
            "raw": self.raw,
            "signals": {k: v.value for k, v in self.signals.items()},
            "ignored": list(self.ignored),
        }


def parse_content_signal(value: str) -> ContentSignal:
    """Parse ``key=yes|no`` pairs separated by commas (tolerant).

    Keys and values are compared case-insensitively; whitespace is ignored.
    Unknown keys or values other than yes/no are recorded in ``ignored``.
    If a key repeats, the most restrictive value is kept.
    """
    cs = ContentSignal(raw=value.strip())
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        key, sep, val = part.partition("=")
        key = key.strip().lower()
        val = val.strip().lower()
        if not sep or val not in ("yes", "no"):
            cs.ignored.append(part)
            continue
        pref = Pref.ALLOWED if val == "yes" else Pref.DISALLOWED
        if key in cs.signals:
            pref = combine([cs.signals[key], pref])
        cs.signals[key] = pref
        if key not in _CS_KEYS_TO_PURPOSE:
            cs.ignored.append(part)
    return cs


# --- data model -----------------------------------------------------------------


@dataclass
class PathRule:
    """An Allow or Disallow rule."""

    allow: bool
    pattern: Pattern
    line: int

    def to_dict(self) -> dict[str, object]:
        return {
            "type": "allow" if self.allow else "disallow",
            "path": self.pattern.raw,
            "line": self.line,
        }


@dataclass
class PrefRule:
    """A Content-Usage or Content-Signal rule with an optional path."""

    kind: str  # "content-usage" | "content-signal"
    pattern: Pattern
    value: UsageStatement | ContentSignal
    line: int

    def preference(self, purpose: Purpose, legacy: bool = True) -> tuple[Pref, str | None]:
        if isinstance(self.value, UsageStatement):
            return self.value.preference(purpose, legacy=legacy)
        return self.value.preference(purpose)

    def to_dict(self) -> dict[str, object]:
        return {
            "type": self.kind,
            "path": self.pattern.raw,
            "line": self.line,
            "value": self.value.to_dict(),
        }


@dataclass
class Group:
    """A robots.txt group: one or more user-agent lines and their rules."""

    user_agents: list[str] = field(default_factory=list)
    rules: list[PathRule] = field(default_factory=list)
    prefs: list[PrefRule] = field(default_factory=list)
    line: int = 0


@dataclass
class CrawlResult:
    """Outcome of the Allow/Disallow evaluation for one URL."""

    allowed: bool
    rule: PathRule | None
    groups: list[str]
    reason: str


@dataclass
class PrefMatch:
    """Content-Usage / Content-Signal rules applying to a URL (longest path)."""

    kind: str
    rules: list[PrefRule]
    groups: list[str]


@dataclass
class RobotsTxt:
    """A parsed robots.txt file, or a record that it was unavailable/unreachable."""

    status: RobotsStatus = RobotsStatus.PARSED
    groups: list[Group] = field(default_factory=list)
    orphan_lines: list[tuple[int, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    http_status: int | None = None

    @classmethod
    def unavailable(cls, http_status: int | None = None) -> RobotsTxt:
        return cls(status=RobotsStatus.UNAVAILABLE, http_status=http_status)

    @classmethod
    def unreachable(cls, http_status: int | None = None) -> RobotsTxt:
        return cls(status=RobotsStatus.UNREACHABLE, http_status=http_status)

    # -- group selection (RFC 9309 2.2.1) ----------------------------------------
    def select_groups(self, product_token: str) -> tuple[list[Group], list[str]]:
        """Return the groups that apply to ``product_token`` and their UA values.

        Groups whose user-agent matches the product token case-insensitively
        are merged; otherwise the ``*`` groups apply; otherwise none.
        """
        token = product_token.strip().lower()
        specific = [g for g in self.groups if any(_ua_name(ua) == token for ua in g.user_agents)]
        if specific:
            return specific, sorted({ua for g in specific for ua in g.user_agents})
        star = [g for g in self.groups if "*" in [ua.strip() for ua in g.user_agents]]
        return star, (["*"] if star else [])

    def crawl(self, url: str, product_token: str) -> CrawlResult:
        """Evaluate Allow/Disallow for ``url`` (RFC 9309 2.2.2)."""
        if self.status is RobotsStatus.UNAVAILABLE:
            return CrawlResult(True, None, [], "robots.txt unavailable (4xx): RFC 9309 2.3.1.3")
        if self.status is RobotsStatus.UNREACHABLE:
            return CrawlResult(False, None, [], "robots.txt unreachable (5xx/network): RFC 9309 2.3.1.4")
        target = url_match_target(url)
        if target == "/robots.txt":
            return CrawlResult(True, None, [], "/robots.txt is implicitly allowed")
        groups, names = self.select_groups(product_token)
        best: PathRule | None = None
        for g in groups:
            for r in g.rules:
                if not r.pattern.matches(target):
                    continue
                if best is None or r.pattern.specificity > best.pattern.specificity:
                    best = r
                elif r.pattern.specificity == best.pattern.specificity and r.allow and not best.allow:
                    best = r  # equivalent allow and disallow: allow wins
        if not groups:
            return CrawlResult(True, None, names, "no matching group")
        if best is None:
            return CrawlResult(True, None, names, "no matching rule in group")
        verb = "allow" if best.allow else "disallow"
        return CrawlResult(best.allow, best, names, f"longest match: {verb}: {best.pattern.raw}")

    def preference_rules(self, url: str, product_token: str, kind: str) -> PrefMatch:
        """Return the ``kind`` rules with the longest matching path.

        Rules without a path match every URL with length 0. Several rules with
        the same (longest) path all apply and are later combined most-restrictively
        (attach-05 Section 3.1).
        """
        if self.status is not RobotsStatus.PARSED:
            return PrefMatch(kind, [], [])
        target = url_match_target(url)
        groups, names = self.select_groups(product_token)
        best_len = -1
        chosen: list[PrefRule] = []
        for g in groups:
            for r in g.prefs:
                if r.kind != kind or not r.pattern.matches(target):
                    continue
                if r.pattern.specificity > best_len:
                    best_len = r.pattern.specificity
                    chosen = [r]
                elif r.pattern.specificity == best_len:
                    chosen.append(r)
        return PrefMatch(kind, chosen, names)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "http_status": self.http_status,
            "groups": [
                {
                    "user_agents": g.user_agents,
                    "line": g.line,
                    "rules": [r.to_dict() for r in g.rules],
                    "preferences": [p.to_dict() for p in g.prefs],
                }
                for g in self.groups
            ],
            "warnings": list(self.warnings),
        }


def _ua_name(value: str) -> str:
    """Normalize a user-agent line value to its product token (lowercase)."""
    v = value.strip()
    if v == "*":
        return "*"
    m = _PRODUCT_TOKEN.match(v)
    return m.group(0).lower() if m else v.lower()


def _split_pref_value(value: str) -> tuple[str, str]:
    """Split ``[path SP] preference`` per attach-05 Section 3.2."""
    if value.startswith("/"):
        m = re.search(r"[ \t]", value)
        if m is None:
            return value, ""
        return value[: m.start()], value[m.end() :].strip()
    return "", value.strip()


def parse_robots(content: str | bytes) -> RobotsTxt:
    """Parse robots.txt content. Never raises; problems become ``warnings``."""
    robots = RobotsTxt()
    if isinstance(content, bytes):
        if len(content) > MAX_ROBOTS_BYTES:
            robots.warnings.append(f"file larger than {MAX_ROBOTS_BYTES} bytes; truncated")
            content = content[:MAX_ROBOTS_BYTES]
        text = content.decode("utf-8", errors="replace")
    else:
        text = content
        if len(text.encode("utf-8")) > MAX_ROBOTS_BYTES:
            robots.warnings.append(f"file larger than {MAX_ROBOTS_BYTES} bytes; truncated")
            text = text.encode("utf-8")[:MAX_ROBOTS_BYTES].decode("utf-8", errors="ignore")
    text = text.lstrip("﻿")
    if re.match(r"\s*<(!doctype|html|head|body|\?xml)", text, re.IGNORECASE):
        robots.warnings.append("content looks like HTML/XML, not robots.txt (bot challenge or error page?)")

    current: Group | None = None
    last_was_ua = False
    for lineno, raw_line in enumerate(re.split(r"\r\n|\r|\n", text), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        if not sep:
            robots.warnings.append(f"line {lineno}: no ':' separator, ignored")
            continue
        key = re.sub(r"[ \t]+", " ", key.strip().lower())
        value = value.strip()
        if key in _UA_KEYS:
            if current is None or not last_was_ua:
                current = Group(line=lineno)
                robots.groups.append(current)
            current.user_agents.append(value)
            last_was_ua = True
            continue
        last_was_ua = False
        if key in _ALLOW_KEYS or key in _DISALLOW_KEYS or key in _CU_KEYS or key in _CS_KEYS:
            if current is None:
                robots.orphan_lines.append((lineno, line))
                robots.warnings.append(f"line {lineno}: '{key}' outside any group, ignored")
                continue
            if key in _ALLOW_KEYS or key in _DISALLOW_KEYS:
                if value == "":
                    continue  # empty path matches nothing
                current.rules.append(PathRule(key in _ALLOW_KEYS, Pattern(value), lineno))
            elif key in _CU_KEYS:
                path, pref = _split_pref_value(value)
                stmt = parse_usage_statement(pref)
                if stmt.error:
                    robots.warnings.append(f"line {lineno}: Content-Usage parse error: {stmt.error}")
                current.prefs.append(PrefRule("content-usage", Pattern(path), stmt, lineno))
            else:
                path, pref = _split_pref_value(value)
                sig = parse_content_signal(pref)
                if sig.ignored:
                    robots.warnings.append(
                        f"line {lineno}: Content-Signal ignored parts: {', '.join(sig.ignored)}"
                    )
                current.prefs.append(PrefRule("content-signal", Pattern(path), sig, lineno))
        elif key not in _KNOWN_OTHER:
            robots.warnings.append(f"line {lineno}: unknown key '{key}', ignored")
    return robots


def combine_rules(rules: list[PrefRule], purpose: Purpose, legacy: bool = True) -> Pref:
    """Combine the preferences of several rules most-restrictively."""
    return combine(r.preference(purpose, legacy)[0] for r in rules)
