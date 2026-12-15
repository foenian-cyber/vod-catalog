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

MOVIE_CATEGORIES = {
    "ფილმები": f"{BASE_URL}/filmebiqartulad/",
    "ანიმეები": f"{BASE_URL}/anime/",
}

SERIES_CATEGORIES = {
    "სერიალები": f"{BASE_URL}/serialebi_qartulad/",
    "თურქული სერიალები": f"{BASE_URL}/turquli-serialebi-qartulad/",
}

CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "1000"))
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "250"))
MAX_MOVIES = int(os.environ.get("MAX_MOVIES", "20000"))
MAX_PAGES_PER_CAT = int(os.environ.get("MAX_PAGES_PER_CAT", "5"))
MAX_SERIES_PER_RUN = int(os.environ.get("MAX_SERIES_PER_RUN", "15"))
MAX_EPISODES_PER_SEASON = int(os.environ.get("MAX_EPISODES_PER_SEASON", "20"))


def is_valid_http_url(u: str) -> bool:
    if not u or not isinstance(u, str):
        return False
    s = u.strip()
    return s.startswith("http://") or s.startswith("https://")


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
                            movies_by_key[mk] = m
        except Exception:
            pass

    state_path = os.path.join(docs_dir, "movies_state.json")
    state = {
        "next_page": 1,
        "last_run_at": None,
        "total_movies": len(movies_by_key),
        "total_series": len(series_by_key),
    }
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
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


def parse_metadata(html: str, post_url: str) -> dict:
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
        "category": "movies",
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

    meta["poster"] = clean_poster_url(soup, raw_img)
    q_el = soup.select_one("span.fullstory-quality")
    if q_el and q_el.get_text(strip=True):
        meta["quality"] = q_el.get_text(strip=True)
    return meta


async def scrape_post(context, post_url: str, max_episodes_per_season: int = 20):
    page = await context.new_page()
    captured_m3u8 = []

    async def route_handler(route):
        url = route.request.url
        if (
            "preroll" in url
            or "statline" in url
            or route.request.resource_type in ("image", "stylesheet", "font")
        ):
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", route_handler)

    async def on_response(res):
        if "episode.php" in res.url:
            try:
                body = await res.text()
                matches = re.findall(r'https?://[^\s"\'\\]+master\.m3u8[^\s"\'\\]*', body)
                for m in matches:
                    clean_u = m.replace("\\/", "/")
                    if is_valid_http_url(clean_u) and clean_u not in captured_m3u8:
                        captured_m3u8.append(clean_u)
            except Exception:
                pass

    page.on("response", on_response)

    try:
        await page.goto(post_url, wait_until="domcontentloaded", timeout=25000)
        html = await page.content()
        meta = parse_metadata(html, post_url)

        for _ in range(15):
            if captured_m3u8:
                break
            await asyncio.sleep(0.4)

        if not captured_m3u8:
            return None

        if meta["type"] == "movie":
            stream_u = captured_m3u8[0]
            if not is_valid_http_url(stream_u):
                return None
            if not (meta["title_ka"] or meta["title_en"]):
                return None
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
                "category": "movies",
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
                            ep_list.append({
                                "episode": idx + 1,
                                "title": ep_title,
                                "stream_url": captured_m3u8[0],
                            })
                            continue
                        prev_len = len(captured_m3u8)
                        clicked = await page.evaluate(f"""() => {{
                            const items = Array.from(document.querySelectorAll('.jw-playlist-item, [data-episode], li, button'));
                            const el = items.find(i => i.textContent && i.textContent.trim() === {json.dumps(ep_title)});
                            if (el) {{ el.click(); return true; }}
                            return false;
                        }}""")
                        if clicked:
                            for _ in range(10):
                                if len(captured_m3u8) > prev_len:
                                    break
                                await asyncio.sleep(0.3)
                            if len(captured_m3u8) > prev_len:
                                ep_list.append({
                                    "episode": idx + 1,
                                    "title": ep_title,
                                    "stream_url": captured_m3u8[-1],
                                })
                    if ep_list:
                        seasons_out[str(season_num)] = ep_list
            except Exception:
                pass

        if not seasons_out:
            seasons_out["1"] = [{"episode": 1, "title": "სერია 1", "stream_url": captured_m3u8[0]}]

        if not (meta["title_ka"] or meta["title_en"]):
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
    except Exception:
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
            "category": "movies",
        }
        for m in movies[:MAX_MOVIES]
        if is_valid_http_url(m.get("stream_url") or "") and ((m.get("title_ka") or "").strip() or (m.get("title_en") or "").strip())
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

    start_page = int(state.get("next_page") or 1)
    if start_page < 1:
        start_page = 1

    movie_candidates = []
    for _, cat_url in MOVIE_CATEGORIES.items():
        movie_candidates.extend(get_paged_links(cat_url, start_page, MAX_PAGES_PER_CAT))

    series_candidates = []
    for _, cat_url in SERIES_CATEGORIES.items():
        series_candidates.extend(get_paged_links(cat_url, 1, 2))

    new_movies_added = 0
    new_series_added = 0
    skipped_duplicates = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(user_agent=HEADERS["User-Agent"])

        for link in movie_candidates:
            if new_movies_added >= MAX_NEW_PER_RUN or len(movies) >= MAX_MOVIES:
                break
            item = await scrape_post(context, link, MAX_EPISODES_PER_SEASON)
            if item and item.get("type") == "movie":
                mk = movie_key(item)
                if mk and mk in seen_movies:
                    skipped_duplicates += 1
                    continue
                if mk:
                    seen_movies.add(mk)
                    movies.append(item)
                    new_movies_added += 1

        for link in series_candidates:
            if new_series_added >= MAX_SERIES_PER_RUN:
                break
            item = await scrape_post(context, link, MAX_EPISODES_PER_SEASON)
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

    state["next_page"] = start_page + MAX_PAGES_PER_CAT if start_page < 50 else 1
    total_movies, total_shards = write_shards_and_index(movies, series, state, "docs")
    print(
        f"SUMMARY | New movies: +{new_movies_added} | New series: +{new_series_added} | "
        f"Skipped duplicates: {skipped_duplicates} | Total movies: {total_movies} | "
        f"Total shards: {total_shards}"
    )


if __name__ == "__main__":
    asyncio.run(main())
