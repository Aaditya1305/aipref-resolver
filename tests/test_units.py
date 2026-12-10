"""Unit tests for parsers, CLI, fetcher and the Scrapy middleware."""

from __future__ import annotations

import io
import json
import sys
import threading
from collections.abc import Iterator
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from aipref_resolver import Pref, Purpose, Signals, explain, parse_robots, resolve
from aipref_resolver.cli import main
from aipref_resolver.contrib.scrapy import AiprefMiddleware, IgnoreRequest
from aipref_resolver.fetch import Fetcher, origin_of
from aipref_resolver.pathmatch import normalize_path
from aipref_resolver.robots import MAX_ROBOTS_BYTES, RobotsStatus
from aipref_resolver.sfv import InnerList, Item, SFVParseError, Token, parse_dictionary

# --- SFV -----------------------------------------------------------------------


def test_sfv_types() -> None:
    d = parse_dictionary('a=1, b=-2.5, c="x\\"y", d=?1, e=:aGk=:, f=(t "s");p, g, h=@10, i=%"%c3%a9"')
    assert isinstance(d["a"], Item) and d["a"].value == 1
    assert d["b"].value == Decimal("-2.5")  # type: ignore[union-attr]
    assert d["c"].value == 'x"y'  # type: ignore[union-attr]
    assert d["d"].value is True  # type: ignore[union-attr]
    assert d["e"].value == b"hi"  # type: ignore[union-attr]
    assert isinstance(d["f"], InnerList) and d["f"].params == {"p": True}
    assert isinstance(d["f"].items[0].value, Token)
    assert d["g"].value is True  # type: ignore[union-attr]
    assert d["i"].value == "é"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "bad",
    ["a=", "A=1", "a=1,", "a=1 b=2", 'a="unterminated', "a=1.2345", "a=?2", "a=(1", "a=1234567890123456"],
)
def test_sfv_errors(bad: str) -> None:
    with pytest.raises(SFVParseError):
        parse_dictionary(bad)


def test_sfv_bytes_input() -> None:
    assert parse_dictionary(b"train-ai=n")["train-ai"].value == "n"  # type: ignore[union-attr]
    with pytest.raises(SFVParseError):
        parse_dictionary("x=é".encode())


# --- misc ------------------------------------------------------------------------


def test_normalize_path() -> None:
    assert normalize_path("/a%7eb") == "/a~b"
    assert normalize_path("/a%2fb") == "/a%2Fb"
    assert normalize_path("/é x") == "/%C3%A9%20x"
    assert normalize_path("/100%") == "/100%"


def test_purpose_aliases() -> None:
    assert Purpose.parse("ai-input") is Purpose.AI_USE
    assert Purpose.parse("TRAIN_GENAI") is Purpose.TRAIN_AI
    with pytest.raises(ValueError):
        Purpose.parse("cooking")


def test_robots_size_limit_and_warnings() -> None:
    big = b"User-agent: *\nDisallow: /a\n" + b"#" * (MAX_ROBOTS_BYTES + 10) + b"\nDisallow: /b\n"
    r = parse_robots(big)
    assert any("truncated" in w for w in r.warnings)
    assert not r.crawl("https://e.com/a", "x").allowed
    assert r.crawl("https://e.com/b", "x").allowed
    r2 = parse_robots("Foo: bar\nnocolon\n")
    assert len(r2.warnings) == 2


def test_explain_lists_all_purposes() -> None:
    sig = Signals(robots=parse_robots("User-agent: *\nContent-Usage: train-ai=n\n"))
    ex = explain("https://e.com/x", "Bot", sig)
    decisions = ex["decisions"]
    assert isinstance(decisions, dict)
    assert set(decisions) == {p.value for p in Purpose}
    assert decisions["train-ai"]["decision"] == "disallowed"
    assert "robots.txt" in ex["sources"]  # type: ignore[operator]


def test_tdm_purposes_configurable() -> None:
    from aipref_resolver import parse_tdmrep

    sig = Signals(tdmrep=parse_tdmrep('[{"location": "/", "tdm-reservation": 1}]'))
    d = resolve("https://e.com/x", "Bot", "search", sig, tdm_purposes=[Purpose.SEARCH])
    assert d.decision is Pref.DISALLOWED


# --- CLI ---------------------------------------------------------------------------


def test_cli_check_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rb = tmp_path / "robots.txt"
    rb.write_text("User-agent: *\nContent-Usage: train-ai=n, search=y\n", encoding="utf-8")
    url = "https://example.com/a"
    assert main(["check", url, "--offline", "--robots-file", str(rb), "--ua", "MyBot"]) == 1
    assert "DISALLOWED" in capsys.readouterr().out
    assert main(["check", url, "--offline", "--robots-file", str(rb), "-p", "search", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["decision"] == "allowed"
    assert main(["check", url, "--offline", "-p", "ai-use"]) == 3


def test_cli_explain_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    html = tmp_path / "p.html"
    html.write_text('<meta name="tdm-reservation" content="1">', encoding="utf-8")
    rc = main(
        [
            "explain",
            "https://example.com/a",
            "--offline",
            "--robots-status",
            "unavailable",
            "--html-file",
            str(html),
            "--header",
            "Content-Usage: search=y",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "TDMRep html-meta" in out and "train-ai: DISALLOWED" in out and "search: ALLOWED" in out


def test_cli_errors(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["check", "ftp://x", "--offline"])
    with pytest.raises(SystemExit):
        main(["check", "https://x/", "--offline", "-p", "nope"])
    capsys.readouterr()


# --- fetcher against a local server ---------------------------------------------

_ROUTES: dict[str, tuple[int, dict[str, str], bytes]] = {
    "/robots.txt": (200, {"Content-Type": "text/plain"}, b"User-agent: *\nDisallow: /private/\n"),
    "/.well-known/tdmrep.json": (
        200,
        {"Content-Type": "application/json"},
        b'[{"location": "/", "tdm-reservation": 1}]',
    ),
    "/page": (
        200,
        {"Content-Type": "text/html; charset=utf-8", "Content-Usage": "search=y"},
        b'<html><head><meta name="tdm-reservation" content="0"></head></html>',
    ),
}


class _Handler(BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        _Handler.hits.append(self.path)
        status, headers, body = _ROUTES.get(self.path, (404, {}, b""))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _Handler.hits = []
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_fetcher_signals_and_cache(server: str) -> None:
    f = Fetcher(timeout=5)
    sig = f.signals(server + "/page", product_token="MyBot")
    assert sig.robots is not None and sig.robots.status is RobotsStatus.PARSED
    d = resolve(server + "/page", "MyBot", "train-ai", sig)
    # tdmrep.json says 1, HTML meta says 0 and supersedes it.
    assert d.decision is Pref.ALLOWED
    assert resolve(server + "/page", "MyBot", "search", sig).decision is Pref.ALLOWED
    f.signals(server + "/other", fetch_resource=False)
    assert _Handler.hits.count("/robots.txt") == 1  # cached per origin
    sig2 = f.signals(server + "/private/x")
    assert sig2.headers is None  # not fetched: disallowed by robots.txt


def test_fetcher_404_and_unreachable(server: str) -> None:
    _ROUTES_backup = dict(_ROUTES)
    try:
        del _ROUTES["/robots.txt"]
        assert Fetcher().robots(server + "/").status is RobotsStatus.UNAVAILABLE
    finally:
        _ROUTES.update(_ROUTES_backup)
    r = Fetcher(timeout=1).robots("http://127.0.0.1:9/")
    assert r.status is RobotsStatus.UNREACHABLE
    with pytest.raises(ValueError):
        origin_of("mailto:x@y")
    assert origin_of("HTTPS://Example.COM:8443/a?b") == "https://example.com:8443"


def test_cli_online(server: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", server + "/private/x", "--ua", "MyBot"]) == 1
    assert "crawl-disallowed" in capsys.readouterr().out
    assert main(["check", server + "/page", "--ua", "MyBot", "-p", "search", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "allowed"


def test_cli_batch_shares_cache_and_reports(
    server: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    urls = tmp_path / "urls.txt"
    lines = ["# comment", "", f"{server}/page", f"{server}/private/x", f"{server}/other"]
    urls.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert main(["batch", str(urls), "--ua", "MyBot", "-p", "search", "--json"]) == 0
    cap = capsys.readouterr()
    rows = [json.loads(line) for line in cap.out.splitlines()]
    assert [r["url"].removeprefix(server) for r in rows] == ["/page", "/private/x", "/other"]
    assert [r["decision"] for r in rows] == ["allowed", "disallowed", "unspecified"]
    assert rows[1]["rule"] == "crawl-disallowed"
    assert "allowed 1, disallowed 1, unspecified 1, invalid 0" in cap.err
    assert _Handler.hits.count("/robots.txt") == 1  # one fetch for three URLs
    assert _Handler.hits.count("/.well-known/tdmrep.json") == 1
    assert "/private/x" not in _Handler.hits  # robots.txt forbids it, so it is never fetched

    # --fail-on maps to the check exit codes; --no-resource skips the pages themselves.
    assert main(["batch", str(urls), "-p", "search", "--fail-on", "disallowed", "--no-resource"]) == 1
    capsys.readouterr()
    assert main(["batch", str(urls), "-p", "search", "--fail-on", "unspecified"]) == 3
    assert capsys.readouterr().out.splitlines()[0].startswith("ALLOWED\t")


def test_cli_batch_invalid_lines_and_errors(
    server: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    urls = tmp_path / "urls.txt"
    urls.write_text(f"ftp://x/y\nnot a url\n{server}/page\n", encoding="utf-8")
    assert main(["batch", str(urls), "--json", "--no-resource", "-p", "search"]) == 2
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert "error" in rows[0] and "error" in rows[1]
    assert rows[2]["decision"] == "unspecified"  # no resource fetched, so no Content-Usage seen
    with pytest.raises(SystemExit) as exc:
        main(["batch", str(tmp_path / "missing.txt")])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["batch", str(urls), "-p", "bogus"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_cli_batch_stdin(
    server: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _In:
        buffer = io.BytesIO(f"{server}/private/y\n".encode())

    monkeypatch.setattr(sys, "stdin", _In())
    assert main(["batch", "-", "--ua", "MyBot", "--fail-on", "disallowed"]) == 1
    assert capsys.readouterr().out.startswith("DISALLOWED\t")


# --- Scrapy middleware -----------------------------------------------------------


class _FakeRequest:
    def __init__(self, url: str) -> None:
        self.url = url
        self.meta: dict[str, object] = {}


class _FakeResponse:
    def __init__(self, url: str, headers: dict[bytes, list[bytes]], body: bytes) -> None:
        self.url = url
        self.headers = _Hdrs(headers)
        self.body = body
        self.meta: dict[str, object] = {}


class _Hdrs(dict):  # type: ignore[type-arg]
    def get(self, key: object, default: object = None) -> object:
        for k, v in self.items():
            if k.lower() == str(key).lower().encode():
                return v[0]
        return default


def test_scrapy_middleware_fake_objects(server: str) -> None:
    mw = AiprefMiddleware(purpose="train-ai", product_token="MyBot", fetcher=Fetcher(timeout=5))
    with pytest.raises(IgnoreRequest):  # robots.txt disallows /private/
        mw.process_request(_FakeRequest(server + "/private/a"))
    req = _FakeRequest(server + "/page")
    assert mw.process_request(req) is None  # tdmrep.json is only applied on the response
    resp = _FakeResponse(
        server + "/page",
        {b"Content-Type": [b"text/html"], b"Content-Usage": [b"train-ai=n"]},
        b"<html></html>",
    )
    with pytest.raises(IgnoreRequest):
        mw.process_response(req, resp)
    annotate = AiprefMiddleware(purpose="search", product_token="MyBot", action="annotate", site_files=False)
    req2 = _FakeRequest(server + "/page")
    resp2 = _FakeResponse(server + "/page", {b"Content-Usage": [b"search=n"]}, b"")
    assert annotate.process_response(req2, resp2) is resp2
    assert req2.meta["aipref"]["decision"] == "disallowed"  # type: ignore[index]
    with pytest.raises(ValueError):
        AiprefMiddleware(action="explode")


def test_scrapy_middleware_real_scrapy(server: str) -> None:
    try:
        import scrapy.http as scrapy_http
    except ImportError as exc:  # not installed, or broken native deps (e.g. lxml)
        pytest.skip(f"scrapy not importable: {exc}")
    from scrapy.exceptions import IgnoreRequest as ScrapyIgnore
    from scrapy.utils.test import get_crawler

    crawler = get_crawler(settings_dict={"AIPREF_PURPOSE": "train-ai", "AIPREF_PRODUCT_TOKEN": "MyBot"})
    mw = AiprefMiddleware.from_crawler(crawler)
    req = scrapy_http.Request(server + "/page")
    assert mw.process_request(req) is None
    resp = scrapy_http.HtmlResponse(
        server + "/page",
        headers={"Content-Usage": "train-ai=n"},
        body=b"<html></html>",
        request=req,
    )
    with pytest.raises(ScrapyIgnore):
        mw.process_response(req, resp)
    assert req.meta["aipref"]["decision"] == "disallowed"


# --- regression tests (v0.1.1) -------------------------------------------------------


@pytest.mark.parametrize("option", ["--robots-file", "--tdmrep-file", "--html-file"])
def test_cli_missing_file_is_usage_error(
    option: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(SystemExit) as exc:
        main(["check", "https://example.com/a", "--offline", option, str(missing)])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert f"{option}: cannot read" in err and "Traceback" not in err


@pytest.mark.parametrize("command", ["check", "explain"])
def test_cli_malformed_header_exits_2(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main([command, "https://example.com/a", "--offline", "--header", "no-colon-here"])
    assert exc.value.code == 2  # not 1, which means "disallowed"
    assert "--header must look like" in capsys.readouterr().err


def test_tdmrep_invalid_location_warning_and_1_based_numbers() -> None:
    from aipref_resolver import parse_tdmrep

    f = parse_tdmrep('[{"location": 5, "tdm-reservation": 1}, {"tdm-reservation": 1}, {"location": "/"}]')
    assert f.warnings[0] == "rule #1: invalid 'location' 5 (expected non-empty string), ignored"
    assert f.warnings[1] == "rule #2: missing 'location', ignored"
    assert f.rules[0].index == 3
    v = f.lookup("https://e.com/x")
    assert v is not None and v.detail == "rule #3 location '/'"
