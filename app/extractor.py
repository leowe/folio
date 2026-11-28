"""Lightweight HTML article extractor and reading-time estimator using Python stdlib."""

from __future__ import annotations

import html
import math
import re
from html.parser import HTMLParser
from urllib.parse import urlparse
from urllib.request import Request, urlopen


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "form"}
BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre", "figcaption"}


def extract_domain(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def estimate_reading_minutes(word_count: int, wpm: int = 230) -> float:
    if word_count <= 0:
        return 1.0
    minutes = word_count / max(wpm, 100)
    return round(max(1.0, minutes), 1)


def count_words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


class _ReadableHTMLParser(HTMLParser):
    """Extracts clean readable blocks and title from arbitrary HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_article = False
        self.article_depth = 0
        self.in_title = False
        self.title_parts: list[str] = []

        self.current_tag: str | None = None
        self.current_text: list[str] = []
        self.blocks: list[tuple[str, str]] = []
        self.article_blocks: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if tag == "title":
            self.in_title = True
        if tag in ("article", "main"):
            self.in_article = True
            self.article_depth += 1
        if tag in BLOCK_TAGS:
            self._flush_block()
            self.current_tag = tag

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if self.skip_depth > 0:
            return
        if tag == "title":
            self.in_title = False
        if tag == self.current_tag:
            self._flush_block()
            self.current_tag = None
        if tag in ("article", "main") and self.article_depth > 0:
            self.article_depth -= 1
            if self.article_depth == 0:
                self.in_article = False

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        if self.in_title:
            self.title_parts.append(data)
        if self.current_tag:
            self.current_text.append(data)

    def _flush_block(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self.current_text)).strip()
        self.current_text = []
        if not text or len(text) < 20 and self.current_tag == "p":
            return
        tag = self.current_tag or "p"
        self.blocks.append((tag, text))
        if self.in_article:
            self.article_blocks.append((tag, text))

    def get_result(self) -> tuple[str, list[tuple[str, str]]]:
        self._flush_block()
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        chosen = self.article_blocks if len(self.article_blocks) >= 3 else self.blocks
        return title, chosen


def clean_html_fragment(raw_html: str, wpm: int = 230) -> dict[str, object]:
    """Sanitize and extract readable HTML + word count from a fragment or full page."""
    parser = _ReadableHTMLParser()
    parser.feed(raw_html or "")
    parser.close()
    page_title, blocks = parser.get_result()

    if not blocks:
        plain = re.sub(r"<[^>]+>", " ", raw_html or "")
        plain = re.sub(r"\s+", " ", html.unescape(plain)).strip()
        wc = count_words(plain)
        excerpt = (plain[:220] + "...") if len(plain) > 220 else plain
        content_html = f"<p>{html.escape(plain)}</p>" if plain else ""
        return {
            "title": page_title,
            "content_html": content_html,
            "excerpt": excerpt,
            "word_count": wc,
            "reading_minutes": estimate_reading_minutes(wc, wpm) if wc > 0 else None,
        }

    html_parts: list[str] = []
    plain_parts: list[str] = []
    for tag, text in blocks:
        safe_tag = tag if tag in BLOCK_TAGS else "p"
        html_parts.append(f"<{safe_tag}>{html.escape(text)}</{safe_tag}>")
        plain_parts.append(text)

    full_text = " ".join(plain_parts)
    wc = count_words(full_text)
    excerpt_src = next((t for tag, t in blocks if tag == "p" and len(t) > 40), full_text)
    excerpt = (excerpt_src[:220] + "...") if len(excerpt_src) > 220 else excerpt_src

    return {
        "title": page_title,
        "content_html": "\n".join(html_parts),
        "excerpt": excerpt,
        "word_count": wc,
        "reading_minutes": estimate_reading_minutes(wc, wpm) if wc > 0 else None,
    }


def fetch_and_extract_url(url: str, wpm: int = 230, timeout: int = 10) -> dict[str, object]:
    """Fetch a web article URL and extract clean reader HTML + reading time."""
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    with urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        raw = resp.read(2_500_000).decode(charset, errors="replace")
    return clean_html_fragment(raw, wpm=wpm)


def format_reading_time(minutes: float | None) -> str:
    if minutes is None:
        return "Length unknown"
    rounded = max(1, int(math.ceil(minutes)))
    return f"{rounded} min read"
