import asyncio
import glob
import ipaddress
import json
import os
import re
import socket
import ssl
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import aiohttp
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
PURGE_CHECK_BATCH = int(os.environ.get("PURGE_CHECK_BATCH", "40"))
MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MB cap to prevent memory exhaustion


def is_safe_public_host(hostname: str) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home")
    ):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            ip = ipaddress.ip_address(addr)
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                return False
    except Exception:
        return False
    return True


def is_valid_http_url(u: str) -> bool:
    if not u or not isinstance(u, str):
        return False
    s = u.strip()
    try:
        parsed = urlparse(s)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname or not is_safe_public_host(parsed.hostname):
        return False
    return True


def is_tv_direct_compatible_host(u: str) -> bool:
    """
    Variant A filter: rejects strg*.mykadri.net storage hosts that fail on Smart TV / Android
    due to incomplete SSL chains or Referer restrictions without touching Cloudflare Worker limits.
    """
    try:
        host = (urlparse(u).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host.startswith("strg") and host.endswith(".mykadri.net"):
        return False
    return True


def is_valid_stream_url(u: str) -> bool:
    if not is_valid_http_url(u) or not is_tv_direct_compatible_host(u):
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


async def fetch_capped_text(
    session: aiohttp.ClientSession, url: str, headers: dict, max_bytes: int = MAX_MANIFEST_BYTES
):
    if not is_valid_http_url(url):
        return 0, ""
    try:
        async with session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status != 200:
                return resp.status, ""
            if not is_valid_http_url(str(resp.url)):
                return 403, ""
            chunks = []
            total = 0
            async for chunk in resp.content.iter_chunked(16384):
                total += len(chunk)
                if total > max_bytes:
                    return 413, ""
                chunks.append(chunk)
            raw = b"".join(chunks)
            return 200, raw.decode("utf-8", errors="replace")
    except (aiohttp.ClientSSLError, ssl.SSLError):
        return -1, ""
    except Exception:
        return 0, ""


async def is_real_full_stream(
    session: aiohttp.ClientSession, stream_url: str, min_seconds: int = MIN_DURATION_SEC
) -> bool:
    verdict = await inspect_stream_verdict(session, stream_url, min_seconds)
    return verdict == "valid"


async def inspect_stream_verdict(
    session: aiohttp.ClientSession, stream_url: str, min_seconds: int = MIN_DURATION_SEC
) -> str:
    """
    Returns:
      - 'valid': verified full-length stream with valid TLS certificate chain
      - 'decoy': verified 200 OK short/decoy stream OR invalid/incomplete SSL certificate chain
      - 'unknown': transient timeout, 429/503, or network error (never purge existing items on 'unknown')
    """
    if not is_valid_stream_url(stream_url):
        return "decoy"
    low = stream_url.lower()
    req_headers = {
        "User-Agent": HEADERS["User-Agent"],
        "Referer": f"{BASE_URL}/",
        "Origin": BASE_URL,
    }
    if ".mp4" in low and ".m3u8" not in low:
        try:
            async with session.head(stream_url, headers=req_headers, allow_redirects=True) as resp:
                if resp.status in (200, 206):
                    final_u = str(resp.url)
                    if not is_valid_http_url(final_u) or not is_tv_direct_compatible_host(final_u):
                        return "decoy"
                    cl = int(resp.headers.get("Content-Length") or "0")
                    if cl > 0 and cl < 5 * 1024 * 1024:
                        return "decoy"
                    return "valid"
                if resp.status in (404, 410):
                    return "decoy"
                return "unknown"
        except (aiohttp.ClientSSLError, ssl.SSLError):
            return "decoy"
        except Exception:
            return "unknown"

    status, body = await fetch_capped_text(session, stream_url, req_headers, MAX_MANIFEST_BYTES)
    if status == -1:
        return "decoy"
    if status != 200:
        return "unknown"
    if "#EXTM3U" not in body:
        return "decoy"
    if "peach" in body.lower() or "big_buck_bunny" in body.lower():
        return "decoy"

    if "#EXT-X-STREAM-INF" in body:
        variants = [
            ln.strip()
            for ln in body.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if not variants:
            return "decoy"
        sub_url = urljoin(stream_url, variants[0])
        sub_status, sub_body = await fetch_capped_text(
            session, sub_url, req_headers, MAX_MANIFEST_BYTES
        )
        if sub_status == -1:
            return "decoy"
        if sub_status != 200:
            return "unknown"
        if "#EXTM3U" not in sub_body:
            return "decoy"
        if "peach" in sub_body.lower() or "big_buck_bunny" in sub_body.lower():
            return "decoy"
        dur = parse_m3u8_duration_seconds(sub_body)
        return "valid" if dur >= min_seconds else "decoy"

    dur = parse_m3u8_duration_seconds(body)
    return "valid" if dur >= min_seconds else "decoy"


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
        "purge_cursor": 0,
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


async def purge_legacy_decoy_movies(
    session: aiohttp.ClientSession, movies: list, state: dict, batch_size: int = PURGE_CHECK_BATCH
):
    """
    Incrementally audits existing movies in chunks so old 32-second Peach decoy clips
    or TV-incompatible strg*.mykadri.net streams already stored in movies_p*.json
    are purged when confirmed incompatible or short.
    Transient timeouts or 429/503 responses return 'unknown' and leave items intact.
    """
    if not movies or batch_size <= 0:
        return movies, 0

    total = len(movies)
    cursor = int(state.get("purge_cursor") or 0)
    if cursor < 0 or cursor >= total:
        cursor = 0

    end_idx = min(total, cursor + batch_size)
    indices_to_check = list(range(cursor, end_idx))

    sem = asyncio.Semaphore(8)

    async def verify_idx(idx: int):
        async with sem:
            u = (movies[idx].get("stream_url") or "").strip()
            verdict = await inspect_stream_verdict(session, u, MIN_DURATION_SEC)
            return idx, verdict

    results = await asyncio.gather(*(verify_idx(i) for i in indices_to_check))
    bad_indices = {idx for idx, verdict in results if verdict == "decoy"}

    if bad_indices:
        cleaned = [m for i, m in enumerate(movies) if i not in bad_indices]
    else:
        cleaned = movies

    removed_count = len(bad_indices)
    next_cursor = end_idx - removed_count
    state["purge_cursor"] = next_cursor if next_cursor < len(cleaned) else 0
    return cleaned, removed_count


async def get_paged_links_with_progress(
    session: aiohttp.ClientSession, cat_url: str, start_page: int, num_pages: int
):
    """
    Fetches category pages asynchronously and returns [(page_num, post_url), ...]
    so pagination cursor advances only through pages actually consumed.
    """
    collected = []
    seen = set()
    for offset in range(num_pages):
        page_num = start_page + offset
        target = cat_url if page_num <= 1 else urljoin(cat_url.rstrip("/") + "/", f"page/{page_num}/")
        status, html = await fetch_capped_text(session, target, HEADERS, MAX_MANIFEST_BYTES)
        if status != 200 or not html:
            break
        soup = BeautifulSoup(html, "html.parser")
        found_on_page = 0
        for a in soup.select("article.poster-card a.card-media-link"):
            href = a.get("href")
            if href and href not in seen and is_valid_http_url(href):
                seen.add(href)
                collected.append((page_num, href))
                found_on_page += 1
        if found_on_page == 0:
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
    [{"label": "ქართული", "sources": [{"label": "720p", "type": "hls", "file": "https://.../playlist.m3u8"}]}]
    Prioritizes Georgian audio and highest resolution (1080p > 720p > 480p).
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


async def pick_best_movie_stream(session: aiohttp.ClientSession, streams: list) -> str:
    if not streams:
        return ""

    def score(u: str) -> int:
        low = u.lower()
        s = 0
        if "justfile.store" in low or "mykadricdn.store" in low:
            s += 60
        elif "cdn" in low:
            s += 45
        if "playlist.m3u8" in low or "master.m3u8" in low:
            s += 30
        elif ".m3u8" in low:
            s += 20
        elif ".mp4" in low:
            s += 10
        if "video.m3u8" in low:
            s -= 5
        return s

    filtered_streams = [u for u in dict.fromkeys(streams) if is_tv_direct_compatible_host(u)]
    ordered = sorted(
        enumerate(filtered_streams),
        key=lambda idx_u: (score(idx_u[1]), -idx_u[0]),
        reverse=True,
    )
    for _, cand in ordered:
        if await is_real_full_stream(session, cand, MIN_DURATION_SEC):
            return cand
    return ""


async def scrape_post(
    context,
    session: aiohttp.ClientSession,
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
            stream_u = await pick_best_movie_stream(session, captured_streams)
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
                            first_u = await pick_best_movie_stream(session, captured_streams)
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
                                cand_u = await pick_best_movie_stream(session, new_slice)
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
            valid_first = await pick_best_movie_stream(session, captured_streams)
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

    start_page_movies = max(1, int(state.get("next_page_movies") or 1))
    start_page_anime = max(1, int(state.get("next_page_anime") or 1))

    new_movies_added = 0
    new_anime_added = 0
    new_series_added = 0
    skipped_duplicates = 0
    no_stream_movies = 0
    no_stream_anime = 0
    purged_legacy = 0

    timeout_cfg = aiohttp.ClientTimeout(total=12, connect=6)
    connector = aiohttp.TCPConnector(limit=16)

    async with aiohttp.ClientSession(timeout=timeout_cfg, connector=connector) as session:
        # 0. Incrementally purge any old 32-second decoy entries already saved in shards
        movies, purged_legacy = await purge_legacy_decoy_movies(
            session, movies, state, PURGE_CHECK_BATCH
        )
        seen_movies = {movie_key(m) for m in movies}
        seen_series = {series_key(s) for s in series}

        movie_candidates = await get_paged_links_with_progress(
            session, MOVIES_CAT_URL, start_page_movies, MAX_PAGES_PER_CAT
        )
        anime_candidates = await get_paged_links_with_progress(
            session, ANIME_CAT_URL, start_page_anime, MAX_PAGES_PER_CAT
        )

        series_candidates = []
        for _, cat_url in SERIES_CATEGORIES.items():
            s_links = await get_paged_links_with_progress(session, cat_url, 1, 2)
            series_candidates.extend([href for _, href in s_links])

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(user_agent=HEADERS["User-Agent"])

            # 1. Process ფილმები first and track exact consumed pages
            last_movie_page_touched = start_page_movies
            movies_exhausted_all_candidates = True
            for page_num, link in movie_candidates:
                if new_movies_added >= MAX_NEW_MOVIES_PER_RUN or len(movies) >= MAX_MOVIES:
                    movies_exhausted_all_candidates = False
                    break
                last_movie_page_touched = page_num
                item = await scrape_post(
                    context,
                    session,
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
                            movies[idx_ex] = item
                            break
                    skipped_duplicates += 1
                    continue
                if mk:
                    seen_movies.add(mk)
                    movies.append(item)
                    new_movies_added += 1

            # 2. Process ანიმეები separately and track exact consumed pages
            last_anime_page_touched = start_page_anime
            anime_exhausted_all_candidates = True
            for page_num, link in anime_candidates:
                if new_anime_added >= MAX_NEW_ANIME_PER_RUN or len(movies) >= MAX_MOVIES:
                    anime_exhausted_all_candidates = False
                    break
                last_anime_page_touched = page_num
                item = await scrape_post(
                    context,
                    session,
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

            # 3. Process TV series into catalog.json
            for link in series_candidates:
                if new_series_added >= MAX_SERIES_PER_RUN:
                    break
                item = await scrape_post(
                    context,
                    session,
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

    if not movie_candidates:
        state["next_page_movies"] = 1
    elif movies_exhausted_all_candidates:
        state["next_page_movies"] = last_movie_page_touched + 1
    else:
        state["next_page_movies"] = last_movie_page_touched

    if not anime_candidates:
        state["next_page_anime"] = 1
    elif anime_exhausted_all_candidates:
        state["next_page_anime"] = last_anime_page_touched + 1
    else:
        state["next_page_anime"] = last_anime_page_touched

    state.pop("next_page", None)

    total_movies, total_shards = write_shards_and_index(movies, series, state, "docs")
    print(
        f"SUMMARY | Purged legacy decoys: -{purged_legacy} (purge_cursor={state['purge_cursor']}) | "
        f"New movies (ფილმები): +{new_movies_added} (no_stream={no_stream_movies}, next_p={state['next_page_movies']}) | "
        f"New anime (ანიმეები): +{new_anime_added} (no_stream={no_stream_anime}, next_p={state['next_page_anime']}) | "
        f"New series: +{new_series_added} | Skipped duplicates: {skipped_duplicates} | "
        f"Total items in shards: {total_movies} | Total shards: {total_shards}"
    )


if __name__ == "__main__":
    asyncio.run(main())
