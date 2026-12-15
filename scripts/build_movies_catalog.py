#!/usr/bin/env python3
"""
Batch Movies Catalog Builder, Validator & Deduplicating Merger for GitHub Pages.
- Reads authorized movie feeds (JSON, CSV, or M3U) from local `sources/` files
  or an optional `MOVIES_FEED_URL` (supports `{page}` pagination placeholder).
- Each run adds up to `MAX_NEW_PER_RUN` (default: 500) NEW unique movies,
  strictly skipping duplicates already in `docs/movies.json` / `docs/catalog.json`.
- Tracks pagination cursor in `docs/movies_state.json` so consecutive runs
  rapidly fill the database up to `MAX_MOVIES` / `MAX_FILE_BYTES`.
"""

import csv
import io
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

DOCS_DIR = os.environ.get("DOCS_DIR", "docs")
SOURCES_DIR = os.environ.get("SOURCES_DIR", "sources")
MOVIES_OUT = os.path.join(DOCS_DIR, "movies.json")
CATALOG_OUT = os.path.join(DOCS_DIR, "catalog.json")
STATE_OUT = os.path.join(DOCS_DIR, "movies_state.json")
FEED_URL = os.environ.get("MOVIES_FEED_URL", "").strip()

MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "500"))
MAX_MOVIES = int(os.environ.get("MAX_MOVIES", "2000"))
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(4 * 1024 * 1024)))
MAX_PAGES_PER_RUN = int(os.environ.get("MAX_PAGES_PER_RUN", "25"))
HTTP_TIMEOUT_SEC = 15

SAFE_HTTP_RE = re.compile(r"^https?://", re.IGNORECASE)
ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


def safe_http_url(val: str) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if not s or len(s) > 2048:
        return ""
    if not SAFE_HTTP_RE.match(s):
        return ""
    return s


def normalize_genres(raw) -> str:
    if not raw:
        return ""
    parts = raw if isinstance(raw, list) else str(raw).split(",")
    seen = set()
    out = []
    for p in parts:
        clean = str(p or "").strip()
        if not clean:
            continue
        k = clean.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(clean)
    return ", ".join(out)


def movie_dedup_key(movie: dict) -> str:
    return f"{movie['title_ka'].lower()}|{movie['year']}"


def normalize_movie(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    raw_type = str(raw.get("type", "movie") or "movie").strip().lower()
    if raw_type not in ("movie", "film", "vod", ""):
        return None

    stream_url = safe_http_url(raw.get("stream_url") or raw.get("url") or raw.get("src") or "")
    if not stream_url:
        return None

    title_ka = str(raw.get("title_ka") or raw.get("title") or raw.get("name") or "").strip()
    title_en = str(raw.get("title_en") or raw.get("original_title") or "").strip()
    if not title_ka and not title_en:
        return None

    return {
        "type": "movie",
        "title_ka": title_ka or title_en,
        "title_en": title_en,
        "year": str(raw.get("year") or "").strip()[:10],
        "genre": normalize_genres(raw.get("genre") or raw.get("genres") or ""),
        "description": str(raw.get("description") or raw.get("plot") or "").strip()[:1200],
        "poster": safe_http_url(raw.get("poster") or raw.get("image") or raw.get("tvg-logo") or ""),
        "quality": str(raw.get("quality") or "HD").strip()[:24],
        "stream_url": stream_url,
        "category": str(raw.get("category") or "movies").strip()[:64],
    }


def parse_json_payload(text: str) -> list[dict]:
    data = json.loads(text)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("movies", "items", "data", "results"):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
    return []


def parse_csv_payload(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text))
    return [dict(row) for row in reader if isinstance(row, dict)]


def parse_m3u_payload(text: str) -> list[dict]:
    items = []
    cur_meta = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            attrs = dict(ATTR_RE.findall(line))
            title = line.split(",", 1)[1].strip() if "," in line else ""
            cur_meta = {
                "type": "movie",
                "title_ka": title,
                "genre": attrs.get("group-title", ""),
                "poster": attrs.get("tvg-logo", ""),
                "year": attrs.get("year", ""),
                "quality": attrs.get("quality", "HD"),
            }
        elif not line.startswith("#") and cur_meta is not None:
            cur_meta["stream_url"] = line
            items.append(cur_meta)
            cur_meta = None
    return items


def fetch_url_items(url: str) -> list[dict]:
    safe = safe_http_url(url)
    if not safe:
        return []
    req = urllib.request.Request(safe, headers={"Accept": "application/json, text/csv, text/plain"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        raw_bytes = resp.read(MAX_FILE_BYTES * 2)
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return parse_json_payload(text)
    if "#EXTM3U" in text[:256] or "#EXTINF:" in text[:1024]:
        return parse_m3u_payload(text)
    return parse_csv_payload(text)


def load_local_sources() -> list[dict]:
    collected = []
    if not os.path.isdir(SOURCES_DIR):
        return collected
    for fname in sorted(os.listdir(SOURCES_DIR)):
        fpath = os.path.join(SOURCES_DIR, fname)
        if not os.path.isfile(fpath):
            continue
        low = fname.lower()
        with open(fpath, "r", encoding="utf-8", errors="replace") as f:
            text = f.read().lstrip("\ufeff")
        if low.endswith(".json"):
            collected.extend(parse_json_payload(text))
        elif low.endswith(".csv"):
            collected.extend(parse_csv_payload(text))
        elif low.endswith(".m3u") or low.endswith(".m3u8"):
            collected.extend(parse_m3u_payload(text))
    return collected


def load_state() -> dict:
    if os.path.isfile(STATE_OUT):
        try:
            with open(STATE_OUT, "r", encoding="utf-8") as f:
                st = json.load(f)
            if isinstance(st, dict):
                return st
        except Exception:
            pass
    return {"next_page": 1, "total_runs": 0}


def save_state(state: dict) -> None:
    os.makedirs(DOCS_DIR, exist_ok=True)
    with open(STATE_OUT, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_existing_catalog() -> tuple[list[dict], list[dict]]:
    raw_movies = []
    series = []
    if os.path.isfile(MOVIES_OUT):
        try:
            with open(MOVIES_OUT, "r", encoding="utf-8") as f:
                raw_movies.extend(parse_json_payload(f.read()))
        except Exception:
            pass
    if os.path.isfile(CATALOG_OUT):
        try:
            with open(CATALOG_OUT, "r", encoding="utf-8") as f:
                raw = json.loads(f.read())
            items = raw if isinstance(raw, list) else (
                (raw.get("movies") or []) + (raw.get("series") or []) + (raw.get("items") or [])
                if isinstance(raw, dict) else []
            )
            for it in items:
                if not isinstance(it, dict):
                    continue
                if str(it.get("type", "")).lower() == "series" or it.get("seasons"):
                    series.append(it)
                else:
                    raw_movies.append(it)
        except Exception:
            pass

    # Deduplicate existing movies once
    seen = set()
    clean_movies = []
    for rm in raw_movies:
        norm = normalize_movie(rm)
        if not norm:
            continue
        k = movie_dedup_key(norm)
        if k in seen:
            continue
        seen.add(k)
        clean_movies.append(norm)
    return clean_movies, series


def enforce_byte_cap(items: list[dict], max_bytes: int) -> list[dict]:
    while items:
        encoded = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) <= max_bytes:
            return items
        items = items[:-10] if len(items) > 10 else items[:-1]
    return []


def main() -> int:
    existing_movies, existing_series = load_existing_catalog()
    state = load_state()
    seen_keys = {movie_dedup_key(m) for m in existing_movies}
    added_this_run = []
    skipped_dups = 0

    def try_add(raw_items: list[dict]) -> None:
        nonlocal skipped_dups
        for raw in raw_items:
            if len(added_this_run) >= MAX_NEW_PER_RUN:
                return
            if len(existing_movies) + len(added_this_run) >= MAX_MOVIES:
                return
            norm = normalize_movie(raw)
            if not norm:
                continue
            k = movie_dedup_key(norm)
            if k in seen_keys:
                skipped_dups += 1
                continue
            seen_keys.add(k)
            added_this_run.append(norm)

    # 1. Remote authorized feed (supports `{page}` pagination to fill up to 500 new/run)
    if FEED_URL and len(existing_movies) < MAX_MOVIES:
        if "{page}" in FEED_URL:
            page = max(1, int(state.get("next_page", 1)))
            pages_fetched = 0
            while (
                pages_fetched < MAX_PAGES_PER_RUN
                and len(added_this_run) < MAX_NEW_PER_RUN
                and len(existing_movies) + len(added_this_run) < MAX_MOVIES
            ):
                page_url = FEED_URL.replace("{page}", str(page))
                try:
                    batch = fetch_url_items(page_url)
                except Exception as exc:
                    print(f"[WARN] Feed page {page} failed: {exc}", file=sys.stderr)
                    break
                pages_fetched += 1
                if not batch:
                    page = 1  # Reached end of feed; reset cursor for future new releases
                    break
                try_add(batch)
                page += 1
            state["next_page"] = page
        else:
            try:
                try_add(fetch_url_items(FEED_URL))
            except Exception as exc:
                print(f"[WARN] Could not load MOVIES_FEED_URL: {exc}", file=sys.stderr)

    # 2. Local authorized source files in sources/ (also respects MAX_NEW_PER_RUN=500)
    if len(added_this_run) < MAX_NEW_PER_RUN and len(existing_movies) + len(added_this_run) < MAX_MOVIES:
        try_add(load_local_sources())

    merged_movies = enforce_byte_cap(existing_movies + added_this_run, MAX_FILE_BYTES)

    os.makedirs(DOCS_DIR, exist_ok=True)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    movies_payload = {
        "updated_at": now_iso,
        "total_movies": len(merged_movies),
        "movies": merged_movies,
    }
    movies_bytes = json.dumps(movies_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(MOVIES_OUT, "wb") as f:
        f.write(movies_bytes)

    combined_list = merged_movies + existing_series
    combined_bytes = json.dumps(combined_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(combined_bytes) <= MAX_FILE_BYTES:
        with open(CATALOG_OUT, "wb") as f:
            f.write(combined_bytes)

    state["total_runs"] = int(state.get("total_runs", 0)) + 1
    state["last_run_at"] = now_iso
    state["last_added"] = len(added_this_run)
    state["total_movies"] = len(merged_movies)
    save_state(state)

    print(
        f"OK: added_new={len(added_this_run)}, skipped_dups={skipped_dups}, "
        f"total_movies={len(merged_movies)} ({len(movies_bytes)} bytes), "
        f"series_preserved={len(existing_series)}, next_page={state.get('next_page', 1)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())