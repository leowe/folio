"""Zero-dependency, low-RAM HTTP server for Instapaper Backlog Picker."""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .connectors import (
    archive_in_instapaper_v2,
    fetch_api_v2_article_text,
    import_csv_text,
    load_demo_articles,
    sync_all_api_v2_accounts,
    sync_api_v2,
    sync_rss_feed,
)
from .db import Database
from .extractor import fetch_and_extract_url
from .recommender import pick_recommendation


STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class AppContext:
    """Shared application state for request handlers and background estimator."""

    def __init__(self, db: Database, app_password: str = "") -> None:
        self.db = db
        self.app_password = app_password
        self.session_secret = os.environ.get("SESSION_SECRET") or secrets.token_hex(24)
        self.estimate_lock = threading.Lock()
        self.estimating = False
        self.estimate_progress = {"done": 0, "total": 0, "running": False}

    def bootstrap_demo_if_empty(self) -> None:
        stats = self.db.get_stats()
        settings = self.db.get_settings()
        if (
            stats["unread_count"] == 0
            and stats["archived_count"] == 0
            and settings.get("source_type") == "demo"
            and settings.get("last_sync_at") == "0"
        ):
            load_demo_articles(self.db)

    def make_session_cookie(self) -> str:
        sig = hmac.new(
            self.session_secret.encode("utf-8"),
            b"authenticated",
            hashlib.sha256,
        ).hexdigest()
        return f"1.{sig}"

    def verify_session_cookie(self, token: str | None) -> bool:
        if not self.app_password:
            return True
        if not token or "." not in token:
            return False
        expected = self.make_session_cookie()
        return hmac.compare_digest(token, expected)

    def token_for_article(self, article: dict[str, Any]) -> str:
        acc_id = article.get("account_id")
        if acc_id is not None:
            acc = self.db.get_account(int(acc_id))
            if acc and acc.get("credential"):
                return str(acc["credential"])
        return self.db.get_settings().get("api_token", "")

    def public_accounts(self) -> list[dict[str, Any]]:
        accounts = self.db.list_accounts()
        return [
            {
                "id": a["id"],
                "label": a["label"],
                "source_type": a["source_type"],
                "last_sync_at": a["last_sync_at"],
                "last_sync_status": a["last_sync_status"],
                "unread_count": a["unread_count"],
            }
            for a in accounts
        ]

    def start_background_estimate(self, batch_limit: int = 20) -> dict[str, Any]:
        with self.estimate_lock:
            if self.estimating:
                return dict(self.estimate_progress)
            targets = self.db.list_articles_missing_estimate(limit=batch_limit)
            if not targets:
                self.estimate_progress = {"done": 0, "total": 0, "running": False}
                return dict(self.estimate_progress)
            self.estimating = True
            self.estimate_progress = {"done": 0, "total": len(targets), "running": True}

        def _worker() -> None:
            settings = self.db.get_settings()
            wpm = int(settings.get("wpm", "230"))
            for idx, article in enumerate(targets, start=1):
                try:
                    extracted = None
                    token = self.token_for_article(article)
                    if article.get("source") == "api_v2" and token:
                        extracted = fetch_api_v2_article_text(
                            token, article.get("external_id", ""), wpm=wpm
                        )
                    if not extracted:
                        extracted = fetch_and_extract_url(article["url"], wpm=wpm, timeout=8)
                    wc = int(extracted.get("word_count") or 0)
                    mins = extracted.get("reading_minutes")
                    if wc > 0 and mins is not None:
                        self.db.update_article_content(
                            article["id"],
                            str(extracted.get("content_html") or ""),
                            str(extracted.get("excerpt") or ""),
                            wc,
                            float(mins),
                        )
                except Exception:
                    pass
                with self.estimate_lock:
                    self.estimate_progress["done"] = idx
            with self.estimate_lock:
                self.estimating = False
                self.estimate_progress["running"] = False

        threading.Thread(target=_worker, daemon=True).start()
        return dict(self.estimate_progress)


def create_handler(ctx: AppContext) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "InstapaperPicker/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("QUIET_LOGS") != "1":
                super().log_message(format, *args)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > 12_000_000:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                self._send_json(404, {"error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(path))
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _is_authenticated(self) -> bool:
            if not ctx.app_password:
                return True
            raw_cookie = self.headers.get("Cookie")
            if not raw_cookie:
                return False
            c = cookies.SimpleCookie()
            c.load(raw_cookie)
            morsel = c.get("ip_session")
            return ctx.verify_session_cookie(morsel.value if morsel else None)

        def _require_auth(self) -> bool:
            if self._is_authenticated():
                return True
            self._send_json(401, {"error": "Authentication required", "auth_required": True})
            return False

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json(200, {"status": "ok"})
                return

            if path == "/api/auth/status":
                self._send_json(
                    200,
                    {
                        "auth_required": bool(ctx.app_password),
                        "authenticated": self._is_authenticated(),
                    },
                )
                return

            if not path.startswith("/api/"):
                rel = "index.html" if path == "/" else path.lstrip("/")
                target = (STATIC_DIR / rel).resolve()
                if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                    self._send_json(403, {"error": "Forbidden"})
                    return
                if not target.exists():
                    target = STATIC_DIR / "index.html"
                self._send_file(target)
                return

            if not self._require_auth():
                return

            if path == "/api/bootstrap":
                settings = dict(ctx.db.get_settings())
                # Mask secret token in UI bootstrap while indicating if configured
                has_token = bool(settings.get("api_token"))
                settings["has_api_token"] = has_token
                settings["api_token"] = ""
                stats = ctx.db.get_stats()
                initial_pick = None
                if settings.get("open_mode") == "instant":
                    initial_pick = pick_recommendation(ctx.db, target_minutes=None)
                self._send_json(
                    200,
                    {
                        "settings": settings,
                        "accounts": ctx.public_accounts(),
                        "stats": stats,
                        "initial_pick": initial_pick,
                        "estimate_progress": ctx.estimate_progress,
                    },
                )
                return

            if path == "/api/recommend":
                raw_min = qs.get("minutes", [None])[0]
                target_minutes = float(raw_min) if raw_min not in (None, "", "any") else None
                raw_exclude = qs.get("exclude", [""])[0]
                exclude_ids = {
                    int(x) for x in raw_exclude.split(",") if x.strip().isdigit()
                }
                rec = pick_recommendation(
                    ctx.db, target_minutes=target_minutes, exclude_ids=exclude_ids
                )
                self._send_json(200, {"article": rec, "stats": ctx.db.get_stats()})
                return

            if path == "/api/articles":
                status = qs.get("status", ["unread"])[0]
                search = qs.get("q", [""])[0]
                raw_max = qs.get("max_minutes", [None])[0]
                max_min = float(raw_max) if raw_max else None
                articles = ctx.db.list_articles(status=status, search=search, max_minutes=max_min)
                self._send_json(200, {"articles": articles, "stats": ctx.db.get_stats()})
                return

            if path.startswith("/api/articles/") and path.endswith("/read"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[2].isdigit():
                    self._handle_read_article(int(parts[2]))
                    return

            if path == "/api/estimate":
                self._send_json(200, ctx.estimate_progress)
                return

            self._send_json(404, {"error": "Not found"})

        def _handle_read_article(self, article_id: int) -> None:
            article = ctx.db.get_article(article_id)
            if not article:
                self._send_json(404, {"error": "Article not found"})
                return

            if not article.get("content_html"):
                settings = ctx.db.get_settings()
                wpm = int(settings.get("wpm", "230"))
                token = ctx.token_for_article(article)
                extracted = None
                if article.get("source") == "api_v2" and token:
                    extracted = fetch_api_v2_article_text(
                        token, article.get("external_id", ""), wpm=wpm
                    )
                if not extracted:
                    try:
                        extracted = fetch_and_extract_url(article["url"], wpm=wpm, timeout=10)
                    except Exception as exc:
                        self._send_json(
                            200,
                            {
                                "article": article,
                                "fetch_error": f"Could not extract page cleanly ({exc}). You can open the original link instead.",
                            },
                        )
                        return

                wc = int(extracted.get("word_count") or 0)
                mins = extracted.get("reading_minutes") or article.get("reading_minutes") or 5.0
                ctx.db.update_article_content(
                    article_id,
                    str(extracted.get("content_html") or ""),
                    str(extracted.get("excerpt") or ""),
                    wc,
                    float(mins),
                )
                article = ctx.db.get_article(article_id)

            self._send_json(200, {"article": article, "fetch_error": None})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/auth/login":
                pw = str(body.get("password") or "")
                if not ctx.app_password or hmac.compare_digest(pw, ctx.app_password):
                    cookie_val = ctx.make_session_cookie()
                    self._send_json(
                        200,
                        {"authenticated": True},
                        extra_headers={
                            "Set-Cookie": f"ip_session={cookie_val}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
                        },
                    )
                else:
                    self._send_json(403, {"error": "Incorrect password"})
                return

            if not self._require_auth():
                return

            if path == "/api/settings":
                allowed = {
                    k: v
                    for k, v in body.items()
                    if k in {"open_mode", "default_minutes", "wpm", "theme"}
                }
                settings = ctx.db.update_settings(allowed)
                settings["has_api_token"] = bool(settings.get("api_token"))
                settings["api_token"] = ""
                self._send_json(200, {"settings": settings})
                return

            if path == "/api/sync/demo":
                count = load_demo_articles(ctx.db)
                self._send_json(
                    200,
                    {"imported": count, "stats": ctx.db.get_stats(), "message": f"Loaded {count} sample articles."},
                )
                return

            if path == "/api/sync/api-v2":
                token = str(body.get("token") or "").strip()
                label = str(body.get("label") or "").strip()
                account_id = body.get("account_id")
                if not token and account_id is not None:
                    acc = ctx.db.get_account(int(account_id))
                    token = acc["credential"] if acc else ""
                if not token:
                    token = ctx.db.get_settings().get("api_token", "").strip()
                try:
                    res = sync_api_v2(
                        ctx.db,
                        token,
                        label=label,
                        account_id=int(account_id) if account_id is not None else None,
                    )
                    self._send_json(
                        200,
                        {
                            **res,
                            "accounts": ctx.public_accounts(),
                            "stats": ctx.db.get_stats(),
                        },
                    )
                except Exception as exc:
                    self._send_json(400, {"error": f"API v2 sync failed: {exc}"})
                return

            if path == "/api/sync/all":
                try:
                    res = sync_all_api_v2_accounts(ctx.db)
                    self._send_json(
                        200,
                        {
                            **res,
                            "accounts": ctx.public_accounts(),
                            "stats": ctx.db.get_stats(),
                        },
                    )
                except Exception as exc:
                    self._send_json(400, {"error": f"Sync all failed: {exc}"})
                return

            if path.startswith("/api/accounts/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[2].isdigit():
                    acc_id = int(parts[2])
                    action = parts[3]
                    acc = ctx.db.get_account(acc_id)
                    if not acc:
                        self._send_json(404, {"error": "Account not found"})
                        return
                    if action == "sync":
                        try:
                            res = sync_api_v2(
                                ctx.db,
                                token=acc["credential"],
                                label=acc["label"],
                                account_id=acc_id,
                            )
                            self._send_json(
                                200,
                                {
                                    **res,
                                    "accounts": ctx.public_accounts(),
                                    "stats": ctx.db.get_stats(),
                                },
                            )
                        except Exception as exc:
                            self._send_json(400, {"error": f"Sync failed: {exc}"})
                        return
                    if action == "remove":
                        ctx.db.delete_account(acc_id, remove_articles=True)
                        self._send_json(
                            200,
                            {
                                "accounts": ctx.public_accounts(),
                                "stats": ctx.db.get_stats(),
                            },
                        )
                        return

            if path == "/api/sync/rss":
                rss_url = str(body.get("rss_url") or ctx.db.get_settings().get("rss_url") or "").strip()
                try:
                    res = sync_rss_feed(ctx.db, rss_url)
                    self._send_json(200, {**res, "stats": ctx.db.get_stats()})
                except Exception as exc:
                    self._send_json(400, {"error": f"RSS sync failed: {exc}"})
                return

            if path == "/api/sync/csv":
                csv_text = str(body.get("csv_text") or "")
                include_all = bool(body.get("include_all", False))
                if not csv_text.strip():
                    self._send_json(400, {"error": "CSV content is empty."})
                    return
                folders = ("all",) if include_all else ("unread",)
                res = import_csv_text(ctx.db, csv_text, include_folders=folders)
                self._send_json(200, {**res, "stats": ctx.db.get_stats()})
                return

            if path == "/api/estimate":
                progress = ctx.start_background_estimate(batch_limit=int(body.get("limit") or 20))
                self._send_json(200, progress)
                return

            if path.startswith("/api/articles/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[2].isdigit():
                    article_id = int(parts[2])
                    action = parts[3]
                    article = ctx.db.get_article(article_id)
                    if not article:
                        self._send_json(404, {"error": "Article not found"})
                        return

                    if action == "archive":
                        ctx.db.mark_status(article_id, "archived")
                        token = ctx.token_for_article(article)
                        remote_msg = "Marked as read"
                        if article.get("source") == "api_v2" and token:
                            _, remote_msg = archive_in_instapaper_v2(
                                token, article.get("external_id", "")
                            )
                        self._send_json(
                            200,
                            {
                                "status": "archived",
                                "message": remote_msg,
                                "stats": ctx.db.get_stats(),
                            },
                        )
                        return

                    if action == "snooze":
                        hours = int(body.get("hours") or 24)
                        until = int(time.time()) + hours * 3600
                        ctx.db.mark_status(article_id, "snoozed", snoozed_until=until)
                        self._send_json(
                            200,
                            {
                                "status": "snoozed",
                                "message": f"Snoozed for {hours}h",
                                "stats": ctx.db.get_stats(),
                            },
                        )
                        return

                    if action == "restore":
                        ctx.db.mark_status(article_id, "unread", snoozed_until=0)
                        self._send_json(
                            200,
                            {"status": "unread", "stats": ctx.db.get_stats()},
                        )
                        return

            self._send_json(404, {"error": "Not found"})

    return Handler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8090,
    db_path: str | Path = "./data/instapaper.db",
    app_password: str = "",
) -> ThreadingHTTPServer:
    db = Database(db_path)
    ctx = AppContext(db=db, app_password=app_password)
    ctx.bootstrap_demo_if_empty()
    handler = create_handler(ctx)
    return ThreadingHTTPServer((host, port), handler)


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    db_path = os.environ.get("DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "instapaper.db"))
    app_password = os.environ.get("APP_PASSWORD", "")
    server = create_server(host=host, port=port, db_path=db_path, app_password=app_password)
    print(f"Instapaper Picker listening on http://{host}:{port} (db: {db_path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
