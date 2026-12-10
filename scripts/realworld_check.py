"""Real-world survey: fetch robots.txt and /.well-known/tdmrep.json of well-known sites.

Politeness: one GET for robots.txt and one GET for tdmrep.json per site,
sequentially, with a pause between sites, using the generic User-Agent of
:class:`aipref_resolver.fetch.Fetcher`. No page content is fetched.

Usage::

    python scripts/realworld_check.py [--out realworld/results.json] [--delay 1.0]
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from aipref_resolver import Purpose, Signals, resolve
from aipref_resolver.fetch import Fetcher
from aipref_resolver.robots import RobotsStatus

SITES = [
    # news
    "www.nytimes.com",
    "www.theguardian.com",
    "www.bbc.co.uk",
    "edition.cnn.com",
    "www.washingtonpost.com",
    "www.reuters.com",
    "apnews.com",
    "www.bloomberg.com",
    "www.ft.com",
    "www.wsj.com",
    "www.lemonde.fr",
    "www.spiegel.de",
    "www.zeit.de",
    "www.faz.net",
    "elpais.com",
    "www.corriere.it",
    "www.theatlantic.com",
    "www.newyorker.com",
    "www.axios.com",
    "www.theverge.com",
    "www.wired.com",
    "arstechnica.com",
    "techcrunch.com",
    "www.lefigaro.fr",
    # publishers / science
    "www.nature.com",
    "link.springer.com",
    "www.sciencedirect.com",
    "onlinelibrary.wiley.com",
    "www.tandfonline.com",
    "www.cambridge.org",
    "academic.oup.com",
    "www.penguinrandomhouse.com",
    # platforms / reference
    "en.wikipedia.org",
    "github.com",
    "stackoverflow.com",
    "www.reddit.com",
    "medium.com",
    "www.quora.com",
    "www.cloudflare.com",
    "www.imdb.com",
    "www.gettyimages.com",
    "www.shutterstock.com",
]

AI_TOKENS = ["GPTBot", "CCBot", "Google-Extended", "ClaudeBot", "PerplexityBot"]


def survey(delay: float) -> dict[str, object]:
    fetcher = Fetcher(timeout=15)
    rows = []
    for host in SITES:
        url = f"https://{host}/"
        robots = fetcher.robots(url)
        tdm = fetcher.tdmrep(url)
        row: dict[str, object] = {
            "host": host,
            "robots_status": robots.status.value,
            "http_status": robots.http_status,
        }
        cu = cs = 0
        cu_errors = 0
        if robots.status is RobotsStatus.PARSED:
            for g in robots.groups:
                for p in g.prefs:
                    if p.kind == "content-usage":
                        cu += 1
                        cu_errors += bool(getattr(p.value, "error", None))
                    else:
                        cs += 1
        unknown_keys = sorted(
            {m.group(1) for w in robots.warnings if (m := re.search(r"unknown key '([^']+)'", w))}
        )
        row.update(
            groups=len(robots.groups),
            content_usage_rules=cu,
            content_usage_parse_errors=cu_errors,
            content_signal_rules=cs,
            warnings=len(robots.warnings),
            unknown_keys=unknown_keys,
            other_warnings=[w for w in robots.warnings if "unknown key" not in w][:5],
            tdmrep_present=tdm is not None,
            tdmrep_valid=bool(tdm is not None and tdm.error is None and tdm.rules),
            tdmrep_error=tdm.error if tdm is not None else None,
            tdmrep_rules=len(tdm.rules) if tdm is not None else 0,
        )
        sig = Signals(robots=robots, tdmrep=tdm)
        row["train_ai_root"] = {
            tok: resolve(url, tok, Purpose.TRAIN_AI, sig).decision.value for tok in ["*", *AI_TOKENS]
        }
        row["search_root_star"] = resolve(url, "*", Purpose.SEARCH, sig).decision.value
        rows.append(row)
        print(
            f"{host:28s} robots={row['robots_status']:<11s} CU={cu} CS={cs} "
            f"tdmrep={'yes' if row['tdmrep_valid'] else 'no'} warn={row['warnings']}"
        )
        time.sleep(delay)
    return {
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "http_user_agent": fetcher.http_user_agent,
        "sites": rows,
    }


def summarize(data: dict[str, object]) -> str:
    rows = data["sites"]
    assert isinstance(rows, list)
    n = len(rows)
    status = collections.Counter(r["robots_status"] for r in rows)
    parsed = [r for r in rows if r["robots_status"] == "parsed"]
    markers = ("looks like HTML", "no ':'")
    non_robots = sum(any(m in w for w in r["other_warnings"] for m in markers) for r in parsed)
    lines = [
        f"Survey date: {data['date']}, {n} sites",
        f"robots.txt: {dict(status)}",
        f"Content-Usage (aipref) rules: {sum(r['content_usage_rules'] > 0 for r in parsed)} sites",
        f"Content-Usage parse errors: {sum(r['content_usage_parse_errors'] for r in parsed)} rules",
        f"Content-Signal rules: {sum(r['content_signal_rules'] > 0 for r in parsed)} sites",
        f"tdmrep.json valid: {sum(r['tdmrep_valid'] for r in rows)} sites "
        f"(present but invalid: {sum(r['tdmrep_present'] and not r['tdmrep_valid'] for r in rows)})",
        f"robots.txt with unknown keys: {sum(bool(r['unknown_keys']) for r in parsed)} sites",
        f"robots.txt with non-robots content (HTML page or lines without ':'): {non_robots} sites",
    ]
    keys = collections.Counter(k for r in parsed for k in r["unknown_keys"])
    lines.append(f"most common unknown keys: {keys.most_common(8)}")
    for tok in ["*", *AI_TOKENS]:
        c = collections.Counter(r["train_ai_root"][tok] for r in rows)
        lines.append(f"train-ai at '/' for {tok}: {dict(c)}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=Path("realworld/results.json"))
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--summary-only", action="store_true", help="summarize an existing --out file")
    args = ap.parse_args()
    if args.summary_only:
        data = json.loads(args.out.read_text(encoding="utf-8"))
    else:
        data = survey(args.delay)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    print(summarize(data))


if __name__ == "__main__":
    main()
