"""aipref-resolver: may this URL be used for purpose P by crawler UA?

Combines machine-readable opt-out signals (robots.txt RFC 9309, IETF AI
preferences Content-Usage, Cloudflare Content-Signal, W3C TDMRep) into one
decision. The core is pure (no network); see :mod:`aipref_resolver.fetch`
for an optional stdlib fetcher.
"""

from __future__ import annotations

__version__ = "0.4.0"

from .resolve import DEFAULT_TDM_PURPOSES, Decision, Signal, Signals, explain, resolve
from .robots import RobotsStatus, RobotsTxt, parse_content_signal, parse_robots
from .tdmdoc import TdmDocument, parse_document
from .tdmpolicy import TdmPolicy, parse_tdm_policy
from .tdmrep import TDMREP_VERSION, TdmRepFile, parse_tdmrep
from .vocab import (
    ATTACH_REVISION,
    VOCAB_REVISION,
    Pref,
    Purpose,
    UsageStatement,
    parse_usage_statement,
)

__all__ = [
    "__version__",
    "ATTACH_REVISION",
    "VOCAB_REVISION",
    "TDMREP_VERSION",
    "DEFAULT_TDM_PURPOSES",
    "Decision",
    "Pref",
    "Purpose",
    "RobotsStatus",
    "RobotsTxt",
    "Signal",
    "Signals",
    "TdmDocument",
    "TdmPolicy",
    "TdmRepFile",
    "UsageStatement",
    "explain",
    "parse_content_signal",
    "parse_document",
    "parse_robots",
    "parse_tdm_policy",
    "parse_tdmrep",
    "parse_usage_statement",
    "resolve",
]
