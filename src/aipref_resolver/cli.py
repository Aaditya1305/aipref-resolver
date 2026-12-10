"""Command line interface: ``aipref-resolver check|explain|batch``."""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import math
import os
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import ATTACH_REVISION, TDMREP_VERSION, VOCAB_REVISION, __version__
from .resolve import Signals, explain, resolve, tdm_policy_urls
from .robots import RobotsTxt, parse_robots
from .tdmdoc import parse_document
from .tdmpolicy import TdmPolicy, parse_tdm_policy
from .tdmrep import parse_tdmrep
from .vocab import Pref, Purpose

EXIT_ALLOWED = 0
EXIT_DISALLOWED = 1
EXIT_USAGE = 2
EXIT_UNSPECIFIED = 3
EXIT_ERROR = 4
EXIT_INTERRUPTED = 130  # 128 + SIGINT
EXIT_BROKEN_PIPE = 141  # 128 + SIGPIPE

_EPILOG = f"""\
purposes:
  train-ai   training generative AI models (aliases: train-genai, ai-train)
  ai-use     using content as input to generative AI, e.g. RAG (alias: ai-input)
  search     building a search index / search results
  crawl      only ask whether robots.txt allows fetching

exit codes: check: 0 allowed, 1 disallowed, 3 unspecified; explain: 0 success;
batch: 0 done (or nothing matched --fail-on), 1 / 3 as --fail-on says, 2 usage error or
invalid URL line (2 wins over --fail-on, so read the stdout rows or fix the list first);
all commands: 2 usage error (bad option, unreadable file, malformed --header).
batch: 4 an unexpected internal error on at least one URL (printed as an ERROR row;
the other URLs are still processed). 130 interrupted (Ctrl+C; batch still prints its
summary), 141 stdout closed early (e.g. piped into head).

offline mode: pass --robots-file / --tdmrep-file / --header / --html-file /
--document-file / --policy-file and --offline to evaluate local inputs without
any network access.

TDMRep: EPUB and PDF resources are read for embedded tdm:reservation metadata.
A TDM Policy (--fetch-policy / --policy-file) is summarised next to the signal;
it is a licence offer and never changes the decision.

implements: RFC 9309, {VOCAB_REVISION}, {ATTACH_REVISION},
{TDMREP_VERSION}, Cloudflare Content Signals.
"""


def _finite_float(minimum: float, strict: bool) -> Callable[[str], float]:
    """argparse type: a finite number >= ``minimum`` (> if ``strict``); rejects nan, inf and negatives."""

    def conv(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
        if not math.isfinite(value) or value < minimum or (strict and value == minimum):
            rel = "greater than" if strict else "at least"
            raise argparse.ArgumentTypeError(f"must be a finite number {rel} {minimum:g}, got {text!r}")
        return value

    return conv


_TIMEOUT = _finite_float(0.0, strict=True)
_DELAY = _finite_float(0.0, strict=False)

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _cell(text: str) -> str:
    """Escape control characters (TAB, newline, ...) so one TSV row stays one row with three fields."""
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def _configure_output() -> None:
    """Never die with UnicodeEncodeError on a legacy console code page (e.g. cp1252 when piped)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):  # exotic stream: leave it alone
                reconfigure(errors="backslashreplace")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aipref-resolver",
        description="Answer 'may this URL be used for purpose P by crawler UA?' by combining "
        "robots.txt, IETF AI preferences (Content-Usage), Content-Signal and TDMRep.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("url", help="absolute http(s) URL to check")
        sp.add_argument(
            "--ua",
            default="*",
            metavar="TOKEN",
            help="robots.txt product token of your crawler, e.g. MyBot (default: *)",
        )
        sp.add_argument("--json", action="store_true", help="print JSON instead of text")
        sp.add_argument("--offline", action="store_true", help="never use the network")
        sp.add_argument("--robots-file", type=Path, help="use this robots.txt instead of fetching")
        sp.add_argument(
            "--robots-status",
            choices=["unavailable", "unreachable"],
            help="treat robots.txt as unavailable (4xx) or unreachable (5xx)",
        )
        sp.add_argument("--tdmrep-file", type=Path, help="use this tdmrep.json instead of fetching")
        sp.add_argument(
            "--header",
            action="append",
            default=[],
            metavar="'Name: value'",
            help="response header of the resource (repeatable)",
        )
        sp.add_argument("--html-file", type=Path, help="HTML of the resource (for TDMRep <meta>)")
        sp.add_argument(
            "--document-file",
            type=Path,
            help="EPUB or PDF file of the resource (for embedded TDMRep metadata, Sections 6.4-6.6)",
        )
        sp.add_argument(
            "--policy-file",
            type=Path,
            help="TDM Policy (ODRL JSON-LD) to use for the tdm-policy URL that applies",
        )
        sp.add_argument(
            "--fetch-policy",
            action="store_true",
            help="fetch and summarise the TDM Policy referenced by the TDMRep signal that applies",
        )
        sp.add_argument(
            "--no-resource", action="store_true", help="do not fetch the URL itself (skip headers and HTML)"
        )
        sp.add_argument(
            "--no-legacy",
            action="store_true",
            help="ignore labels from earlier aipref vocab drafts (train-genai, bots, all)",
        )
        sp.add_argument("--timeout", type=_TIMEOUT, default=10.0, help="network timeout in seconds")

    c = sub.add_parser(
        "check",
        help="decide one purpose",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common(c)
    c.add_argument("--purpose", "-p", default="train-ai", help="purpose to check (default: train-ai)")
    e = sub.add_parser(
        "explain",
        help="show every signal found and the decision for each purpose",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common(e)
    b = sub.add_parser(
        "batch",
        help="check many URLs (one per line) sharing one robots.txt / tdmrep.json cache",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    b.add_argument(
        "file",
        type=Path,
        help="text file with one absolute http(s) URL per line ('-' for stdin; blank lines and "
        "lines starting with '#' are skipped)",
    )
    b.add_argument("--purpose", "-p", default="train-ai", help="purpose to check (default: train-ai)")
    b.add_argument("--ua", default="*", metavar="TOKEN", help="robots.txt product token (default: *)")
    b.add_argument("--json", action="store_true", help="print one JSON object per line (JSON Lines)")
    b.add_argument(
        "--no-resource",
        action="store_true",
        help="do not fetch the URLs themselves (only robots.txt and tdmrep.json, once per origin)",
    )
    b.add_argument("--no-legacy", action="store_true", help="ignore labels from earlier aipref vocab drafts")
    b.add_argument(
        "--fetch-policy",
        action="store_true",
        help="fetch the TDM Policy of the TDMRep signal that applies (cached per policy URL)",
    )
    b.add_argument("--timeout", type=_TIMEOUT, default=10.0, help="network timeout in seconds")
    b.add_argument(
        "--delay",
        type=_DELAY,
        default=0.0,
        metavar="SECONDS",
        help="minimum pause between two network requests, including robots.txt and tdmrep.json (default: 0)",
    )
    b.add_argument(
        "--fail-on",
        choices=["never", "disallowed", "unspecified"],
        default="never",
        help="exit 1 (disallowed) or 3 (unspecified) if any URL has that decision (default: never)",
    )
    return p


class _UsageError(Exception):
    """Invalid command line input; reported via argparse (exit code 2)."""


def _read(path: Path, option: str) -> bytes:
    if path.is_dir():  # Windows reports a directory as "Permission denied"
        raise _UsageError(f"{option}: cannot read {str(path)!r}: is a directory")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise _UsageError(f"{option}: cannot read {str(path)!r}: {exc.strerror or exc}") from None


def _gather(args: argparse.Namespace) -> Signals:
    sig = Signals()
    if args.robots_status == "unavailable":
        sig.robots = RobotsTxt.unavailable()
    elif args.robots_status == "unreachable":
        sig.robots = RobotsTxt.unreachable()
    elif args.robots_file:
        sig.robots = parse_robots(_read(args.robots_file, "--robots-file"))
    if args.tdmrep_file:
        sig.tdmrep = parse_tdmrep(_read(args.tdmrep_file, "--tdmrep-file"))
    if args.header:
        hdrs = []
        for h in args.header:
            name, sep, value = h.partition(":")
            if not sep:
                raise _UsageError(f"--header must look like 'Name: value', got {h!r}")
            hdrs.append((name.strip(), value.strip()))
        sig.headers = hdrs
    if args.html_file:
        sig.html = _read(args.html_file, "--html-file").decode("utf-8", errors="replace")
    if args.document_file:
        sig.document = parse_document(_read(args.document_file, "--document-file"))
    policy = parse_tdm_policy(_read(args.policy_file, "--policy-file")) if args.policy_file else None
    if args.offline:
        _attach_policy(args, sig, policy)
        return sig

    from .fetch import Fetcher  # imported lazily: the core stays network-free

    f = Fetcher(timeout=args.timeout)
    if sig.robots is None:
        sig.robots = f.robots(args.url)
    if sig.tdmrep is None and not args.tdmrep_file:
        sig.tdmrep = f.tdmrep(args.url)
    want_resource = not args.no_resource and sig.headers is None and sig.html is None and sig.document is None
    if want_resource and sig.robots.crawl(args.url, args.ua).allowed:
        f.fill_resource(args.url, sig)
    _attach_policy(args, sig, policy)
    if args.fetch_policy:
        f.fill_policies(args.url, sig)
    return sig


def _attach_policy(args: argparse.Namespace, sig: Signals, policy: TdmPolicy | None) -> None:
    """Bind a --policy-file to the tdm-policy URL of the TDMRep layer that applies."""
    if policy is None:
        return
    refs = tdm_policy_urls(args.url, sig)
    for ref in refs:
        sig.policies[ref] = policy
    if not refs:
        sig.warnings.append("--policy-file given, but no TDMRep signal that applies references a tdm-policy")


def _read_urls(path: Path) -> list[tuple[int, str]]:
    """Return ``(line number, text)`` for every non-blank, non-comment line."""
    raw = sys.stdin.buffer.read() if str(path) == "-" else _read(path, "file")
    text = raw.decode("utf-8-sig", errors="replace")
    return [
        (n, line.strip())
        for n, line in enumerate(text.splitlines(), 1)
        if line.strip() and not line.strip().startswith("#")
    ]


def _batch(args: argparse.Namespace, purpose: Purpose, entries: list[tuple[int, str]]) -> int:
    from .fetch import Fetcher, url_problem  # imported lazily: the core stays network-free

    f = Fetcher(timeout=args.timeout, delay=args.delay)
    legacy = not args.no_legacy
    counts: dict[str, int] = {"allowed": 0, "disallowed": 0, "unspecified": 0, "invalid": 0, "error": 0}

    def invalid(url: str, err: str) -> None:
        counts["invalid"] += 1
        print(json.dumps({"url": url, "error": err}) if args.json else f"INVALID\t{_cell(url)}\t{_cell(err)}")

    def error(url: str, err: str) -> None:
        counts["error"] += 1
        print(json.dumps({"url": url, "error": err}) if args.json else f"ERROR\t{_cell(url)}\t{_cell(err)}")

    done = 0
    try:
        for n, url in entries:
            done += 1
            if not url.lower().startswith(("http://", "https://")):
                invalid(url, f"line {n}: not an absolute http(s) URL")
                continue
            problem = url_problem(url)
            if problem:
                invalid(url, f"line {n}: {problem}")
                continue
            try:
                sig = Signals(robots=f.robots(url), tdmrep=f.tdmrep(url))
                if not args.no_resource and sig.robots is not None and sig.robots.crawl(url, args.ua).allowed:
                    f.fill_resource(url, sig)
                if args.fetch_policy:
                    f.fill_policies(url, sig)
                d = resolve(url, args.ua, purpose, sig, legacy_vocab=legacy)
            except ValueError as exc:  # defensive: anything the checks above did not foresee
                invalid(url, f"line {n}: {exc}")
                continue
            except Exception as exc:  # a bug must not end a long run over hostile sites
                error(url, f"line {n}: internal error {type(exc).__name__}: {exc} (please report this)")
                continue
            counts[d.decision.value] += 1
            if args.json:
                print(json.dumps({"url": url, **d.to_dict()}))
            else:
                print(f"{d.decision.value.upper()}\t{_cell(url)}\t{d.rule}")
    except KeyboardInterrupt:
        sys.stdout.flush()
        print(
            "summary: " + ", ".join(f"{k} {v}" for k, v in counts.items()) + f" ({purpose.value}); "
            f"interrupted at URL {done} of {len(entries)}",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED
    print(
        "summary: " + ", ".join(f"{k} {v}" for k, v in counts.items()) + f" ({purpose.value})",
        file=sys.stderr,
    )
    if counts["invalid"]:
        return EXIT_USAGE
    if counts["error"]:
        return EXIT_ERROR
    if args.fail_on == "disallowed" and counts["disallowed"]:
        return EXIT_DISALLOWED
    if args.fail_on == "unspecified" and counts["unspecified"]:
        return EXIT_UNSPECIFIED
    return 0


def _print_decision(d: dict[str, object], out: list[str]) -> None:
    out.append(f"{d['purpose']}: {str(d['decision']).upper()}  [{d['rule']}] {d['reason']}")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI; return the exit code (see the epilog of ``--help``)."""
    try:
        return _main(argv)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    except OSError as exc:
        # The reader of stdout went away (``| head``): POSIX raises BrokenPipeError,
        # Windows an OSError with EINVAL. Stop quietly instead of printing a traceback.
        if not isinstance(exc, BrokenPipeError) and exc.errno != errno.EINVAL:
            raise
        with contextlib.suppress(OSError, ValueError, AttributeError):
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull, sys.stdout.fileno())  # the final flush at exit must not fail again
            finally:
                os.close(devnull)
        return EXIT_BROKEN_PIPE


def _main(argv: Sequence[str] | None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_output()
    try:
        purpose = Purpose.parse(args.purpose) if args.command in ("check", "batch") else None
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "batch":
        assert purpose is not None
        try:
            entries = _read_urls(args.file)
        except _UsageError as exc:
            parser.error(str(exc))
        return _batch(args, purpose, entries)
    if not args.url.lower().startswith(("http://", "https://")):
        parser.error("url must be an absolute http(s) URL")
    from .fetch import url_problem

    problem = url_problem(args.url)
    if problem:
        parser.error(problem)
    try:
        signals = _gather(args)
    except _UsageError as exc:
        parser.error(str(exc))  # exits with EXIT_USAGE (2)
    legacy = not args.no_legacy
    lines: list[str] = []
    if args.command == "check":
        assert purpose is not None
        d = resolve(args.url, args.ua, purpose, signals, legacy_vocab=legacy)
        if args.json:
            print(json.dumps(d.to_dict(), indent=2))
        else:
            _print_decision(d.to_dict(), lines)
            for s in d.signals:
                lines.append(f"  - {s.source}: {s.effect.value}" + (f" ({s.label})" if s.label else ""))
                lines.append(f"      {s.detail}")
            for w in d.warnings:
                lines.append(f"  ! {w}")
            print("\n".join(lines))
        return {Pref.ALLOWED: EXIT_ALLOWED, Pref.DISALLOWED: EXIT_DISALLOWED}.get(
            d.decision, EXIT_UNSPECIFIED
        )

    ex = explain(args.url, args.ua, signals, legacy_vocab=legacy)
    if args.json:
        print(json.dumps(ex, indent=2))
        return 0
    lines.append(f"URL: {args.url}\nproduct token: {args.ua}\n")
    lines.append("Decisions:")
    decisions = ex["decisions"]
    assert isinstance(decisions, dict)
    for d in decisions.values():
        _print_decision(d, lines)
    lines.append("\nSignals found:")
    seen: set[tuple[str, str]] = set()
    for d in decisions.values():
        for s in d["signals"]:
            key = (s["source"], s["detail"])
            if key in seen:
                continue
            seen.add(key)
            lines.append(f"  - {s['source']} [{s['spec']}]\n      {s['detail']}")
    if not seen:
        lines.append("  (none)")
    sources = ex["sources"]
    assert isinstance(sources, dict)
    robots = sources.get("robots.txt")
    if isinstance(robots, dict):
        n_cu = n_cs = 0
        for g in robots["groups"]:
            for pr in g["preferences"]:
                n_cu += pr["type"] == "content-usage"
                n_cs += pr["type"] == "content-signal"
        lines.append(
            f"\nrobots.txt: status {robots['status']}, {len(robots['groups'])} groups, "
            f"{n_cu} Content-Usage and {n_cs} Content-Signal rules in total"
        )
        for w in robots["warnings"]:
            lines.append(f"  ! {w}")
    tdm = sources.get("tdmrep.json")
    lines.append("tdmrep.json: " + (f"{len(tdm['rules'])} rules" if isinstance(tdm, dict) else "not present"))
    doc = sources.get("document")
    if isinstance(doc, dict):
        value = doc["value"]
        found = "no TDMRep metadata" if value is None else f"tdm:reservation {value['tdm-reservation']}"
        lines.append(f"document ({doc['format'] or 'unknown format'}): {found}")
        for w in doc["warnings"]:
            lines.append(f"  ! {w}")
    policies = sources.get("tdm-policy")
    if isinstance(policies, dict):
        for url, pol in policies.items():
            lines.append(f"tdm-policy {url}: {pol['summary']}")
            for w in pol["warnings"]:
                lines.append(f"  ! {w}")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
