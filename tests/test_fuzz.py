"""Robustness tests: no parser or resolver may raise on malformed input.

Stdlib only and seeded, so failures are reproducible. Inputs are random bytes,
random token soups built from the grammar's own punctuation, and byte-level
mutations of the real test vectors.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from aipref_resolver import (
    Pref,
    Purpose,
    Signals,
    explain,
    parse_content_signal,
    parse_robots,
    parse_tdmrep,
    parse_usage_statement,
    resolve,
)
from aipref_resolver.cli import main
from aipref_resolver.pathmatch import Pattern, normalize_path, url_match_target
from aipref_resolver.sfv import SFVParseError, parse_dictionary
from aipref_resolver.tdmrep import tdm_from_html

#: Override with e.g. ``AIPREF_FUZZ_ROUNDS=8000 AIPREF_FUZZ_SEED=1 pytest tests/test_fuzz.py`` for a long run.
ROUNDS = int(os.environ.get("AIPREF_FUZZ_ROUNDS", "400"))
SEED = int(os.environ.get("AIPREF_FUZZ_SEED", "20261210"))
DATA = Path(__file__).resolve().parent.parent / "testdata"

_ALPHABET = [
    "User-agent: ",
    "user-agent:*",
    "Allow: ",
    "Disallow: ",
    "Content-Usage: ",
    "Content-Signal: ",
    "train-ai=n",
    "ai-use=y",
    "search=?0",
    "ai-train=yes",
    "/",
    "/a/*",
    "$",
    "*",
    "%",
    "%zz",
    "%C3%A9",
    "?",
    "=",
    ",",
    ";",
    "(",
    ")",
    '"',
    "\\",
    ":",
    "#",
    "\r",
    "\n",
    "\r\n",
    "\x00",
    "\ufeff",
    "é",
    " ",
    "\t",
    "{",
    "}",
    "[",
    "]",
    "null",
    '"tdm-reservation"',
    '"location"',
    "1",
    "-1",
    "1e999",
    "<meta name=",
    "<",
    ">",
    "tdm-reservation",
]


def _soup(rng: random.Random) -> str:
    return "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 40)))


def _random_bytes(rng: random.Random) -> bytes:
    return bytes(rng.randrange(256) for _ in range(rng.randint(0, 200)))


def _mutate(rng: random.Random, data: bytes) -> bytes:
    b = bytearray(data)
    for _ in range(rng.randint(1, 6)):
        op = rng.choice(["flip", "drop", "insert", "dup", "trunc"])
        if not b:
            break
        i = rng.randrange(len(b))
        if op == "flip":
            b[i] = rng.randrange(256)
        elif op == "drop":
            del b[i]
        elif op == "insert":
            b[i:i] = rng.choice(_ALPHABET).encode("utf-8")
        elif op == "dup":
            j = min(len(b), i + rng.randint(1, 30))
            b[i:i] = b[i:j]
        else:
            del b[i:]
    return bytes(b)


def _inputs(rng: random.Random, seeds: list[bytes]) -> list[bytes]:
    out = [b"", b"\x00", b"\xff\xfe", b"\n" * 50, b"a" * 5000, b"(" * 300, b'"' * 301]
    for _ in range(ROUNDS):
        out.append(_soup(rng).encode("utf-8", errors="surrogatepass"))
        out.append(_random_bytes(rng))
        if seeds:
            out.append(_mutate(rng, rng.choice(seeds)))
    return out


def _vector_strings(path: str, *keys: str) -> list[bytes]:
    """Collect string values stored under ``keys`` anywhere in a vector file."""
    found: list[bytes] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in keys and isinstance(v, str):
                    found.append(v.encode("utf-8"))
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads((DATA / path).read_text(encoding="utf-8")))
    return found


def _check_all(fn: Callable[[bytes], object], seeds: list[bytes]) -> None:
    rng = random.Random(SEED)
    for data in _inputs(rng, seeds):
        try:
            fn(data)
        except Exception as exc:  # pragma: no cover - only on failure
            pytest.fail(f"{fn.__name__ if hasattr(fn, '__name__') else fn} raised {exc!r} on {data!r}")


def test_vector_seeds_exist() -> None:
    assert _vector_strings("robots.json", "robots")
    assert _vector_strings("tdmrep.json", "tdmrep", "file")


def test_fuzz_robots_parser() -> None:
    seeds = _vector_strings("robots.json", "robots") + [
        (p.read_bytes()) for p in (DATA.parent / "examples").glob("robots.txt")
    ]

    def run(data: bytes) -> None:
        r = parse_robots(data)
        r.to_dict()
        r.crawl("https://example.com/a?b=%zz", "MyBot")
        r.crawl("https://example.com", "*")

    _check_all(run, seeds)


def test_fuzz_content_signal_and_usage() -> None:
    seeds = _vector_strings("content_usage.json", "value", "input", "statement")

    def run(data: bytes) -> None:
        text = data.decode("utf-8", errors="replace")
        parse_content_signal(text)
        st = parse_usage_statement(data)
        st.to_dict()
        for purpose in Purpose:
            if purpose is not Purpose.CRAWL:
                st.preference(purpose)
                st.preference(purpose, legacy=False)

    _check_all(run, seeds)


def test_fuzz_sfv_dictionary_only_raises_parse_error() -> None:
    rng = random.Random(SEED + 1)
    for data in _inputs(rng, _vector_strings("content_usage.json", "value", "input", "statement")):
        with contextlib.suppress(SFVParseError):
            parse_dictionary(data)


def test_fuzz_tdmrep() -> None:
    seeds = _vector_strings("tdmrep.json", "tdmrep", "file") + [
        p.read_bytes() for p in (DATA.parent / "examples").glob("tdmrep.json")
    ]

    def run(data: bytes) -> None:
        f = parse_tdmrep(data)
        f.to_dict()
        f.lookup("https://example.com/a/b?c=1")
        tdm_from_html(data.decode("utf-8", errors="replace"))

    _check_all(run, seeds)


def test_fuzz_tdmrep_json_shapes() -> None:
    """Valid JSON of unexpected shape must be reported, not crash."""
    shapes = [
        "null",
        "true",
        "1",
        '"s"',
        "[]",
        "{}",
        "[null, 1, [], {}]",
        '[{"location": 5, "tdm-reservation": 1}]',
        '[{"location": "/", "tdm-reservation": {"x": 1}}]',
        '[{"location": "/", "tdm-reservation": [1], "tdm-policy": 3}]',
        '[{"location": null}]',
        '{"location": "/", "tdm-reservation": "1"}',
        '[{"location": "/", "tdm-reservation": 1e999}]',
        "[" * 500 + "]" * 500,
    ]
    for s in shapes:
        parse_tdmrep(s).to_dict()


def test_fuzz_pathmatch() -> None:
    rng = random.Random(SEED + 2)
    for _ in range(ROUNDS * 2):
        raw = _soup(rng)
        pat = Pattern(raw)
        target = normalize_path(_soup(rng))
        pat.matches(target)
        pat.specificity  # noqa: B018 - property or attribute access must not raise
        url_match_target("https://example.com/" + _soup(rng))


def test_fuzz_resolve_end_to_end() -> None:
    rng = random.Random(SEED + 3)
    robots_seeds = _vector_strings("robots.json", "robots")
    tdm_seeds = _vector_strings("tdmrep.json", "tdmrep", "file")
    header_names = ["Content-Usage", "tdm-reservation", "tdm-policy", "X-Other"]
    urls = [
        "https://example.com/",
        "https://example.com/a/b?c=d",
        "http://x.test:8080/%zz",
        "https://é.test/ü",
    ]
    for _ in range(ROUNDS):
        robots_data = _mutate(rng, rng.choice(robots_seeds)) if robots_seeds else _soup(rng).encode()
        tdm_data = _mutate(rng, rng.choice(tdm_seeds)) if tdm_seeds else _soup(rng).encode()
        sig = Signals(
            robots=parse_robots(robots_data),
            tdmrep=parse_tdmrep(tdm_data),
            headers=[(rng.choice(header_names), _soup(rng)) for _ in range(rng.randint(0, 3))],
            html=_soup(rng),
        )
        url = rng.choice(urls)
        token = rng.choice(["*", "MyBot", "GPTBot", _soup(rng)])
        for purpose in Purpose:
            d = resolve(url, token, purpose, sig, legacy_vocab=rng.random() < 0.5)
            assert d.decision in set(Pref)
            json.dumps(d.to_dict())
        json.dumps(explain(url, token, sig))


def test_fuzz_batch_lines_never_crash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Random URL-ish lines through ``batch`` (closed local port: no real network traffic)."""
    rng = random.Random(SEED + 4)
    alphabet = list(" \t\x00\x01\x7f\x85\u00a0\u00e9\u65e5\ufffd%?#/:@[]\\") + list("abcXYZ019.-_~")
    lines = []
    for _ in range(max(20, ROUNDS // 4)):
        tail = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
        head = rng.choice(
            [
                "http://127.0.0.1:1/",
                "http:///",
                "http://[::1/",
                "http://h:99999/",
                "x",
            ]
        )
        lines.append(head + tail)
    urls = tmp_path / "fuzz.txt"
    urls.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for extra in (["--json"], ["--no-resource", "--fail-on", "unspecified"]):
        rc = main(["batch", str(urls), "-p", "search", "--timeout", "1", *extra])
        assert rc in (0, 1, 2, 3)
        assert "summary:" in capsys.readouterr().err


def test_fuzz_documents_and_policies() -> None:
    from aipref_resolver import parse_document, parse_tdm_policy

    docs = DATA / "documents"
    seeds = [p.read_bytes() for p in sorted(docs.iterdir())]
    seeds += [
        json.dumps(c.get("policy", c.get("raw"))).encode()
        for c in json.loads((DATA / "tdm_policy.json").read_text(encoding="utf-8"))["cases"]
    ]

    def run(data: bytes) -> None:
        d = parse_document(data, truncated=bool(len(data) % 2))
        d.to_dict()
        p = parse_tdm_policy(data)
        p.to_dict()
        resolve("https://example.com/a.pdf", "*", "train-ai", Signals(document=d, policies={"x": p}))

    _check_all(run, seeds)
