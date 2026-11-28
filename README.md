# Folio — Instapaper Backlog Picker

A tiny (~30 MB RAM), zero-dependency web app that helps you actually read your Instapaper backlog.

When you open Folio, it either:
- **Asks how much time you have** (`5 min`, `15 min`, `30+ min`, custom minutes, or `Surprise me`), or
- **Immediately recommends one article** (toggleable in **Connect → Opening Behavior**).

## Features
- **3 ways to connect Instapaper**:
  1. **Instapaper API v2** (Personal Access Token from `instapaper.com/developers/applications`): live sync + fetches parsed text + archives articles back in Instapaper.
  2. **Private Unread RSS feed**: live read-only sync.
  3. **Instapaper CSV Export**: upload `instapaper-export.csv` from Instapaper Settings.
- **Built-in clean reader view** (Paper / Sepia / Night themes) plus **Open Original ↗**.
- **Reading-time estimator** using background extraction + SQLite caching.
- **Optional password gate** (`APP_PASSWORD` env var) if you expose it on a public domain.

## Run Locally (with `uv`)
```bash
uv run python -m app.server
# Open http://localhost:8090
```

Run tests:
```bash
uv run python -m unittest discover -s tests -v
# or with pytest:
uv run pytest -v
```

## Run with Docker (Synology NAS / VPS)
```bash
docker compose up -d --build
```
Memory footprint is typically **25–40 MB RAM** (`mem_limit: 96m` in `docker-compose.yml`).
