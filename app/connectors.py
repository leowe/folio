"""Instapaper connectors: API v2, Private Unread RSS feed, CSV export, and Demo dataset."""

from __future__ import annotations

import csv
import io
import json
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .db import Database
from .extractor import clean_html_fragment, estimate_reading_minutes, extract_domain


INSTAPAPER_API_V2_BASE = "https://www.instapaper.com/api/2"


DEMO_ARTICLES = [
    {
        "external_id": "demo-1",
        "source": "demo",
        "url": "https://sive.rs/subtract",
        "title": "The Power of Subtracting From Your Backlog",
        "domain": "sive.rs",
        "excerpt": "Why reading fewer, better-chosen articles beats hoarding thousands of unread links in a guilty queue.",
        "word_count": 620,
        "reading_minutes": 2.7,
        "saved_at": int(time.time()) - 86400 * 2,
        "tags": ["habits", "focus"],
        "content_html": (
            "<p>Most read-it-later queues fail for one simple reason: saving takes half a second, while reading takes ten minutes. "
            "Every time you open an endless chronological list, your brain sees debt instead of curiosity.</p>"
            "<p>The fix isn't reading faster. It's matching one piece to the exact pocket of time you actually have right now—whether that's four minutes waiting for coffee or a quiet Sunday morning.</p>"
            "<p>When you finish one article and close the tab, you didn't just read—you reclaimed attention.</p>"
        ),
    },
    {
        "external_id": "demo-2",
        "source": "demo",
        "url": "https://paulgraham.com/read.html",
        "title": "How to Read What You Already Saved",
        "domain": "paulgraham.com",
        "excerpt": "A short essay on why choice overload stops us from reading and how constraint creates momentum.",
        "word_count": 1150,
        "reading_minutes": 5.0,
        "saved_at": int(time.time()) - 86400 * 14,
        "tags": ["essays"],
        "content_html": (
            "<p>Have you ever noticed you'll happily read a random link someone just texted you, while ignoring two hundred carefully curated articles in your backlog?</p>"
            "<p>The difference is decision friction. A list of 200 titles forces you to act as an editor every time you want to relax. "
            "Giving yourself a single recommendation removes the editor's job and hands you back the reader's chair.</p>"
            "<p>If the pick isn't right for your mood, skip it without guilt. The right article for a 5-minute break is different from the right article for a 30-minute train ride.</p>"
        ),
    },
    {
        "external_id": "demo-3",
        "source": "demo",
        "url": "https://increment.com/software-architecture/small-web-services/",
        "title": "Designing Tiny Self-Hosted Web Apps That Last Years",
        "domain": "increment.com",
        "excerpt": "SQLite, zero-dependency servers, and why 40 MB of RAM is plenty for personal software.",
        "word_count": 2650,
        "reading_minutes": 11.5,
        "saved_at": int(time.time()) - 86400 * 45,
        "tags": ["engineering", "self-hosting"],
        "content_html": (
            "<p>Personal tools don't need distributed queues, Kubernetes clusters, or megabytes of client-side hydration. "
            "A single Python process backed by SQLite in WAL mode handles thousands of requests while sipping tens of megabytes of memory.</p>"
            "<p>That leaves plenty of headroom on modest home hardware—like a 4 GB Synology NAS—or lets you host for pennies on a micro VPS.</p>"
            "<p>More importantly, simple software stays boring and reliable five years after you wrote it.</p>"
        ),
    },
    {
        "external_id": "demo-4",
        "source": "demo",
        "url": "https://worksinprogress.co/issue/slow-internet-reading/",
        "title": "Long-Form Attention in an Era of Infinite Feeds",
        "domain": "worksinprogress.co",
        "excerpt": "What happens when we treat our saved articles like a personal magazine rather than an inbox.",
        "word_count": 4600,
        "reading_minutes": 20.0,
        "saved_at": int(time.time()) - 86400 * 90,
        "tags": ["culture", "longform"],
        "content_html": (
            "<p>An inbox demands zero. A magazine invites leisure. Treating Instapaper like email guarantees permanent guilt because interesting writing never stops being published.</p>"
            "<p>Instead, think of your backlog as a wine cellar or a bookshelf: you don't try to drink every bottle tonight; you pick one that fits the evening.</p>"
            "<p>Over a year, reading just two ten-minute articles a week clears more than a hundred thoughtful pieces—without ever feeling like a chore.</p>"
        ),
    },
    {
        "external_id": "demo-5",
        "source": "demo",
        "url": "https://ciechanow.ski/bicycle/",
        "title": "Deep Dive: Mechanical Systems & Visual Explanations",
        "domain": "ciechanow.ski",
        "excerpt": "A richly detailed weekend read worth saving for an uninterrupted half hour.",
        "word_count": 7800,
        "reading_minutes": 33.9,
        "saved_at": int(time.time()) - 86400 * 120,
        "tags": ["deep-dive", "science"],
        "content_html": (
            "<p>Some articles aren't meant to be skimmed between meetings. They reward thirty quiet minutes with tea and zero notifications.</p>"
            "<p>When you tell your picker you have 30+ minutes, surfacing these deep dives keeps them from sitting untouched at the bottom of your queue for years.</p>"
        ),
    },
]


def load_demo_articles(db: Database) -> int:
    count = 0
    for item in DEMO_ARTICLES:
        db.upsert_article(item)
        count += 1
    db.update_settings(
        {
            "source_type": "demo",
            "last_sync_at": str(int(time.time())),
            "last_sync_status": f"Loaded {count} sample articles",
        }
    )
    return count


def _api_v2_request(
    token: str,
    path: str,
    method: str = "GET",
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 15,
) -> Any:
    url = f"{INSTAPAPER_API_V2_BASE}{path}"
    if params:
        url = f"{url}?{urlencode(params)}"
    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code}: {detail or exc.reason}") from exc


def _parse_progress(raw_progress: Any) -> float:
    if isinstance(raw_progress, dict):
        val = raw_progress.get("percentage")
        if val is None:
            val = raw_progress.get("value")
        return float(val or 0.0)
    if raw_progress in (None, ""):
        return 0.0
    try:
        return float(raw_progress)
    except (TypeError, ValueError):
        return 0.0


def _parse_timestamp(raw_time: Any) -> int:
    if raw_time in (None, ""):
        return int(time.time())
    if isinstance(raw_time, (int, float)):
        return int(raw_time)
    if isinstance(raw_time, str):
        try:
            return int(float(raw_time))
        except ValueError:
            try:
                from datetime import datetime

                return int(datetime.fromisoformat(raw_time.replace("Z", "+00:00")).timestamp())
            except ValueError:
                return int(time.time())
    return int(time.time())


def sync_api_v2(
    db: Database,
    token: str,
    limit: int = 250,
    label: str = "",
    account_id: int | None = None,
) -> dict[str, Any]:
    """Sync unread bookmarks from Instapaper API v2 using a Personal Access Token."""
    if not token.strip():
        raise ValueError("Instapaper API v2 access token is required.")

    existing_accounts = db.list_accounts()
    default_label = label.strip() or (
        db.get_account(account_id)["label"]
        if account_id and db.get_account(account_id)
        else f"Account {len(existing_accounts) + 1}"
    )

    wpm = int(db.get_settings().get("wpm", "230"))
    items: list[dict[str, Any]] = []
    offset = 0
    page_size = min(max(limit, 1), 500)

    while True:
        payload = _api_v2_request(
            token,
            "/bookmarks",
            params={"section": "home", "limit": page_size, "offset": offset},
        )
        if isinstance(payload, list):
            page_items = payload
            total = None
        elif isinstance(payload, dict):
            page_items = payload.get("bookmarks") or payload.get("items") or payload.get("data") or []
            total = payload.get("total")
        else:
            page_items = []
            total = 0

        items.extend(page_items)
        if not page_items or len(page_items) < page_size:
            break
        offset += len(page_items)
        if total is not None and offset >= int(total):
            break

    account = db.upsert_account(
        label=default_label,
        credential=token.strip(),
        source_type="api_v2",
        account_id=account_id,
    )

    imported = 0
    for b in items:
        if not isinstance(b, dict):
            continue
        url = str(b.get("url") or "").strip()
        if not url:
            continue
        bid = str(b.get("id") or b.get("bookmark_id") or "")
        title = str(b.get("title") or url).strip()
        excerpt = str(b.get("description") or b.get("excerpt") or "").strip()
        saved_at = _parse_timestamp(b.get("time") or b.get("created_at") or b.get("saved_at"))
        progress = _parse_progress(b.get("progress"))
        raw_wc = b.get("word_count")
        try:
            word_count = int(raw_wc) if raw_wc is not None else None
        except (TypeError, ValueError):
            word_count = None
        reading_minutes = (
            estimate_reading_minutes(word_count, wpm)
            if word_count
            else None
        )
        raw_tags = b.get("tags") or []
        tags = [
            str(t.get("name")) if isinstance(t, dict) else str(t)
            for t in raw_tags
            if t is not None
        ]

        db.upsert_article(
            {
                "external_id": f"ip2:{bid}" if bid else f"url:{url}",
                "source": "api_v2",
                "account_id": account["id"],
                "account_label": account["label"],
                "url": url,
                "title": title,
                "domain": extract_domain(url),
                "excerpt": excerpt,
                "word_count": int(word_count) if word_count else None,
                "reading_minutes": reading_minutes,
                "folder": "unread",
                "tags": tags,
                "progress": progress,
                "saved_at": saved_at,
                "status": "unread",
            }
        )
        imported += 1

    db.clear_source("demo")
    status_msg = f"Synced {imported} unread articles"
    db.update_account_sync(account["id"], status_msg)
    now = int(time.time())
    db.update_settings(
        {
            "source_type": "api_v2",
            "api_token": token.strip(),
            "last_sync_at": str(now),
            "last_sync_status": f"{account['label']}: {status_msg}",
        }
    )
    return {
        "imported": imported,
        "source": "api_v2",
        "account_id": account["id"],
        "account_label": account["label"],
    }


def sync_all_api_v2_accounts(db: Database) -> dict[str, Any]:
    """Sync all linked Instapaper API v2 accounts."""
    accounts = [a for a in db.list_accounts() if a.get("source_type") == "api_v2"]
    total_imported = 0
    results = []
    for acc in accounts:
        res = sync_api_v2(
            db,
            token=acc["credential"],
            label=acc["label"],
            account_id=acc["id"],
        )
        total_imported += res["imported"]
        results.append(res)
    return {"imported": total_imported, "accounts_synced": len(results), "results": results}


def fetch_api_v2_article_text(token: str, external_id: str, wpm: int = 230) -> dict[str, Any] | None:
    """Try Instapaper API v2 parsed text endpoint when bookmark has an ip2: ID."""
    if not token or not external_id.startswith("ip2:"):
        return None
    bid = external_id.split(":", 1)[1]
    try:
        url = f"{INSTAPAPER_API_V2_BASE}/bookmarks/{bid}/parse"
        req = Request(url, headers={"Authorization": f"Bearer {token.strip()}"})
        with urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        # Endpoint may return HTML directly or JSON wrapping HTML
        if raw.lstrip().startswith("{"):
            parsed = json.loads(raw)
            html_body = parsed.get("html") or parsed.get("text") or parsed.get("content") or ""
        else:
            html_body = raw
        if not html_body.strip():
            return None
        return clean_html_fragment(html_body, wpm=wpm)
    except (HTTPError, URLError, ValueError):
        return None


def archive_in_instapaper_v2(token: str, external_id: str) -> tuple[bool, str]:
    """Attempt to move a bookmark to archive via Instapaper API v2."""
    if not token or not external_id.startswith("ip2:"):
        return False, "Archived locally (not an API v2 bookmark)"
    bid = external_id.split(":", 1)[1]
    for path, body in [
        (f"/bookmarks/{bid}/move", {"section": "archive"}),
        (f"/bookmarks/{bid}/archive", {}),
    ]:
        try:
            _api_v2_request(token, path, method="POST", body=body)
            return True, "Archived in Instapaper"
        except HTTPError as exc:
            if exc.code in (404, 405):
                continue
            return False, f"Archived locally (Instapaper returned HTTP {exc.code})"
        except URLError as exc:
            return False, f"Archived locally (network error: {exc.reason})"
    return False, "Archived locally (remote archive endpoint unavailable)"


def _parse_rss_date(date_str: str | None) -> int:
    if not date_str:
        return int(time.time())
    try:
        return int(parsedate_to_datetime(date_str).timestamp())
    except Exception:
        return int(time.time())


def sync_rss_feed(db: Database, rss_url: str) -> dict[str, Any]:
    """Sync unread articles from a private Instapaper RSS feed URL."""
    rss_url = rss_url.strip()
    if not rss_url.startswith(("http://", "https://")):
        raise ValueError("Please provide a valid http(s) RSS feed URL.")

    wpm = int(db.get_settings().get("wpm", "230"))
    req = Request(rss_url, headers={"User-Agent": "InstapaperPicker/1.0"})
    with urlopen(req, timeout=15) as resp:
        xml_bytes = resp.read(5_000_000)

    root = ET.fromstring(xml_bytes)
    items = root.findall(".//item")
    imported = 0

    for item in items:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not link:
            continue
        guid = (item.findtext("guid") or link).strip()
        description = (item.findtext("description") or "").strip()
        pub_date = _parse_rss_date(item.findtext("pubDate"))

        cleaned = clean_html_fragment(description, wpm=wpm) if description else {}
        excerpt = str(cleaned.get("excerpt") or "")
        # Only trust RSS description word count if it looks like a full-text feed (>120 words)
        wc = int(cleaned.get("word_count") or 0)
        reading_minutes = cleaned.get("reading_minutes") if wc >= 120 else None
        content_html = str(cleaned.get("content_html") or "") if wc >= 120 else ""

        db.upsert_article(
            {
                "external_id": f"rss:{guid}",
                "source": "rss",
                "url": link,
                "title": title or link,
                "domain": extract_domain(link),
                "excerpt": excerpt,
                "content_html": content_html,
                "word_count": wc if wc >= 120 else None,
                "reading_minutes": reading_minutes,
                "folder": "unread",
                "saved_at": pub_date,
                "status": "unread",
            }
        )
        imported += 1

    db.clear_source("demo")
    now = int(time.time())
    db.update_settings(
        {
            "source_type": "rss",
            "rss_url": rss_url,
            "last_sync_at": str(now),
            "last_sync_status": f"Synced {imported} articles from RSS feed",
        }
    )
    return {"imported": imported, "source": "rss"}


def import_csv_text(
    db: Database, csv_text: str, include_folders: tuple[str, ...] = ("unread",)
) -> dict[str, Any]:
    """Import an Instapaper CSV export (URL,Title,Selection,Folder,Timestamp,Tags)."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    allowed = {f.strip().lower() for f in include_folders}
    imported = 0
    skipped = 0

    for row in reader:
        # Support case-insensitive column lookup
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        url = norm.get("url", "")
        if not url:
            continue
        folder = norm.get("folder", "unread") or "unread"
        if allowed and "all" not in allowed and folder.lower() not in allowed:
            skipped += 1
            continue

        title = norm.get("title") or url
        selection = norm.get("selection", "")
        tags_raw = norm.get("tags", "")
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()] if tags_raw else []
        try:
            saved_at = int(float(norm.get("timestamp") or time.time()))
        except ValueError:
            saved_at = int(time.time())

        db.upsert_article(
            {
                "external_id": f"csv:{url}",
                "source": "csv",
                "url": url,
                "title": title,
                "domain": extract_domain(url),
                "excerpt": selection,
                "folder": folder,
                "tags": tags,
                "saved_at": saved_at,
                "status": "archived" if folder.lower() == "archive" else "unread",
            }
        )
        imported += 1

    db.clear_source("demo")
    now = int(time.time())
    db.update_settings(
        {
            "source_type": "csv",
            "last_sync_at": str(now),
            "last_sync_status": f"Imported {imported} articles from CSV",
        }
    )
    return {"imported": imported, "skipped": skipped, "source": "csv"}
