"""Automated tests for Instapaper Backlog Picker."""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from app.connectors import import_csv_text, load_demo_articles, sync_api_v2, sync_rss_feed
from app.db import Database
from app.extractor import clean_html_fragment, estimate_reading_minutes
from app.recommender import pick_recommendation
from app.server import AppContext, create_handler


class TestExtractor(unittest.TestCase):
    def test_clean_html_fragment_counts_words_and_minutes(self) -> None:
        words = " ".join(["reading"] * 460)
        raw = (
            "<html><head><title>Sample</title></head>"
            f"<body><nav>Menu</nav><article><p>{words}</p></article></body></html>"
        )
        res = clean_html_fragment(raw, wpm=230)
        self.assertEqual(res["word_count"], 460)
        self.assertEqual(res["reading_minutes"], 2.0)
        self.assertNotIn("Menu", res["content_html"])

    def test_estimate_reading_minutes_floor(self) -> None:
        self.assertEqual(estimate_reading_minutes(50, wpm=230), 1.0)


class TestConnectorsAndRecommender(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_csv_import_filters_unread_by_default(self) -> None:
        csv_data = (
            "URL,Title,Selection,Folder,Timestamp,Tags\n"
            "https://example.com/a,Unread Article,Great quote,Unread,1700000000,\"tech,ai\"\n"
            "https://example.com/b,Archived Article,,Archive,1690000000,\n"
        )
        res = import_csv_text(self.db, csv_data)
        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["skipped"], 1)
        articles = self.db.list_articles(status="unread")
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0]["title"], "Unread Article")
        self.assertEqual(articles[0]["tags"], ["tech", "ai"])

    def test_rss_sync_parses_items(self) -> None:
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <title>Instapaper: Unread</title>
            <item>
              <title>RSS Essay</title>
              <link>https://example.org/essay</link>
              <guid>item-123</guid>
              <description>Short preview summary.</description>
              <pubDate>Mon, 10 Nov 2025 12:00:00 GMT</pubDate>
            </item>
          </channel>
        </rss>"""

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _limit=-1):
                return rss_xml

        with patch("app.connectors.urlopen", return_value=FakeResp()):
            res = sync_rss_feed(self.db, "https://www.instapaper.com/rss/1/secret")
        self.assertEqual(res["imported"], 1)
        items = self.db.list_articles(status="unread")
        self.assertEqual(items[0]["title"], "RSS Essay")
        self.assertEqual(items[0]["domain"], "example.org")

    def test_api_v2_sync_imports_bookmarks(self) -> None:
        payload = json.dumps(
            {
                "bookmarks": [
                    {
                        "id": 999,
                        "url": "https://blog.example.com/post",
                        "title": "API v2 Bookmark",
                        "description": "Nice summary",
                        "word_count": 1150,
                        "progress": {"percentage": 0.25, "timestamp": int(time.time())},
                        "time": int(time.time()) - 86400,
                        "tags": [{"name": "systems"}],
                    }
                ]
            }
        ).encode("utf-8")

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return payload

        with patch("app.connectors.urlopen", return_value=FakeResp()):
            res = sync_api_v2(self.db, "secret-token", label="Personal")

        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["account_label"], "Personal")
        items = self.db.list_articles(status="unread")
        self.assertEqual(items[0]["reading_minutes"], 5.0)
        self.assertEqual(items[0]["tags"], ["systems"])
        self.assertEqual(items[0]["account_label"], "Personal")
        self.assertEqual(len(self.db.list_accounts()), 1)

    def test_multiple_accounts_coexist(self) -> None:
        p1 = json.dumps({"bookmarks": [{"id": 101, "url": "https://a.com/1", "title": "A1"}]}).encode("utf-8")
        p2 = json.dumps({"bookmarks": [{"id": 202, "url": "https://b.com/2", "title": "B2"}]}).encode("utf-8")

        class Resp:
            def __init__(self, data: bytes) -> None:
                self.data = data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self.data

        with patch("app.connectors.urlopen", side_effect=[Resp(p1), Resp(p2)]):
            sync_api_v2(self.db, "tok-1", label="Personal")
            sync_api_v2(self.db, "tok-2", label="Work")

        accounts = self.db.list_accounts()
        self.assertEqual([a["label"] for a in accounts], ["Personal", "Work"])
        items = self.db.list_articles(status="unread")
        self.assertEqual(len(items), 2)
        labels = {i["title"]: i["account_label"] for i in items}
        self.assertEqual(labels, {"A1": "Personal", "B2": "Work"})

    def test_recommender_respects_time_window_and_exclusions(self) -> None:
        load_demo_articles(self.db)
        quick = pick_recommendation(self.db, target_minutes=5, seed=42)
        self.assertIsNotNone(quick)
        assert quick is not None
        self.assertLessEqual(quick["reading_minutes"], 6.0)
        self.assertTrue(quick["exact_time_fit"])

        alt = pick_recommendation(
            self.db, target_minutes=5, exclude_ids={quick["id"]}, seed=42
        )
        self.assertIsNotNone(alt)
        assert alt is not None
        self.assertNotEqual(alt["id"], quick["id"])


class _FakeSocket:
    def makefile(self, *_args, **_kwargs):
        return io.BytesIO()


def _invoke_handler(
    handler_cls,
    method: str,
    path: str,
    body: dict | None = None,
    cookie: str = "",
) -> tuple[int, dict[str, str], bytes]:
    """Exercise BaseHTTPRequestHandler in-memory without opening network sockets."""
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = Message()
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_body))
    if cookie:
        headers["Cookie"] = cookie

    handler = handler_cls.__new__(handler_cls)
    handler.request = _FakeSocket()
    handler.client_address = ("127.0.0.1", 0)
    handler.server = None
    handler.requestline = f"{method} {path} HTTP/1.1"
    handler.command = method
    handler.path = path
    handler.request_version = "HTTP/1.1"
    handler.headers = headers
    handler.rfile = io.BytesIO(raw_body)
    handler.wfile = io.BytesIO()
    handler.close_connection = True

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    else:
        raise ValueError(method)

    raw_response = handler.wfile.getvalue()
    head, _, resp_body = raw_response.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status_code = int(lines[0].split(" ")[1])
    resp_headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


class TestHTTPHandler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "http_test.db")
        self.ctx = AppContext(self.db)
        self.ctx.bootstrap_demo_if_empty()
        self.handler_cls = create_handler(self.ctx)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_bootstrap_recommend_and_archive_flow(self) -> None:
        status, _, raw = _invoke_handler(self.handler_cls, "GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        boot = json.loads(raw)
        self.assertEqual(boot["settings"]["open_mode"], "ask_time")
        self.assertIsNone(boot["initial_pick"])
        self.assertGreater(boot["stats"]["unread_count"], 0)

        # Serve static index
        status_idx, _, html_bytes = _invoke_handler(self.handler_cls, "GET", "/")
        self.assertEqual(status_idx, 200)
        self.assertIn(b"How much time do you have?", html_bytes)

        # Switch to instant pick on open
        status_s, _, _ = _invoke_handler(
            self.handler_cls, "POST", "/api/settings", body={"open_mode": "instant"}
        )
        self.assertEqual(status_s, 200)
        _, _, raw2 = _invoke_handler(self.handler_cls, "GET", "/api/bootstrap")
        boot2 = json.loads(raw2)
        self.assertIsNotNone(boot2["initial_pick"])

        # Recommend a 15-min article and archive it
        _, _, rec_raw = _invoke_handler(self.handler_cls, "GET", "/api/recommend?minutes=15")
        rec = json.loads(rec_raw)
        article_id = rec["article"]["id"]

        status_a, _, arch_raw = _invoke_handler(
            self.handler_cls, "POST", f"/api/articles/{article_id}/archive", body={}
        )
        self.assertEqual(status_a, 200)
        arch = json.loads(arch_raw)
        self.assertEqual(arch["status"], "archived")
        self.assertEqual(arch["stats"]["archived_count"], 1)

    def test_password_protection_and_login_cookie(self) -> None:
        pw_db = Database(Path(self.tmp.name) / "pw.db")
        pw_ctx = AppContext(pw_db, app_password="secret")
        pw_ctx.bootstrap_demo_if_empty()
        pw_handler = create_handler(pw_ctx)

        status_unauth, _, _ = _invoke_handler(pw_handler, "GET", "/api/bootstrap")
        self.assertEqual(status_unauth, 401)

        status_bad, _, _ = _invoke_handler(
            pw_handler, "POST", "/api/auth/login", body={"password": "wrong"}
        )
        self.assertEqual(status_bad, 403)

        status_ok, hdrs, _ = _invoke_handler(
            pw_handler, "POST", "/api/auth/login", body={"password": "secret"}
        )
        self.assertEqual(status_ok, 200)
        cookie_val = hdrs["set-cookie"].split(";", 1)[0]

        status_authed, _, _ = _invoke_handler(
            pw_handler, "GET", "/api/bootstrap", cookie=cookie_val
        )
        self.assertEqual(status_authed, 200)


if __name__ == "__main__":
    unittest.main()
