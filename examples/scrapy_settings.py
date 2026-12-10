# Scrapy settings.py snippet: drop responses that may not be used for AI training.
DOWNLOADER_MIDDLEWARES = {
    "aipref_resolver.contrib.scrapy.AiprefMiddleware": 590,
}
AIPREF_PURPOSE = "train-ai"  # train-ai | ai-use | search | crawl
AIPREF_PRODUCT_TOKEN = "MyBot"  # robots.txt product token (defaults to BOT_NAME)
AIPREF_ACTION = "drop"  # or "annotate": only set response.meta["aipref"]
AIPREF_SITE_FILES = True  # fetch robots.txt + tdmrep.json once per origin (blocking, cached)
