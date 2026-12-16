"""Web tools: search (Brave, Tavily, SearXNG) and page fetching as readable text."""

from __future__ import annotations

import html
import os
import re
from typing import Any

import httpx

from .safety import check_public_url

UA = {"user-agent": "agent-crew/0.2 (+https://github.com/CharlieBest/agent-crew)"}


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg|head|nav|footer)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article)>", "\n", raw)
    raw = re.sub(r"(?i)<li[^>]*>", "\n- ", raw)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def fetch(url: str, allow_private: bool = False, limit: int = 20_000) -> str:
    check_public_url(url, allow_private)
    # follow redirects manually so every hop is re-checked (a public URL can redirect to 169.254.169.254)
    for _ in range(5):
        r = httpx.get(url, timeout=20, headers=UA, follow_redirects=False)
        if r.is_redirect and r.headers.get("location"):
            url = str(r.next_request.url) if r.next_request else r.headers["location"]
            check_public_url(url, allow_private)
            continue
        break
    ctype = r.headers.get("content-type", "")
    body = html_to_text(r.text) if "html" in ctype else r.text
    return f"HTTP {r.status_code} {url}\n\n{body[:limit]}"


class WebSearch:
    def __init__(self, cfg: dict[str, Any] | None):
        cfg = cfg or {}
        self.provider = cfg.get("provider")
        self.key = os.getenv(cfg.get("api_key_env", "")) if cfg.get("api_key_env") else None
        self.url = cfg.get("url")  # searxng
        self.max_results = int(cfg.get("max_results", 6))

    @property
    def enabled(self) -> bool:
        return bool(self.provider)

    def search(self, query: str) -> list[dict]:
        n = self.max_results
        if self.provider == "brave":
            r = httpx.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": n},
                          headers={"X-Subscription-Token": self.key or "", "accept": "application/json"}, timeout=20)
            r.raise_for_status()
            items = (r.json().get("web") or {}).get("results") or []
            return [{"title": i.get("title"), "url": i.get("url"), "snippet": html_to_text(i.get("description") or "")} for i in items[:n]]
        if self.provider == "tavily":
            r = httpx.post("https://api.tavily.com/search", json={"query": query, "max_results": n},
                           headers={"authorization": f"Bearer {self.key or ''}"}, timeout=30)
            r.raise_for_status()
            return [{"title": i.get("title"), "url": i.get("url"), "snippet": (i.get("content") or "")[:500]} for i in r.json().get("results", [])[:n]]
        if self.provider == "searxng":
            r = httpx.get(self.url.rstrip("/") + "/search", params={"q": query, "format": "json"}, timeout=20, headers=UA)
            r.raise_for_status()
            return [{"title": i.get("title"), "url": i.get("url"), "snippet": (i.get("content") or "")[:500]} for i in r.json().get("results", [])[:n]]
        raise ValueError(f"unknown web_search provider {self.provider!r} (brave | tavily | searxng)")
