"""Evaluate local signal files without any network access."""

from pathlib import Path

from aipref_resolver import Signals, parse_robots, parse_tdmrep, resolve

here = Path(__file__).parent
signals = Signals(
    robots=parse_robots((here / "robots.txt").read_bytes()),
    tdmrep=parse_tdmrep((here / "tdmrep.json").read_bytes()),
    headers={"Content-Usage": "ai-use=n"},  # response headers of the page, if you have them
)

for url in [
    "https://example.com/news/1",
    "https://example.com/open-data/x.csv",
    "https://example.com/research/a",
]:
    for purpose in ["train-ai", "ai-use", "search"]:
        d = resolve(url, "MyBot", purpose, signals)
        print(f"{url:40s} {purpose:9s} {d.decision.value:12s} {d.rule}: {d.reason}")

# GPTBot is disallowed from crawling at all:
print(resolve("https://example.com/news/1", "GPTBot", "search", signals).to_dict()["rule"])
