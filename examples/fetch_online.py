"""Fetch robots.txt, tdmrep.json and the page itself, then decide."""

import sys

from aipref_resolver import resolve
from aipref_resolver.fetch import Fetcher

url = sys.argv[1] if len(sys.argv) > 1 else "https://en.wikipedia.org/wiki/Robots.txt"
fetcher = Fetcher(timeout=10)  # generic HTTP User-Agent, robots.txt cached per origin
signals = fetcher.signals(url, product_token="MyBot")
decision = resolve(url, "MyBot", "train-ai", signals)
print(decision.decision.value, "-", decision.reason)
for s in decision.signals:
    print(" ", s.source, s.effect.value, s.detail)
