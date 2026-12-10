"""Run the shared JSON test vectors in testdata/."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aipref_resolver import (
    Purpose,
    RobotsTxt,
    Signals,
    parse_robots,
    parse_tdmrep,
    parse_usage_statement,
    resolve,
)
from aipref_resolver.robots import combine_rules

TESTDATA = Path(__file__).resolve().parent.parent / "testdata"
CATEGORIES = [Purpose.TRAIN_AI, Purpose.AI_USE, Purpose.SEARCH]


def _load(name: str) -> list[dict[str, Any]]:
    return json.loads((TESTDATA / name).read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _load("content_usage.json"), ids=lambda c: c["name"])
def test_content_usage(case: dict[str, Any]) -> None:
    stmt = parse_usage_statement(case["input"])
    assert (stmt.error is not None) == case["parse_error"]
    legacy = case.get("legacy", True)
    got = {p.value: stmt.preference(p, legacy=legacy)[0].value for p in CATEGORIES}
    assert got == case["expected"]


def _robots_checks() -> list[tuple[str, str, dict[str, Any]]]:
    return [(c["name"], c["robots"], chk) for c in _load("robots.json") for chk in c["checks"]]


@pytest.mark.parametrize(
    ("name", "text", "chk"),
    _robots_checks(),
    ids=lambda v: v if isinstance(v, str) and not v.startswith(("User", "user", "Disallow")) else "",
)
def test_robots(name: str, text: str, chk: dict[str, Any]) -> None:
    robots = parse_robots(text)
    cr = robots.crawl(chk["url"], chk["ua"])
    assert cr.allowed is chk["crawl"], cr.reason
    if not chk["crawl"]:
        return
    for kind, key in (("content-usage", "content_usage"), ("content-signal", "content_signal")):
        match = robots.preference_rules(chk["url"], chk["ua"], kind)
        expected = chk.get(key, {})
        for p in CATEGORIES:
            got = combine_rules(match.rules, p).value
            assert got == expected.get(p.value, "unspecified"), (kind, p.value)


def _tdm_checks() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(c, chk) for c in _load("tdmrep.json") for chk in c["checks"]]


@pytest.mark.parametrize(("case", "chk"), _tdm_checks(), ids=lambda v: v.get("name", v.get("url", "")))
def test_tdmrep(case: dict[str, Any], chk: dict[str, Any]) -> None:
    f = parse_tdmrep(case["file"])
    assert (f.error is not None) == case["error"]
    v = f.lookup(chk["url"])
    got = v.reservation if v else None
    assert got == chk["reservation"]
    if "policy" in chk:
        assert v is not None and v.policy == chk["policy"]


def _signals(inputs: dict[str, Any]) -> Signals:
    sig = Signals()
    if "robots" in inputs:
        sig.robots = parse_robots(inputs["robots"])
    status = inputs.get("robots_status")
    if status == "unavailable":
        sig.robots = RobotsTxt.unavailable()
    elif status == "unreachable":
        sig.robots = RobotsTxt.unreachable()
    if "tdmrep" in inputs:
        sig.tdmrep = parse_tdmrep(inputs["tdmrep"])
    if "headers" in inputs:
        sig.headers = [tuple(h) for h in inputs["headers"]]
    if "html" in inputs:
        sig.html = inputs["html"]
    return sig


@pytest.mark.parametrize("case", _load("resolve.json"), ids=lambda c: c["name"])
def test_resolve(case: dict[str, Any]) -> None:
    d = resolve(case["url"], case["ua"], case["purpose"], _signals(case["inputs"]))
    assert d.decision.value == case["expected"]["decision"], d.to_dict()
    assert d.rule == case["expected"]["rule"], d.to_dict()


@pytest.mark.parametrize("case", _load("documents.json"), ids=lambda c: c["name"])
def test_documents(case: dict[str, Any]) -> None:
    from aipref_resolver import parse_document

    data = (TESTDATA / "documents" / case["file"]).read_bytes()
    if case.get("truncate"):
        data = data[: -case["truncate"]]
    doc = parse_document(data)
    assert doc.format == case["format"]
    assert (doc.value is not None) is case["present"], doc.warnings
    if doc.value is not None:
        assert doc.value.reservation == case["reservation"]
        assert doc.value.policy == case["policy"]
    if "warning" in case:
        assert any(case["warning"] in w for w in doc.warnings), doc.warnings


@pytest.mark.parametrize("case", _load("tdm_policy.json"), ids=lambda c: c["name"])
def test_tdm_policy(case: dict[str, Any]) -> None:
    from aipref_resolver import parse_tdm_policy

    pol = parse_tdm_policy(case["raw"] if "raw" in case else json.dumps(case["policy"]))
    assert (pol.error is not None) is case["error"]
    if case["error"]:
        return
    assert len(pol.warnings) == case["warnings"], pol.warnings
    got = [p.to_dict() for p in pol.permissions]
    for g, want in zip(got, case["permissions"], strict=True):
        assert g["action"] == want["action"]
        assert g["target"] == want.get("target")
        assert g["duties"] == want["duties"]
        assert g["purposes"] == want["purposes"]
        if "constraints" in want:
            assert g["constraints"] == want["constraints"]
    assert pol.contact == case["contact"]
