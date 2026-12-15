import asyncio
import glob
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

BASE_URL = "https://mykadri.ai"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7",
}

MOVIES_CAT_URL = f"{BASE_URL}/filmebiqartulad/"
ANIME_CAT_URL = f"{BASE_URL}/anime/"

SERIES_CATEGORIES = {
    "სერიალები": f"{BASE_URL}/serialebi_qartulad/",
    "თურქული სერიალები": f"{BASE_URL}/turquli-serialebi-qartulad/",
}

CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "1000"))
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "250"))
MAX_NEW_MOVIES_PER_RUN = int(
    os.environ.get("MAX_NEW_MOVIES_PER_RUN", str(max(1, int(MAX_NEW_PER_RUN * 0.75))))
)
MAX_NEW_ANIME_PER_RUN = int(
    os.environ.get("MAX_NEW_ANIME_PER_RUN", str(max(1, MAX_NEW_PER_RUN - MAX_NEW_MOVIES_PER_RUN)))
)
MAX_MOVIES = int(os.environ.get("MAX_MOVIES", "20000"))
MAX_PAGES_PER_CAT = int(os.environ.get("MAX_PAGES_PER_CAT", "5"))
MAX_SERIES_PER_RUN = int(os.environ.get("MAX_SERIES_PER_RUN", "15"))
MAX_EPISODES_PER_SEASON = int(os.environ.get("MAX_EPISODES_PER_SEASON", "20"))
MIN_DURATION_SEC = int(os.environ.get("MIN_DURATION_SEC", "120"))


def is_valid_http_url(u: str) -> bool:
    if not u or not isinstance(u, str):
        return False
    s = u.strip()
    return s.startswith("http://") or s.startswith("https://")


def is_valid_stream_url(u: str) -> bool:
    if not is_valid_http_url(u):
        return False
    low = u.lower()
    if any(
        bad in low
        for bad in (
            "preroll",
            "cashout",
            "free cashouts",
            "statline",
            "/ads/",
            "doubleclick",
            "peach",
            "big_buck_bunny",
        )
    ):
        return False
    return (".m3u8" in low) or (".mp4" in low)


def parse_m3u8_duration_seconds(m3u8_text: str) -> float:
    total = 0.0
    for line in m3u8_text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            val_part = line[8:].split(",", 1)[0].strip()
            try:
                total += float(val_part)
            except ValueError:
                pass
    return total


def is_real_full_stream(stream_url: str, min_seconds: int = MIN_DURATION_SEC) -> bool:
    if not is_valid_stream_url(stream_url):
        return False
    low = stream_url.lower()
    if ".mp4" in low and ".m3u8" not in low:
        return True
    try:
        req_headers = {
            "User-Agent": HEADERS["User-Agent"],
            "Referer": f"{BASE_URL}/",
            "Origin": BASE_URL,
        }
        r = requests.get(stream_url, headers=req_headers, timeout=12)
        if r.status_code != 200:
            return False
        body = r.text or ""
        if "#EXTM3U" not in body:
            return False
        if "peach" in body.lower() or "big_buck_bunny" in body.lower():
            return False
        if "#EXT-X-STREAM-INF" in body:
            variants = [
                ln.strip()
                for ln in body.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            if not variants:
                return False
            sub_url = urljoin(stream_url, variants[0])
            r2 = requests.get(sub_url, headers=req_headers, timeout=12)
            if r2.status_code != 200:
                return False
            sub_body = r2.text or ""
            if "peach" in sub_body.lower() or "big_buck_bunny" in sub_body.lower():
                return False
            dur = parse_m3u8_duration_seconds(sub_body)
            return dur >= min_seconds
        dur = parse_m3u8_duration_seconds(body)
        return dur >= min_seconds
    except Exception:
        return False


def cap_description(text: str, limit: int = 320) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def clean_poster_url(soup: BeautifulSoup, raw_img: str) -> str:
    for pic in soup.select("picture"):
        for src in pic.select("source"):
            srcset = src.get("srcset") or ""
            for part in srcset.split(","):
                cand = part.strip().split(" ")[0]
                if "image.tmdb.org/t/p/" in cand:
                    return re.sub(r"/t/p/w\d+/", "/t/p/w500/", cand)
        img_tag = pic.select_one("img")
        if img_tag:
            s = img_tag.get("data-src") or img_tag.get("src") or ""
            if "image.tmdb.org/t/p/" in s:
                return re.sub(r"/t/p/w\d+/", "/t/p/w500/", s)

    img = (raw_img or "").strip()
    if not img:
        return ""
    if "image.tmdb.org/t/p/" in img:
        img = re.sub(r"/t/p/w\d+/", "/t/p/w500/", img)
    elif "img.mykadri.click" in img:
        img = img.replace("/w500/", "/medium/")
    return img


def movie_key(item: dict) -> str:
    t = (item.get("title_ka") or item.get("title_en") or "").strip().lower()
    y = str(item.get("year") or "").strip()
    return f"{t}|{y}"


def series_key(item: dict) -> str:
    return (item.get("title_ka") or item.get("title_en") or "").strip().lower()


def load_existing_data(docs_dir: str = "docs"):
    movies_by_key = {}
    series_by_key = {}

    shard_paths = sorted(
        glob.glob(os.path.join(docs_dir, "movies_p*.json")),
        key=lambda p: int(re.search(r"movies_p(\d+)\.json$", p).group(1))
        if re.search(r"movies_p(\d+)\.json$", p)
        else 999999,
    )
    for sp in shard_paths:
        try:
            with open(sp, "r", encoding="utf-8") as f:
                data = json.load(f)
            for m in data.get("movies", []):
                k = movie_key(m)
                if k and k != "|":
                    if not m.get("category"):
                        m["category"] = "movies"
                    movies_by_key[k] = m
        except Exception:
            pass

    catalog_path = os.path.join(docs_dir, "catalog.json")
    if os.path.exists(catalog_path):
        try:
            with open(catalog_path, "r", encoding="utf-8") as f:
                cat_data = json.load(f)
            if isinstance(cat_data, list):
                for entry in cat_data:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("type") == "series" or entry.get("seasons"):
                        sk = series_key(entry)
                        if sk:
                            series_by_key[sk] = entry
                    elif entry.get("type") == "movie":
                        mk = movie_key(entry)
                        if mk and mk != "|" and mk not in movies_by_key:
                            if not entry.get("category"):
                                entry["category"] = "movies"
                            movies_by_key[mk] = entry
            elif isinstance(cat_data, dict):
                for s in cat_data.get("series", []):
                    if isinstance(s, dict):
                        sk = series_key(s)
                        if sk:
                            series_by_key[sk] = s
                for m in cat_data.get("movies", []):
                    if isinstance(m, dict):
                        mk = movie_key(m)
                        if mk and mk != "|" and mk not in movies_by_key:
                            if not m.get("category"):
                                m["category"] = "movies"
                            movies_by_key[mk] = m
        except Exception:
            pass

    state_path = os.path.join(docs_dir, "movies_state.json")
    state = {
        "next_page_movies": 1,
        "next_page_anime": 1,
        "last_run_at": None,
        "total_movies": len(movies_by_key),
        "total_series": len(series_by_key),
    }
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                if "next_page_movies" not in loaded and "next_page" in loaded:
                    loaded["next_page_movies"] = int(loaded.get("next_page") or 1)
                state.update(loaded)
        except Exception:
            pass

    return list(movies_by_key.values()), list(series_by_key.values()), state


def get_paged_links(cat_url: str, start_page: int, num_pages: int):
    collected = []
    seen = set()
    for offset in range(num_pages):
        page_num = start_page + offset
        target = cat_url if page_num <= 1 else urljoin(cat_url.rstrip("/") + "/", f"page/{page_num}/")
        try:
            r = requests.get(target, headers=HEADERS, timeout=15)
            if r.status_code != 200:
                break
            soup = BeautifulSoup(r.text, "html.parser")
            found_on_page = 0
            for a in soup.select("article.poster-card a.card-media-link"):
                href = a.get("href")
                if href and href not in seen:
                    seen.add(href)
                    collected.append(href)
                    found_on_page += 1
            if found_on_page == 0:
                break
        except Exception:
            break
    return collected


def parse_metadata(html: str, post_url: str, default_category: str = "movies") -> dict:
    soup = BeautifulSoup(html, "html.parser")
    meta = {
        "type": "movie",
        "title_ka": "",
        "title_en": "",
        "year": "",
        "genre": "",
        "description": "",
        "poster": "",
        "quality": "HD",
        "stream_url": "",
        "category": default_category,
        "source_url": post_url,
    }
    raw_img = ""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            nodes = data.get("@graph", []) if isinstance(data, dict) else []
            for node in nodes:
                if isinstance(node, dict) and node.get("@type") in ("Movie", "TVSeries"):
                    meta["type"] = "series" if node.get("@type") == "TVSeries" else "movie"
                    meta["title_ka"] = (node.get("name") or "").strip()
                    meta["title_en"] = (node.get("alternateName") or "").strip()
                    meta["description"] = cap_description(node.get("description") or "", 320)
                    meta["year"] = str(node.get("dateCreated") or "")[:4]
                    genre_val = node.get("genre") or ""
                    if isinstance(genre_val, list):
                        meta["genre"] = ", ".join(str(g).strip() for g in genre_val if str(g).strip())
                    else:
                        meta["genre"] = str(genre_val).strip()
                    raw_img = node.get("image") or ""
        except Exception:
            pass

    if not meta["title_ka"]:
        h1 = soup.select_one("h1")
        if h1:
            meta["title_ka"] = h1.get_text(strip=True)

    meta["poster"] = clean_poster_url(soup, raw_img)
    q_el = soup.select_one("span.fullstory-quality")
    if q_el and q_el.get_text(strip=True):
        meta["quality"] = q_el.get_text(strip=True)
    return meta


def parse_episode_php_json(body_text: str) -> list:
    """
    Parse structured JSON from episode.php:
    e.g. [{"label": "ქართული", "sources": [{"label": "720p", "type": "hls", "file": "https://.../playlist.m3u8"}]}]
    Returns ranked list of stream URLs prioritizing Georgian audio and highest resolution (1080p > 720p > 480p).
    """
    scored_urls = []
    try:
        data = json.loads(body_text)
    except Exception:
        return []

    tracks = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    for track in tracks:
        if not isinstance(track, dict):
            continue
        track_label = str(track.get("label") or track.get("title") or "").lower()
        lang_bonus = 100 if ("ქარ" in track_label or "geo" in track_label) else 0

        sources = track.get("sources")
        if isinstance(sources, list):
            for src in sources:
                if not isinstance(src, dict):
                    continue
                file_u = (src.get("file") or src.get("url") or src.get("src") or "").replace("\\/", "/").strip()
                if not is_valid_stream_url(file_u):
                    continue
                q_label = str(src.get("label") or "").lower()
                q_bonus = 0
                if "1080" in q_label or "fhd" in q_label:
                    q_bonus = 40
                elif "720" in q_label or "hd" in q_label:
                    q_bonus = 30
                elif "480" in q_label:
                    q_bonus = 20
                scored_urls.append((lang_bonus + q_bonus, file_u))

        direct_file = (track.get("file") or track.get("url") or track.get("src") or "").replace("\\/", "/").strip()
        if is_valid_stream_url(direct_file):
            scored_urls.append((lang_bonus + 10, direct_file))

    scored_urls.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    for _, u in scored_urls:
        if u not in out:
            out.append(u)
    return out


def extract_streams_from_text(text: str) -> list:
    if not text:
        return []
    found = parse_episode_php_json(text)
    cleaned = text.replace("\\/", "/")
    patterns = [
        r'https?://[^\s"\'<>\\]+(?:master|playlist|index)\.m3u8[^\s"\'<>\\]*',
        r'https?://[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*',
        r'https?://[^\s"\'<>\\]+\.mp4[^\s"\'<>\\]*',
    ]
    for pat in patterns:
        for m in re.findall(pat, cleaned):
            clean_m = m.rstrip("\\").strip()
            if is_valid_stream_url(clean_m) and clean_m not in found:
                found.append(clean_m)
    return found


def pick_best_movie_stream(streams: list) -> str:
    if not streams:
        return ""

    def score(u: str) -> int:
        low = u.lower()
        s = 0
        if "strg" in low or "mykadri.net" in low or "justfile.store" in low or "mykadricdn.store" in low:
            s += 50
        if "playlist.m3u8" in low or "master.m3u8" in low:
            s += 30
        elif ".m3u8" in low:
            s += 20
        elif ".mp4" in low:
            s += 10
        if "video.m3u8" in low:
            s -= 5
        return s

    unique_candidates = list(dict.fromkeys(streams))
    # Preserve episode.php language/quality priority while boosting known storage hosts
    ordered = sorted(
        enumerate(unique_candidates),
        key=lambda idx_u: (score(idx_u[1]), -idx_u[0]),
        reverse=True,
    )
    for _, cand in ordered:
        if is_real_full_stream(cand, MIN_DURATION_SEC):
            return cand
    return ""


async def scrape_post(
    context,
    post_url: str,
    max_episodes_per_season: int = 20,
    item_category: str = "movies",
    force_movie: bool = False,
):
    page = await context.new_page()
    captured_streams = []
    debug_notes = []

    def add_stream(u: str):
        if is_valid_stream_url(u) and u not in captured_streams:
            captured_streams.append(u)

    async def route_handler(route):
        url = route.request.url
        if (
            "preroll" in url
            or "statline" in url
            or "doubleclick" in url
            or route.request.resource_type in ("image", "stylesheet", "font")
        ):
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", route_handler)

    def on_request(req):
        if ".m3u8" in req.url or ".mp4" in req.url:
            add_stream(req.url)

    async def on_response(res):
        r_url = res.url
        if ".m3u8" in r_url or ".mp4" in r_url:
            add_stream(r_url)
        if any(ep in r_url for ep in ("episode.php", "jwp-fields", "/api/", "player", "playlist")):
            try:
                ct = (res.headers.get("content-type") or "").lower()
                if (
                    any(k in ct for k in ("json", "text", "javascript", "mpegurl", "html"))
                    or "episode.php" in r_url
                ):
                    body = await res.text()
                    for s in extract_streams_from_text(body):
                        add_stream(s)
            except Exception:
                pass

    page.on("request", on_request)
    page.on("response", on_response)

    try:
        await page.goto(post_url, wait_until="networkidle", timeout=30000)
        html = await page.content()
        meta = parse_metadata(html, post_url, default_category=item_category)
        if force_movie:
            meta["type"] = "movie"

        for s in extract_streams_from_text(html):
            add_stream(s)

        for _ in range(10):
            if captured_streams:
                break
            await asyncio.sleep(0.4)

        if not captured_streams:
            try:
                clicked_info = await page.evaluate("""() => {
                    const selectors = [
                        '.jw-icon-display',
                        '.jw-display-icon-container',
                        '[id^="jf-container-"]',
                        '.player-tabs button',
                        '.player-tabs li',
                        '[data-player]',
                        'button.play',
                        '.play-btn'
                    ];
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el) {
                            el.click();
                            return sel;
                        }
                    }
                    return null;
                }""")
                if clicked_info:
                    debug_notes.append(f"clicked:{clicked_info}")
                    for _ in range(12):
                        if captured_streams:
                            break
                        await asyncio.sleep(0.4)
            except Exception:
                pass

        if not captured_streams:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                try:
                    f_url = frame.url or ""
                    for s in extract_streams_from_text(f_url):
                        add_stream(s)
                    f_html = await frame.content()
                    for s in extract_streams_from_text(f_html):
                        add_stream(s)
                except Exception:
                    pass

        if not captured_streams:
            has_jf = bool(re.search(r'id=["\']jf-container-', html))
            has_lazy = "_lazyMovie" in html or "_lazyEpisode" in html
            iframe_srcs = [f.url for f in page.frames if f != page.main_frame and f.url][:2]
            print(
                f"  [NO_STREAM:{item_category}] {post_url} | title='{meta['title_ka']}' | "
                f"jf={has_jf} lazy={has_lazy} iframes={iframe_srcs} notes={debug_notes}"
            )
            return None

        if meta["type"] == "movie":
            stream_u = pick_best_movie_stream(captured_streams)
            if not stream_u or not (meta["title_ka"] or meta["title_en"]):
                print(
                    f"  [REJECT_SHORT_OR_DECOY:{item_category}] {meta['title_ka']} | candidates={len(captured_streams)}"
                )
                return None
            print(f"  [OK:{item_category}] {meta['title_ka']} ({meta['year']}) -> {stream_u[:80]}")
            return {
                "type": "movie",
                "title_ka": meta["title_ka"] or meta["title_en"],
                "title_en": meta["title_en"],
                "year": meta["year"],
                "genre": meta["genre"],
                "description": cap_description(meta["description"], 320),
                "poster": meta["poster"],
                "quality": meta["quality"],
                "stream_url": stream_u,
                "category": item_category,
            }

        playlist_match = re.search(r"playlist\s*:\s*(\{.*?\})\s*\};", html, re.DOTALL)
        seasons_out = {}
        if playlist_match:
            try:
                playlist_data = json.loads(playlist_match.group(1))
                season_keys = list(playlist_data.keys())
                for s_idx, season_num in enumerate(season_keys):
                    episodes = playlist_data.get(season_num) or []
                    ep_list = []
                    for idx, ep in enumerate(episodes[:max_episodes_per_season]):
                        ep_title = ep.get("title") or f"სერია {idx + 1}"
                        if s_idx == 0 and idx == 0:
                            first_u = pick_best_movie_stream(captured_streams)
                            if first_u:
                                ep_list.append({
                                    "episode": idx + 1,
                                    "title": ep_title,
                                    "stream_url": first_u,
                                })
                            continue
                        prev_len = len(captured_streams)
                        clicked = await page.evaluate(f"""() => {{
                            const items = Array.from(document.querySelectorAll('.jw-playlist-item, [data-episode], li, button'));
                            const el = items.find(i => i.textContent && i.textContent.trim() === {json.dumps(ep_title)});
                            if (el) {{ el.click(); return true; }}
                            return false;
                        }}""")
                        if clicked:
                            for _ in range(10):
                                if len(captured_streams) > prev_len:
                                    break
                                await asyncio.sleep(0.3)
                            if len(captured_streams) > prev_len:
                                new_slice = captured_streams[prev_len:]
                                cand_u = pick_best_movie_stream(new_slice)
                                if cand_u:
                                    ep_list.append({
                                        "episode": idx + 1,
                                        "title": ep_title,
                                        "stream_url": cand_u,
                                    })
                    if ep_list:
                        seasons_out[str(season_num)] = ep_list
            except Exception:
                pass

        if not seasons_out:
            valid_first = pick_best_movie_stream(captured_streams)
            if valid_first:
                seasons_out["1"] = [{"episode": 1, "title": "სერია 1", "stream_url": valid_first}]

        if not seasons_out or not (meta["title_ka"] or meta["title_en"]):
            return None

        return {
            "type": "series",
            "title_ka": meta["title_ka"] or meta["title_en"],
            "title_en": meta["title_en"],
            "year": meta["year"],
            "genre": meta["genre"],
            "description": cap_description(meta["description"], 320),
            "poster": meta["poster"],
            "quality": meta["quality"],
            "category": "series",
            "seasons": seasons_out,
        }
    except Exception as e:
        print(f"  [ERR:{item_category}] {post_url} -> {e}")
        return None
    finally:
        await page.close()


def write_shards_and_index(movies: list, series: list, state: dict, docs_dir: str = "docs"):
    os.makedirs(docs_dir, exist_ok=True)

    valid_movies = [
        {
            "type": "movie",
            "title_ka": (m.get("title_ka") or m.get("title_en") or "").strip(),
            "title_en": (m.get("title_en") or "").strip(),
            "year": str(m.get("year") or "").strip(),
            "genre": (m.get("genre") or "").strip(),
            "description": cap_description(m.get("description") or "", 320),
            "poster": (m.get("poster") or "").strip(),
            "quality": (m.get("quality") or "HD").strip(),
            "stream_url": (m.get("stream_url") or "").strip(),
            "category": (m.get("category") or "movies").strip(),
        }
        for m in movies[:MAX_MOVIES]
        if is_valid_http_url(m.get("stream_url") or "")
        and ((m.get("title_ka") or "").strip() or (m.get("title_en") or "").strip())
    ]

    chunks_meta = []
    genre_set = set()
    total_chunks = max(1, (len(valid_movies) + CHUNK_SIZE - 1) // CHUNK_SIZE) if valid_movies else 0

    for c_idx in range(total_chunks):
        start_i = c_idx * CHUNK_SIZE
        end_i = start_i + CHUNK_SIZE
        shard_items = valid_movies[start_i:end_i]
        shard_name = f"movies_p{c_idx + 1}.json"
        shard_path = os.path.join(docs_dir, shard_name)
        payload = {
            "page": c_idx + 1,
            "count": len(shard_items),
            "movies": shard_items,
        }
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with open(shard_path, "wb") as f:
            f.write(raw_bytes)
        chunks_meta.append({
            "file": shard_name,
            "count": len(shard_items),
            "bytes": len(raw_bytes),
        })
        for item in shard_items:
            for g in (item.get("genre") or "").split(","):
                gt = g.strip()
                if gt:
                    genre_set.add(gt)

    for existing_shard in glob.glob(os.path.join(docs_dir, "movies_p*.json")):
        bname = os.path.basename(existing_shard)
        if not any(cm["file"] == bname for cm in chunks_meta):
            try:
                os.remove(existing_shard)
            except Exception:
                pass

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_payload = {
        "updated_at": now_iso,
        "total_movies": len(valid_movies),
        "chunk_size": CHUNK_SIZE,
        "total_chunks": len(chunks_meta),
        "genres": sorted(genre_set),
        "chunks": chunks_meta,
    }
    with open(os.path.join(docs_dir, "movies_index.json"), "w", encoding="utf-8") as f:
        json.dump(index_payload, f, ensure_ascii=False, separators=(",", ":"))

    with open(os.path.join(docs_dir, "catalog.json"), "w", encoding="utf-8") as f:
        json.dump(series, f, ensure_ascii=False, indent=2)

    state["last_run_at"] = now_iso
    state["total_movies"] = len(valid_movies)
    state["total_series"] = len(series)
    with open(os.path.join(docs_dir, "movies_state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

    return len(valid_movies), len(chunks_meta)


async def main():
    movies, series, state = load_existing_data("docs")
    seen_movies = {movie_key(m) for m in movies}
    seen_series = {series_key(s) for s in series}

    start_page_movies = max(1, int(state.get("next_page_movies") or 1))
    start_page_anime = max(1, int(state.get("next_page_anime") or 1))

    movie_candidates = get_paged_links(MOVIES_CAT_URL, start_page_movies, MAX_PAGES_PER_CAT)
    anime_candidates = get_paged_links(ANIME_CAT_URL, start_page_anime, MAX_PAGES_PER_CAT)

    series_candidates = []
    for _, cat_url in SERIES_CATEGORIES.items():
        series_candidates.extend(get_paged_links(cat_url, 1, 2))

    new_movies_added = 0
    new_anime_added = 0
    new_series_added = 0
    skipped_duplicates = 0
    no_stream_movies = 0
    no_stream_anime = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(user_agent=HEADERS["User-Agent"])

        for link in movie_candidates:
            if new_movies_added >= MAX_NEW_MOVIES_PER_RUN or len(movies) >= MAX_MOVIES:
                break
            item = await scrape_post(
                context,
                link,
                MAX_EPISODES_PER_SEASON,
                item_category="movies",
                force_movie=True,
            )
            if not item:
                no_stream_movies += 1
                continue
            mk = movie_key(item)
            if mk and mk in seen_movies:
                for idx_ex, ex_m in enumerate(movies):
                    if movie_key(ex_m) == mk:
                        old_u = (ex_m.get("stream_url") or "").lower()
                        if (not old_u) or ("master.m3u8" not in old_u and "playlist.m3u8" not in old_u and ".mp4" not in old_u):
                            movies[idx_ex] = item
                        break
                skipped_duplicates += 1
                continue
            if mk:
                seen_movies.add(mk)
                movies.append(item)
                new_movies_added += 1

        for link in anime_candidates:
            if new_anime_added >= MAX_NEW_ANIME_PER_RUN or len(movies) >= MAX_MOVIES:
                break
            item = await scrape_post(
                context,
                link,
                MAX_EPISODES_PER_SEASON,
                item_category="anime",
                force_movie=True,
            )
            if not item:
                no_stream_anime += 1
                continue
            mk = movie_key(item)
            if mk and mk in seen_movies:
                skipped_duplicates += 1
                continue
            if mk:
                seen_movies.add(mk)
                movies.append(item)
                new_anime_added += 1

        for link in series_candidates:
            if new_series_added >= MAX_SERIES_PER_RUN:
                break
            item = await scrape_post(
                context,
                link,
                MAX_EPISODES_PER_SEASON,
                item_category="series",
                force_movie=False,
            )
            if item and item.get("type") == "series":
                sk = series_key(item)
                if sk and sk in seen_series:
                    skipped_duplicates += 1
                    continue
                if sk:
                    seen_series.add(sk)
                    series.append(item)
                    new_series_added += 1

        await browser.close()

    state["next_page_movies"] = start_page_movies + MAX_PAGES_PER_CAT if movie_candidates else 1
    state["next_page_anime"] = start_page_anime + MAX_PAGES_PER_CAT if anime_candidates else 1
    state.pop("next_page", None)

    total_movies, total_shards = write_shards_and_index(movies, series, state, "docs")
    print(
        f"SUMMARY | New movies (ფილმები): +{new_movies_added} (no_stream={no_stream_movies}, next_p={state['next_page_movies']}) | "
        f"New anime (ანიმეები): +{new_anime_added} (no_stream={no_stream_anime}, next_p={state['next_page_anime']}) | "
        f"New series: +{new_series_added} | Skipped duplicates: {skipped_duplicates} | "
        f"Total items in shards: {total_movies} | Total shards: {total_shards}"
    )


if __name__ == "__main__":
    asyncio.run(main())
