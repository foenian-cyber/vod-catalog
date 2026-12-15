... existing code ...
MAX_NEW_ANIME_PER_RUN = int(
    os.environ.get("MAX_NEW_ANIME_PER_RUN", str(max(1, MAX_NEW_PER_RUN - MAX_NEW_MOVIES_PER_RUN)))
)
MAX_MOVIES = int(os.environ.get("MAX_MOVIES", "20000"))
MAX_PAGES_PER_CAT = int(os.environ.get("MAX_PAGES_PER_CAT", "5"))
MAX_SERIES_PER_RUN = int(os.environ.get("MAX_SERIES_PER_RUN", "15"))
MAX_SERIES_ATTEMPTS_PER_RUN = int(
    os.environ.get("MAX_SERIES_ATTEMPTS_PER_RUN", str(max(12, MAX_SERIES_PER_RUN * 2)))
)
MAX_EPISODES_PER_SEASON = int(os.environ.get("MAX_EPISODES_PER_SEASON", "20"))
MIN_DURATION_SEC = int(os.environ.get("MIN_DURATION_SEC", "120"))
PURGE_CHECK_BATCH = int(os.environ.get("PURGE_CHECK_BATCH", "40"))
SERIES_PURGE_BATCH = int(os.environ.get("SERIES_PURGE_BATCH", "12"))
MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MB cap to prevent memory exhaustion
_DNS_HOST_CACHE = {}
... existing code ...
def parse_metadata(html: str, page_url: str, default_category: str = "movies") -> dict:
    soup = BeautifulSoup(html, "html.parser")

    h1 = soup.select_one("h1")
    title_ka = h1.get_text(strip=True) if h1 else ""
    if not title_ka:
        og_t = soup.select_one('meta[property="og:title"]')
        title_ka = (og_t.get("content") or "").strip() if og_t else ""

    title_en = ""
    en_el = soup.select_one(".orig-title, .eng-title, [itemprop='alternativeHeadline']")
    if en_el:
        title_en = en_el.get_text(strip=True)

    year = ""
    # Extract release year strictly from metadata blocks rather than the entire HTML document
    year_candidates = []
    for meta_el in soup.select(
        '[itemprop="datePublished"], [itemprop="copyrightYear"], .release-year, .movie-year, .year, .info-year'
    ):
        year_candidates.append(meta_el.get_text(" ", strip=True))
    for link_el in soup.select('a[href*="/xfsearch/year/"], a[href*="/year/"]'):
        year_candidates.append(link_el.get_text(" ", strip=True))
    title_block_text = " ".join(
        filter(None, [title_ka, title_en, h1.parent.get_text(" ", strip=True) if (h1 and h1.parent) else ""])
    )
    year_candidates.append(title_block_text)
    for src_txt in year_candidates:
        year_m = re.search(r"\b(19\d{2}|20\d{2})\b", src_txt or "")
        if year_m:
            year = year_m.group(1)
            break

    genres = []
... existing code ...
    quality = "FHD" if ("1080" in html or "FHD" in html) else "HD"
    has_episode_markers = bool(
        re.search(r"სეზონი\s*\d+|სერია\s*\d+|episode\s*\d+", html, re.IGNORECASE)
    )
    is_series = (
        default_category == "series"
        or "serial" in page_url.lower()
        or (default_category == "anime" and has_episode_markers)
        or (default_category != "anime" and has_episode_markers)
    )

    return {
        "type": "series" if is_series else "movie",
        "title_ka": title_ka,
        "title_en": title_en,
        "year": year,
        "genre": ", ".join(genres),
        "description": cap_description(desc, 320),
        "poster": poster,
        "quality": quality,
    }
... existing code ...
def series_key(item: dict) -> str:
    return (item.get("title_ka") or item.get("title_en") or "").strip().lower()


def _atomic_write_bytes(target_path: str, raw_bytes: bytes):
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(raw_bytes)
    os.replace(tmp_path, target_path)


def _atomic_write_text(target_path: str, text: str):
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, target_path)


def load_existing_data(docs_dir: str = "docs"):
... existing code ...
    state_path = os.path.join(docs_dir, "movies_state.json")
    state = {
        "next_page_movies": 1,
        "next_page_anime": 1,
        "purge_cursor": 0,
        "series_purge_cursor": 0,
        "known_urls": [],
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

    if not isinstance(state.get("known_urls"), list):
        state["known_urls"] = []

    return list(movies_by_key.values()), list(series_by_key.values()), state
... existing code ...
async def purge_and_merge_series(
    session: aiohttp.ClientSession, series_list: list, state: dict, batch_size: int = SERIES_PURGE_BATCH
):
    if not series_list or batch_size <= 0:
        return series_list, 0

    total = len(series_list)
    cursor = int(state.get("series_purge_cursor") or 0)
    if cursor < 0 or cursor >= total:
        cursor = 0

    end_idx = min(total, cursor + batch_size)
    batch_indices = set(range(cursor, end_idx))

    sem = asyncio.Semaphore(8)
    cleaned_series = []
    purged_eps = 0
    removed_series_count = 0

    for idx, ser in enumerate(series_list):
        if not isinstance(ser, dict):
            continue
        ser_copy = dict(ser)
        ser_copy["id"] = stable_item_id("ser", series_key(ser_copy), ser_copy.get("id") or "")

        if idx not in batch_indices:
            cleaned_series.append(ser_copy)
            continue

        seasons = ser_copy.get("seasons")
        if not isinstance(seasons, dict):
            cleaned_series.append(ser_copy)
            continue

        new_seasons = {}
        for s_key, eps in seasons.items():
            if not isinstance(eps, list):
                continue

            async def check_ep(ep_obj):
                if not isinstance(ep_obj, dict):
                    return None, False
                u = (ep_obj.get("stream_url") or "").strip()
                async with sem:
                    verdict = await inspect_stream_verdict(session, u, MIN_DURATION_SEC)
                return ep_obj, (verdict == "decoy")

            ep_results = await asyncio.gather(*(check_ep(e) for e in eps))
            kept_eps = []
            for ep_obj, is_decoy in ep_results:
                if ep_obj is None:
                    continue
                if is_decoy:
                    purged_eps += 1
                else:
                    kept_eps.append(ep_obj)
            if kept_eps:
                new_seasons[str(s_key)] = kept_eps

        if new_seasons:
            ser_copy["seasons"] = new_seasons
            cleaned_series.append(ser_copy)
        else:
            removed_series_count += 1

    next_cursor = end_idx - removed_series_count
    state["series_purge_cursor"] = next_cursor if next_cursor < len(cleaned_series) else 0
    return cleaned_series, purged_eps
... existing code ...
    if incoming_ser.get("poster"):
        merged["poster"] = incoming_ser["poster"]
    if incoming_ser.get("description"):
        merged["description"] = incoming_ser["description"]
    if incoming_ser.get("category") and not merged.get("category"):
        merged["category"] = incoming_ser["category"]
    return merged
... existing code ...
        if not captured_streams:
            has_jf = bool(re.search(r'id=["\']jf-container-', html))
            has_lazy = "_lazyMovie" in html or "_lazyEpisode" in html
            iframe_srcs = [f.url for f in page.frames if f != page.main_frame and f.url][:2]
            print(
                f"  [NO_STREAM:{item_category}] {post_url} | title='{meta['title_ka']}' | "
                f"jf={has_jf} lazy={has_lazy} iframes={iframe_srcs} notes={debug_notes}",
                flush=True,
            )
            return None

        if meta["type"] == "movie":
            stream_u = await pick_best_movie_stream(session, captured_streams)
            if not stream_u or not (meta["title_ka"] or meta["title_en"]):
                print(
                    f"  [REJECT_NO_CORS_OR_DECOY:{item_category}] {meta['title_ka']} | candidates={len(captured_streams)}",
                    flush=True,
                )
                return None
            mk_val = f"{(meta['title_ka'] or meta['title_en']).strip().lower()}|{str(meta['year'] or '').strip()}"
            print(f"  [OK:{item_category}] {meta['title_ka']} ({meta['year']}) -> {stream_u[:80]}", flush=True)
            return {
                "id": stable_item_id("mov", mk_val),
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
... existing code ...
        if not seasons_out or not (meta["title_ka"] or meta["title_en"]):
            print(f"  [NO_SERIES_STREAMS:{item_category}] {post_url} | title='{meta['title_ka']}'", flush=True)
            return None

        sk_val = (meta["title_ka"] or meta["title_en"]).strip().lower()
        ser_cat = "anime" if item_category == "anime" else "series"
        ep_total = sum(len(v) for v in seasons_out.values() if isinstance(v, list))
        print(
            f"  [OK:{ser_cat}] {meta['title_ka']} ({len(seasons_out)} seasons, {ep_total} eps)",
            flush=True,
        )
        return {
            "id": stable_item_id("ser", sk_val),
            "type": "series",
            "title_ka": meta["title_ka"] or meta["title_en"],
            "title_en": meta["title_en"],
            "year": meta["year"],
            "genre": meta["genre"],
            "description": cap_description(meta["description"], 320),
            "poster": meta["poster"],
            "quality": meta["quality"],
            "category": ser_cat,
            "seasons": seasons_out,
        }
    except Exception as e:
        print(f"  [ERR:{item_category}] {post_url} -> {e}", flush=True)
        return None
    finally:
        await page.close()


def write_shards_and_index(movies: list, series: list, state: dict, docs_dir: str = "docs"):
    os.makedirs(docs_dir, exist_ok=True)

    valid_movies = []
    for m in movies[:MAX_MOVIES]:
        t_ka = (m.get("title_ka") or m.get("title_en") or "").strip()
        t_en = (m.get("title_en") or "").strip()
        s_u = (m.get("stream_url") or "").strip()
        if not is_valid_http_url(s_u) or not (t_ka or t_en):
            continue
        mk = f"{t_ka.lower()}|{str(m.get('year') or '').strip()}"
        valid_movies.append({
            "id": stable_item_id("mov", mk, m.get("id") or ""),
            "type": "movie",
            "title_ka": t_ka,
            "title_en": t_en,
            "year": str(m.get("year") or "").strip(),
            "genre": (m.get("genre") or "").strip(),
            "description": cap_description(m.get("description") or "", 320),
            "poster": (m.get("poster") or "").strip(),
            "quality": (m.get("quality") or "HD").strip(),
            "stream_url": s_u,
            "category": (m.get("category") or "movies").strip(),
        })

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
        _atomic_write_bytes(shard_path, raw_bytes)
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

    normalized_series = []
    for s in series:
        if not isinstance(s, dict):
            continue
        sk = series_key(s)
        if not sk:
            continue
        s_copy = dict(s)
        s_copy["id"] = stable_item_id("ser", sk, s_copy.get("id") or "")
        if not s_copy.get("category"):
            s_copy["category"] = "series"
        normalized_series.append(s_copy)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_payload = {
        "updated_at": now_iso,
        "total_movies": len(valid_movies),
        "chunk_size": CHUNK_SIZE,
        "total_chunks": len(chunks_meta),
        "genres": sorted(genre_set),
        "chunks": chunks_meta,
    }
    _atomic_write_text(
        os.path.join(docs_dir, "movies_index.json"),
        json.dumps(index_payload, ensure_ascii=False, separators=(",", ":")),
    )

    _atomic_write_text(
        os.path.join(docs_dir, "catalog.json"),
        json.dumps(normalized_series, ensure_ascii=False, separators=(",", ":")),
    )

    state["last_run_at"] = now_iso
    state["total_movies"] = len(valid_movies)
    state["total_series"] = len(normalized_series)
    _atomic_write_text(
        os.path.join(docs_dir, "movies_state.json"),
        json.dumps(state, ensure_ascii=False, indent=2),
    )

    return len(valid_movies), len(chunks_meta)


def _sync_page_cursors(state: dict, movie_candidates, last_movie_page, movies_exhausted, anime_candidates, last_anime_page, anime_exhausted):
    if not movie_candidates:
        state["next_page_movies"] = 1
    elif movies_exhausted:
        state["next_page_movies"] = last_movie_page + 1
    else:
        state["next_page_movies"] = last_movie_page

    if not anime_candidates:
        state["next_page_anime"] = 1
    elif anime_exhausted:
        state["next_page_anime"] = last_anime_page + 1
    else:
        state["next_page_anime"] = last_anime_page

    state.pop("next_page", None)


async def main():
    movies, series, state = load_existing_data("docs")

    start_page_movies = max(1, int(state.get("next_page_movies") or 1))
    start_page_anime = max(1, int(state.get("next_page_anime") or 1))
    known_urls = [
        u.strip()
        for u in (state.get("known_urls") or [])
        if isinstance(u, str) and u.strip()
    ]
    known_urls_set = set(known_urls)

    def record_known_movie_url(u: str):
        clean_u = (u or "").strip()
        if clean_u and clean_u not in known_urls_set:
            known_urls_set.add(clean_u)
            known_urls.append(clean_u)

    new_movies_added = 0
    new_anime_added = 0
    new_series_added = 0
    skipped_duplicates = 0
    no_stream_movies = 0
    no_stream_anime = 0
    purged_legacy = 0
    purged_series_eps = 0

    timeout_cfg = aiohttp.ClientTimeout(total=12, connect=6)
    connector = aiohttp.TCPConnector(limit=16)

    async with aiohttp.ClientSession(timeout=timeout_cfg, connector=connector) as session:
        movies, purged_legacy = await purge_legacy_decoy_movies(
            session, movies, state, PURGE_CHECK_BATCH
        )
        series, purged_series_eps = await purge_and_merge_series(
            session, series, state, SERIES_PURGE_BATCH
        )
        seen_movies = {movie_key(m): idx for idx, m in enumerate(movies) if movie_key(m)}
        seen_series = {series_key(s): idx for idx, s in enumerate(series) if series_key(s)}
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
                if link in known_urls_set:
                    skipped_duplicates += 1
                    continue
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
                record_known_movie_url(link)
                mk = movie_key(item)
                if mk and mk in seen_movies:
                    existing_idx = seen_movies[mk]
                    item["id"] = stable_item_id("mov", mk, movies[existing_idx].get("id") or "")
                    movies[existing_idx] = item
                    skipped_duplicates += 1
                    continue
                if mk:
                    seen_movies[mk] = len(movies)
                    movies.append(item)
                    new_movies_added += 1

            state["known_urls"] = known_urls[-4000:]
            _sync_page_cursors(
                state,
                movie_candidates,
                last_movie_page_touched,
                movies_exhausted_all_candidates,
                anime_candidates,
                start_page_anime,
                False,
            )
            write_shards_and_index(movies, series, state, "docs")

            # 2. Process ანიმეები separately: multi-episode anime -> catalog.json (category="anime"), standalone -> shards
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
                    force_movie=False,
                )
                if not item:
                    no_stream_anime += 1
                    continue
                if item.get("type") == "series":
                    # Do not add series URLs to known_urls so new episodes are merged on future runs
                    item["category"] = "anime"
                    sk = series_key(item)
                    if sk and sk in seen_series:
                        s_idx = seen_series[sk]
                        series[s_idx] = merge_series_item(series[s_idx], item)
                        skipped_duplicates += 1
                    elif sk:
                        seen_series[sk] = len(series)
                        series.append(item)
                        new_anime_added += 1
                    continue

                record_known_movie_url(link)
                mk = movie_key(item)
                if mk and mk in seen_movies:
                    existing_idx = seen_movies[mk]
                    item["id"] = stable_item_id("mov", mk, movies[existing_idx].get("id") or "")
                    movies[existing_idx] = item
                    skipped_duplicates += 1
                    continue
                if mk:
                    seen_movies[mk] = len(movies)
                    movies.append(item)
                    new_anime_added += 1

            state["known_urls"] = known_urls[-4000:]
            _sync_page_cursors(
                state,
                movie_candidates,
                last_movie_page_touched,
                movies_exhausted_all_candidates,
                anime_candidates,
                last_anime_page_touched,
                anime_exhausted_all_candidates,
            )
            write_shards_and_index(movies, series, state, "docs")

            # 3. Process TV series into catalog.json (always allow re-check for new episodes)
            series_attempted = 0
            for link in series_candidates:
                if new_series_added >= MAX_SERIES_PER_RUN or series_attempted >= MAX_SERIES_ATTEMPTS_PER_RUN:
                    break
                series_attempted += 1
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
                        s_idx = seen_series[sk]
                        series[s_idx] = merge_series_item(series[s_idx], item)
                        skipped_duplicates += 1
                        continue
                    if sk:
                        seen_series[sk] = len(series)
                        series.append(item)
                        new_series_added += 1

            await browser.close()

    state["known_urls"] = known_urls[-4000:]
    _sync_page_cursors(
        state,
        movie_candidates,
        last_movie_page_touched,
        movies_exhausted_all_candidates,
        anime_candidates,
        last_anime_page_touched,
        anime_exhausted_all_candidates,
    )

    total_movies, total_shards = write_shards_and_index(movies, series, state, "docs")
    print(
        f"SUMMARY | Purged legacy decoys: -{purged_legacy} (series_eps=-{purged_series_eps}, purge_cursor={state['purge_cursor']}, ser_cursor={state['series_purge_cursor']}) | "
        f"New movies (ფილმები): +{new_movies_added} (no_stream={no_stream_movies}, next_p={state['next_page_movies']}) | "
        f"New anime (ანიმეები): +{new_anime_added} (no_stream={no_stream_anime}, next_p={state['next_page_anime']}) | "
        f"New series: +{new_series_added} (attempted={series_attempted}) | Skipped duplicates: {skipped_duplicates} | "
        f"Total items in shards: {total_movies} | Total shards: {total_shards}",
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())