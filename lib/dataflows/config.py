"""Dataflow config: the cache folder and the news limit that the fetchers read.

Self-contained: it imports nothing from the desk. ``stockstats_utils.py`` reads
``data_cache_dir``. ``yfinance_news.py`` reads ``news_article_limit``.
"""
from copy import deepcopy
from typing import Dict

_config = {
    "data_cache_dir": "state/cache",
    # The number of headlines one news fetch asks for, per ticker.
    "news_article_limit": 20,
}


def set_config(config: Dict):
    _config.update(deepcopy(config))


def get_config() -> Dict:
    return deepcopy(_config)
