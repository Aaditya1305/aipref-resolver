# Contributing

Thanks for helping! Small, focused pull requests are easiest to review.

1. `python -m venv .venv` and `pip install -e ".[dev,scrapy]"`.
2. Run `ruff check .`, `ruff format --check .` and `pytest` before pushing. For a longer fuzz run use
   `AIPREF_FUZZ_ROUNDS=8000 AIPREF_FUZZ_SEED=1 pytest tests/test_fuzz.py`.
3. Behaviour changes need a test. If the change concerns parsing or precedence, add a case to
   the JSON vectors in `testdata/` so ports in other languages pick it up.
4. Cite the spec section you are implementing (draft revision included) in code comments.
   Never guess field names or values: if a spec is ambiguous, document the assumption in the README.

Issues about new draft revisions (aipref vocab/attach) are very welcome.
