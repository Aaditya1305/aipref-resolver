"""Purposes, preference values and the IETF AI preference vocabulary.

Implements the exemplary serialization and processing algorithm of
draft-ietf-aipref-vocab-08 (Sections 6 and 6.5), with an optional tolerant
fallback for labels used by earlier draft revisions.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass, field

from .sfv import Item, SFVParseError, Token, parse_dictionary

__all__ = [
    "Purpose",
    "Pref",
    "VOCAB_REVISION",
    "ATTACH_REVISION",
    "UsageStatement",
    "parse_usage_statement",
    "combine",
]

#: Revision of draft-ietf-aipref-vocab implemented by default.
VOCAB_REVISION = "draft-ietf-aipref-vocab-08"
#: Revision of draft-ietf-aipref-attach implemented.
ATTACH_REVISION = "draft-ietf-aipref-attach-05"


class Purpose(str, enum.Enum):
    """A use the caller wants to make of a URL.

    ``TRAIN_AI``, ``AI_USE`` and ``SEARCH`` are the usage categories of
    draft-ietf-aipref-vocab-08 (labels ``train-ai``, ``ai-use``, ``search``).
    ``CRAWL`` only asks whether robots.txt permits fetching the URL.
    """

    TRAIN_AI = "train-ai"
    AI_USE = "ai-use"
    SEARCH = "search"
    CRAWL = "crawl"

    @classmethod
    def parse(cls, value: str | Purpose) -> Purpose:
        """Parse a purpose name or one of its documented aliases."""
        if isinstance(value, Purpose):
            return value
        v = value.strip().lower().replace("_", "-")
        alias = _PURPOSE_ALIASES.get(v, v)
        try:
            return cls(alias)
        except ValueError:
            names = sorted({p.value for p in cls} | set(_PURPOSE_ALIASES))
            raise ValueError(f"unknown purpose {value!r}; expected one of {names}") from None


# Aliases accepted on input. ``train-genai`` maps to ``train-ai`` because the
# vocab-08 "AI Training" category is defined as training *generative* models.
# ``ai-train``/``ai-input`` are the Cloudflare Content Signals names.
_PURPOSE_ALIASES = {
    "train-genai": "train-ai",
    "ai-train": "train-ai",
    "training": "train-ai",
    "ai-input": "ai-use",
    "rag": "ai-use",
    "fetch": "crawl",
}


class Pref(str, enum.Enum):
    """Three-valued preference outcome (vocab-08 Section 3)."""

    ALLOWED = "allowed"
    DISALLOWED = "disallowed"
    UNSPECIFIED = "unspecified"


def combine(values: Iterable[Pref]) -> Pref:
    """Combine preferences: most restrictive wins (vocab-08 Section 5.1)."""
    vals = list(values)
    if Pref.DISALLOWED in vals:
        return Pref.DISALLOWED
    if Pref.ALLOWED in vals:
        return Pref.ALLOWED
    return Pref.UNSPECIFIED


# Labels of earlier vocab revisions that the tolerant mode understands.
# train-genai: vocab-02/03 "Generative AI Training", which matches the
#              vocab-08 definition of train-ai (generative models only).
# bots / all:  vocab-03/04 resp. vocab-02 "Automated Processing", defined as the
#              parent of every other category; used only as a fallback.
_LEGACY_TRAIN = ("train-genai",)
_LEGACY_UMBRELLA = ("bots", "all")


@dataclass
class UsageStatement:
    """A parsed statement of preference in the vocab-08 exemplary format.

    ``labels`` maps every dictionary key with a Token value ``y``/``n`` to its
    preference; other values are kept in ``ignored`` for diagnostics.
    """

    raw: str
    labels: dict[str, Pref] = field(default_factory=dict)
    ignored: list[str] = field(default_factory=list)
    error: str | None = None

    def preference(self, purpose: Purpose, legacy: bool = True) -> tuple[Pref, str | None]:
        """Return the preference for ``purpose`` and the label that decided it.

        With ``legacy=True`` labels from earlier vocab drafts are consulted
        when the current label is absent (see module docs / README).
        """
        if purpose is Purpose.CRAWL or self.error is not None:
            return Pref.UNSPECIFIED, None
        label = purpose.value
        found: list[tuple[Pref, str]] = []
        if label in self.labels:
            found.append((self.labels[label], label))
        if legacy and purpose is Purpose.TRAIN_AI:
            found += [(self.labels[lab], lab) for lab in _LEGACY_TRAIN if lab in self.labels]
        if found:
            result = combine(p for p, _ in found)
            deciding = next(lab for p, lab in found if p is result)
            return result, deciding
        if legacy:
            for lab in _LEGACY_UMBRELLA:
                if lab in self.labels:
                    return self.labels[lab], lab
        return Pref.UNSPECIFIED, None

    def to_dict(self) -> dict[str, object]:
        return {
            "raw": self.raw,
            "labels": {k: v.value for k, v in self.labels.items()},
            "ignored": list(self.ignored),
            "error": self.error,
        }


def parse_usage_statement(value: str | bytes) -> UsageStatement:
    """Parse a statement of preference (vocab-08 Section 6.5).

    Parsing never raises: if the Dictionary fails to parse, all preferences
    are unknown and ``error`` is set (vocab-08 Section 6.5.1).
    """
    raw = value.decode("latin-1") if isinstance(value, bytes) else value
    stmt = UsageStatement(raw=raw.strip())
    try:
        parsed = parse_dictionary(value.strip() if isinstance(value, bytes) else raw.strip())
    except SFVParseError as exc:
        stmt.error = str(exc)
        return stmt
    for key, member in parsed.items():
        if isinstance(member, Item) and isinstance(member.value, Token):
            if member.value == "y":
                stmt.labels[key] = Pref.ALLOWED
                continue
            if member.value == "n":
                stmt.labels[key] = Pref.DISALLOWED
                continue
        stmt.ignored.append(key)
    return stmt
