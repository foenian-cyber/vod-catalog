import glob
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

PROFILES_DIR = os.environ.get("PROFILES_DIR", "profiles").strip() or "profiles"
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "docs").strip() or "docs"
CHUNK_SIZE = max(50, int(os.environ.get("CHUNK_SIZE", "1000")))
MAX_MOVIES = max(100, int(os.environ.get("MAX_MOVIES", "50000")))
MAX_MIRRORS = max(1, int(os.environ.get("MAX_MIRRORS", "3")))
MAX_DROP_RATIO = min(0.95, max(0.05, float(os.environ.get("MAX_DROP_RATIO", "0.30"))))
ALLOW_SHRINK = os.environ.get("ALLOW_SHRINK", "").strip().lower() in ("1", "true", "yes")

_CATEGORY_PRIORITY = {
    "movies": 1,
    "series": 1,
    "animations": 2,
    "anime": 3,
}

_SHARD_RE = re.compile(r"^movies_p(\d+)\.json$")
_IGNORED_PROFILE_SUFFIXES = (".example.json", ".sample.json", ".bak.json", ".backup.json")


def _is_ignored_profile_filename(path: str) -> bool:
    low = os.path.basename(path).strip().lower()
    if any(low.endswith(sfx) for sfx in _IGNORED_PROFILE_SUFFIXES):
        return True
    if " - copy" in low or low.startswith("_"):
        return True
    return False


def _sanitize_rel_dir(raw_dir: str, fallback: str = "") -> str:
    """Validates a relative directory path, rejecting absolute paths, drive letters, and '..' traversal."""
    raw = (raw_dir or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":") or os.path.isabs(raw):
        return fallback
    cand = raw.strip("/")
    if not cand or cand in (".", "..") or ".." in cand.split("/"):
        return fallback
    return cand


def _is_https_url(u: str) -> bool:
    if not u or not isinstance(u, str):
        return False
    try:
        p = urlparse(u.strip())
        return p.scheme == "https" and bool(p.hostname)
    except Exception:
        return False


def _norm_title(title: str) -> str:
    """Normalizes Georgian/Latin/Cyrillic titles for accurate cross-portal deduplication."""
    s = (title or "").strip().lower()
    s = re.sub(r"\((?:19\d{2}|20\d{2})\)", " ", s)
    s = re.sub(r"[^\w\u10A0-\u10FF\u0400-\u04FF]+", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def _movie_keys(item: dict) -> list:
    """Returns deduplication keys ordered by specificity (title_ka|year, title_en|year)."""
    year = str(item.get("year") or "").strip()
    t_ka = _norm_title(item.get("title_ka") or "")
    t_en = _norm_title(item.get("title_en") or "")
    keys = []
    if t_ka:
        keys.append(f"ka:{t_ka}|{year}")
    if t_en and t_en != t_ka:
        keys.append(f"en:{t_en}|{year}")
    return keys


def _movie_title_keys(item: dict) -> list:
    """Returns year-agnostic normalized title keys for safe fallback matching when one side lacks a year."""
    t_ka = _norm_title(item.get("title_ka") or "")
    t_en = _norm_title(item.get("title_en") or "")
    keys = []
    if t_ka:
        keys.append(f"ka:{t_ka}")
    if t_en and t_en != t_ka:
        keys.append(f"en:{t_en}")
    return keys


def _series_keys(item: dict) -> list:
    t_ka = _norm_title(item.get("title_ka") or "")
    t_en = _norm_title(item.get("title_en") or "")
    keys = []
    if t_ka:
        keys.append(f"ka:{t_ka}")
    if t_en and t_en != t_ka:
        keys.append(f"en:{t_en}")
    return keys


def _stable_id(prefix: str, key_str: str, existing_id: str = "") -> str:
    clean = (existing_id or "").strip()
    if clean:
        return clean
    digest = hashlib.sha1((key_str or "").encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def _quality_rank(q: str) -> int:
    low = (q or "").strip().upper()
    if "4K" in low or "2160" in low or "UHD" in low:
        return 3
    if "FHD" in low or "1080" in low:
        return 2
    return 1


def _pick_better_category(existing_cat: str, incoming_cat: str, default_cat: str) -> str:
    ex = (existing_cat or default_cat).strip().lower()
    inc = (incoming_cat or default_cat).strip().lower()
    if _CATEGORY_PRIORITY.get(inc, 0) > _CATEGORY_PRIORITY.get(ex, 0):
        return inc
    return ex or default_cat


def _atomic_write_bytes(target_path: str, raw_bytes: bytes):
    tmp_path = f"{target_path}.{os.getpid()}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(raw_bytes)
    os.replace(tmp_path, target_path)


def _atomic_write_text(target_path: str, text: str):
    tmp_path = f"{target_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, target_path)


def _sort_seasons(seasons: dict) -> dict:
    out = {}
    if not isinstance(seasons, dict):
        return out
    for sk in sorted(seasons.keys(), key=lambda k: int(k) if str(k).isdigit() else 999999):
        eps = seasons.get(sk)
        if not isinstance(eps, list) or not eps:
            continue
        sorted_eps = sorted(
            [e for e in eps if isinstance(e, dict) and _is_https_url(e.get("stream_url") or "")],
            key=lambda e: int(e.get("episode") or 0),
        )
        if sorted_eps:
            out[str(sk)] = sorted_eps
    return out


def _read_existing_output_stats(out_dir: str) -> tuple:
    """Returns (existing_movies_count, existing_series_count, existing_content_hash, shards_intact)."""
    ex_movies = 0
    ex_series = 0
    ex_hash = ""
    shards_intact = False

    idx_path = os.path.join(out_dir, "movies_index.json")
    cat_path = os.path.join(out_dir, "catalog.json")

    if os.path.exists(idx_path):
        try:
            with open(idx_path, "r", encoding="utf-8-sig") as f:
                idx_data = json.load(f)
            if isinstance(idx_data, dict):
                ex_movies = int(idx_data.get("total_movies") or 0)
                ex_hash = str(idx_data.get("content_hash") or "").strip()
                chunks = idx_data.get("chunks") or []
                shards_intact = os.path.exists(cat_path) and all(
                    isinstance(c, dict)
                    and c.get("file")
                    and os.path.exists(os.path.join(out_dir, c["file"]))
                    for c in chunks
                )
        except Exception:
            pass

    if os.path.exists(cat_path):
        try:
            with open(cat_path, "r", encoding="utf-8-sig") as f:
                cat_data = json.load(f)
            if isinstance(cat_data, list):
                ex_series = len(cat_data)
            elif isinstance(cat_data, dict):
                ex_series = len(cat_data.get("series") or [])
        except Exception:
            pass

    return ex_movies, ex_series, ex_hash, shards_intact


def _check_drop_guard(
    new_movies: int,
    new_series: int,
    ex_movies: int,
    ex_series: int,
) -> str:
    """Returns a non-empty abort reason if the catalog shrank unexpectedly, else empty string."""
    if ALLOW_SHRINK:
        return ""
    if (ex_movies > 0 or ex_series > 0) and new_movies == 0 and new_series == 0:
        return f"new catalog is completely empty (existing: {ex_movies} movies, {ex_series} series)"
    if ex_movies >= 50:
        drop_m = (ex_movies - new_movies) / float(ex_movies)
        if drop_m > MAX_DROP_RATIO:
            return (
                f"movies dropped by {drop_m * 100:.1f}% "
                f"({ex_movies} -> {new_movies}, max allowed {MAX_DROP_RATIO * 100:.0f}%)"
            )
    if ex_series >= 10:
        drop_s = (ex_series - new_series) / float(ex_series)
        if drop_s > MAX_DROP_RATIO:
            return (
                f"series dropped by {drop_s * 100:.1f}% "
                f"({ex_series} -> {new_series}, max allowed {MAX_DROP_RATIO * 100:.0f}%)"
            )
    return ""


def load_enabled_profiles(profiles_dir: str = PROFILES_DIR) -> list:
    """Loads all enabled profiles/*.json sorted by (priority, filename), ignoring examples/backups and duplicate docs_dir."""
    p_dir = _sanitize_rel_dir(profiles_dir, "profiles")
    profiles = []
    seen_dirs = set()
    for path in sorted(glob.glob(os.path.join(p_dir, "*.json"))):
        bname = os.path.basename(path)
        if _is_ignored_profile_filename(path):
            print(f"[SKIP] Ignored template/backup file: {bname}", flush=True)
            continue
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                continue
            if cfg.get("enabled", True) is False:
                print(f"[SKIP] Profile disabled: {bname}", flush=True)
                continue
            docs_dir = _sanitize_rel_dir(cfg.get("docs_dir") or "", "")
            if not docs_dir:
                print(f"[WARN] Profile missing valid docs_dir: {bname}", flush=True)
                continue
            norm_dir = os.path.normcase(os.path.normpath(docs_dir))
            if norm_dir in seen_dirs:
                print(f"[WARN] Duplicate docs_dir ({docs_dir}) in {bname} — skipping", flush=True)
                continue
            seen_dirs.add(norm_dir)
            priority = int(cfg.get("priority", 100))
            name = (cfg.get("name") or os.path.splitext(bname)[0]).strip()
            profiles.append({
                "name": name,
                "priority": priority,
                "docs_dir": docs_dir,
                "path": path,
            })
        except Exception as exc:
            print(f"[WARN] Failed reading profile {path}: {exc}", flush=True)
    profiles.sort(key=lambda x: (x["priority"], x["name"]))
    return profiles


def load_source_catalog(source_dir: str) -> tuple:
    """Loads movies (from movies_p*.json) and series (from catalog.json) from a source directory."""
    movies = []
    series = []
    if not os.path.isdir(source_dir):
        return movies, series

    shard_matches = []
    for sp in glob.glob(os.path.join(source_dir, "movies_p*.json")):
        m_sh = _SHARD_RE.match(os.path.basename(sp))
        if m_sh:
            shard_matches.append((int(m_sh.group(1)), sp))
    shard_paths = [sp for _, sp in sorted(shard_matches, key=lambda x: x[0])]
    for sp in shard_paths:
        try:
            with open(sp, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            for m in data.get("movies", []):
                if isinstance(m, dict) and _is_https_url(m.get("stream_url") or ""):
                    movies.append(m)
        except Exception as exc:
            print(f"[WARN] Failed reading {sp}: {exc}", flush=True)

    cat_path = os.path.join(source_dir, "catalog.json")
    if os.path.exists(cat_path):
        try:
            with open(cat_path, "r", encoding="utf-8-sig") as f:
                cat_data = json.load(f)
            if isinstance(cat_data, list):
                for entry in cat_data:
                    if isinstance(entry, dict) and (entry.get("type") == "series" or entry.get("seasons")):
                        series.append(entry)
            elif isinstance(cat_data, dict):
                for s in cat_data.get("series", []):
                    if isinstance(s, dict):
                        series.append(s)
        except Exception as exc:
            print(f"[WARN] Failed reading {cat_path}: {exc}", flush=True)

    return movies, series


def _extract_stream_list(item: dict, source_name: str) -> list:
    out = []
    seen = {}
    primary = (item.get("stream_url") or "").strip()
    if _is_https_url(primary):
        entry = {
            "lang": "GEO",
            "label": "ქართული",
            "url": primary,
            "source": source_name,
            "cors": bool(item.get("cors", False)),
        }
        p_ref = (item.get("referer") or "").strip()
        if p_ref and _is_https_url(p_ref):
            entry["referer"] = p_ref
        if item.get("apk_only"):
            entry["apk_only"] = True
        seen[primary] = entry
        out.append(entry)
    for tr in (item.get("streams") or []):
        if not isinstance(tr, dict):
            continue
        u = (tr.get("url") or "").strip()
        if not _is_https_url(u):
            continue
        tr_cors = bool(tr.get("cors", item.get("cors", False)))
        tr_ref = (tr.get("referer") or item.get("referer") or "").strip()
        tr_apk = bool(tr.get("apk_only", item.get("apk_only", False)))
        if u in seen:
            if tr_cors:
                seen[u]["cors"] = True
            if tr_ref and _is_https_url(tr_ref) and "referer" not in seen[u]:
                seen[u]["referer"] = tr_ref
            if tr_apk:
                seen[u]["apk_only"] = True
            continue
        entry = {
            "lang": str(tr.get("lang") or "GEO"),
            "label": str(tr.get("label") or "ქართული"),
            "url": u,
            "source": str(tr.get("source") or source_name),
            "cors": tr_cors,
        }
        if tr_ref and _is_https_url(tr_ref):
            entry["referer"] = tr_ref
        if tr_apk:
            entry["apk_only"] = True
        seen[u] = entry
        out.append(entry)
    return out


def _finalize_movie_streams(rec: dict, combined_streams: list):
    """Prioritizes CORS-compatible streams before capping at MAX_MIRRORS and syncs stream_url == streams[0]."""
    deduped = []
    by_url = {}
    for st in combined_streams:
        if not isinstance(st, dict):
            continue
        u = (st.get("url") or "").strip()
        if not _is_https_url(u):
            continue
        st_cors = bool(st.get("cors", False))
        st_ref = (st.get("referer") or "").strip()
        st_apk = bool(st.get("apk_only", False))
        if u in by_url:
            if st_cors:
                by_url[u]["cors"] = True
            if st_ref and _is_https_url(st_ref) and "referer" not in by_url[u]:
                by_url[u]["referer"] = st_ref
            if st_apk:
                by_url[u]["apk_only"] = True
            continue
        copy_st = {
            "lang": str(st.get("lang") or "GEO"),
            "label": str(st.get("label") or "ქართული"),
            "url": u,
            "source": str(st.get("source") or ""),
            "cors": st_cors,
        }
        if st_ref and _is_https_url(st_ref):
            copy_st["referer"] = st_ref
        if st_apk:
            copy_st["apk_only"] = True
        by_url[u] = copy_st
        deduped.append(copy_st)

    # Stable sort: open CORS streams first, then non-apk_only, preserving source priority
    deduped.sort(key=lambda s: (0 if (s.get("cors") and not s.get("apk_only")) else 1, 0 if s.get("cors") else 1))
    capped = deduped[:MAX_MIRRORS]
    for idx, st in enumerate(capped):
        st["label"] = "ქართული" if idx == 0 else f"სერვერი {idx + 1}"

    rec["streams"] = capped
    if capped:
        rec["stream_url"] = capped[0]["url"]
        rec["cors"] = bool(capped[0].get("cors", False))
        if capped[0].get("referer"):
            rec["referer"] = capped[0]["referer"]
        elif "referer" in rec:
            rec.pop("referer", None)
        if capped[0].get("apk_only"):
            rec["apk_only"] = True
        elif "apk_only" in rec:
            rec.pop("apk_only", None)


def _merge_movie_records(existing: dict, incoming: dict, source_name: str):
    """Enriches existing movie with missing metadata, upgrades category, and prioritizes CORS mirrors."""
    for field in ("title_en", "rating", "year", "director", "poster"):
        if not (existing.get(field) or "").strip() and (incoming.get(field) or "").strip():
            existing[field] = str(incoming[field]).strip()

    if len(incoming.get("description") or "") > len(existing.get("description") or ""):
        existing["description"] = incoming["description"]

    if not existing.get("actors") and incoming.get("actors"):
        existing["actors"] = incoming["actors"]

    ex_genres = [g.strip() for g in (existing.get("genre") or "").split(",") if g.strip()]
    for g in (incoming.get("genre") or "").split(","):
        gt = g.strip()
        if gt and not any(gt.lower() == eg.lower() for eg in ex_genres):
            ex_genres.append(gt)
    existing["genre"] = ", ".join(ex_genres[:5])

    existing["category"] = _pick_better_category(
        existing.get("category") or "", incoming.get("category") or "", "movies"
    )

    if _quality_rank(incoming.get("quality") or "") > _quality_rank(existing.get("quality") or ""):
        existing["quality"] = incoming["quality"]

    # Merge ALL candidate streams first, then prioritize CORS before capping at MAX_MIRRORS
    combined = list(existing.get("streams") or []) + _extract_stream_list(incoming, source_name)
    _finalize_movie_streams(existing, combined)

    inc_added = (incoming.get("added_at") or "").strip()
    ex_added = (existing.get("added_at") or "").strip()
    if inc_added > ex_added:
        existing["added_at"] = inc_added


def _merge_series_records(existing: dict, incoming: dict):
    """Unions seasons and episodes across portals, upgrades category/genres, and updates added_at."""
    for field in ("title_en", "rating", "year", "director", "poster"):
        if not (existing.get(field) or "").strip() and (incoming.get(field) or "").strip():
            existing[field] = str(incoming[field]).strip()
    if len(incoming.get("description") or "") > len(existing.get("description") or ""):
        existing["description"] = incoming["description"]
    if not existing.get("actors") and incoming.get("actors"):
        existing["actors"] = incoming["actors"]

    ex_genres = [g.strip() for g in (existing.get("genre") or "").split(",") if g.strip()]
    for g in (incoming.get("genre") or "").split(","):
        gt = g.strip()
        if gt and not any(gt.lower() == eg.lower() for eg in ex_genres):
            ex_genres.append(gt)
    existing["genre"] = ", ".join(ex_genres[:5])

    existing["category"] = _pick_better_category(
        existing.get("category") or "", incoming.get("category") or "", "series"
    )

    ex_seasons = dict(existing.get("seasons") or {})
    added_new_ep = False
    for s_key, inc_eps in (incoming.get("seasons") or {}).items():
        if not isinstance(inc_eps, list):
            continue
        s_str = str(s_key)
        cur_eps = list(ex_seasons.get(s_str) or [])
        by_ep = {int(e.get("episode") or 0): dict(e) for e in cur_eps if isinstance(e, dict)}
        for ep in inc_eps:
            if not isinstance(ep, dict):
                continue
            ep_num = int(ep.get("episode") or 0)
            ep_url = (ep.get("stream_url") or "").strip()
            if ep_num <= 0 or not _is_https_url(ep_url):
                continue
            if ep_num not in by_ep:
                by_ep[ep_num] = {
                    "episode": ep_num,
                    "title": ep.get("title") or f"სერია {ep_num}",
                    "stream_url": ep_url,
                    "cors": bool(ep.get("cors", False)),
                }
                added_new_ep = True
            elif not by_ep[ep_num].get("cors") and ep.get("cors"):
                by_ep[ep_num]["stream_url"] = ep_url
                by_ep[ep_num]["cors"] = True
        combined = [by_ep[k] for k in sorted(by_ep.keys()) if k > 0]
        if combined:
            ex_seasons[s_str] = combined

    existing["seasons"] = _sort_seasons(ex_seasons)
    all_cors = [
        bool(e.get("cors", False))
        for eps in existing["seasons"].values()
        for e in eps
    ]
    existing["cors"] = bool(all_cors and all(all_cors))

    inc_added = (incoming.get("added_at") or "").strip()
    ex_added = (existing.get("added_at") or "").strip()
    if inc_added > ex_added:
        existing["added_at"] = inc_added
    elif added_new_ep and not ex_added:
        existing["added_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_movie_match(
    m: dict,
    keys: list,
    title_keys: list,
    movie_key_to_idx: dict,
    title_only_to_indices: dict,
    merged_movies: list,
):
    """Exact title|year match first; safe fallback if one record lacks a year and title match is unambiguous."""
    for k in keys:
        if k in movie_key_to_idx:
            return movie_key_to_idx[k]

    inc_year = str(m.get("year") or "").strip()
    for tk in title_keys:
        cands = title_only_to_indices.get(tk) or []
        if not cands:
            continue
        if not inc_year and len(cands) == 1:
            return cands[0]
        if inc_year:
            yearless = [ci for ci in cands if not str(merged_movies[ci].get("year") or "").strip()]
            if len(yearless) == 1:
                return yearless[0]
    return None


def merge_all_catalogs(profiles_dir: str = PROFILES_DIR, output_dir: str = OUTPUT_DIR) -> int:
    """
    Merges all enabled source catalogs into one unified, deduplicated output directory.
    Returns process exit code: 0 = success (updated or unchanged), 1 = config error, 2 = Drop Guard abort.
    """
    out_dir = _sanitize_rel_dir(output_dir, "docs")
    profiles = load_enabled_profiles(profiles_dir)
    if not profiles:
        print("[ERROR] No enabled profiles found — aborting merge.", flush=True)
        return 1

    ex_movies, ex_series, ex_hash, shards_intact = _read_existing_output_stats(out_dir)

    # Load optional manual hidden_ids.json blocklist (managed by vod_admin.py)
    hidden_ids = set()
    hidden_path = os.path.join("raw_sources", "manual", "hidden_ids.json")
    if os.path.exists(hidden_path):
        try:
            with open(hidden_path, "r", encoding="utf-8-sig") as hf:
                hdata = json.load(hf)
            if isinstance(hdata, list):
                hidden_ids = {str(x).strip() for x in hdata if str(x).strip()}
        except Exception as exc:
            print(f"[WARN] Could not read {hidden_path}: {exc}", flush=True)

    merged_movies = []
    movie_key_to_idx = {}
    movie_id_to_idx = {}
    title_only_to_indices = {}
    merged_series = []
    series_key_to_idx = {}
    series_id_to_idx = {}

    for prof in profiles:
        src_name = prof["name"]
        src_dir = prof["docs_dir"]
        is_manual_prof = bool(prof.get("manual")) or src_name.lower() == "manual"
        if os.path.normpath(src_dir) == os.path.normpath(out_dir):
            print(
                f"[WARN] Profile '{src_name}' docs_dir equals OUTPUT_DIR ({out_dir}) — skipping to avoid self-overwrite",
                flush=True,
            )
            continue

        src_movies, src_series = load_source_catalog(src_dir)
        added_m = 0
        merged_m = 0
        added_s = 0
        merged_s = 0

        for m in src_movies:
            keys = _movie_keys(m)
            title_keys = _movie_title_keys(m)
            if not keys:
                continue
            cand_id = _stable_id("mov", keys[0], m.get("id") or "")
            raw_id = str(m.get("id") or "").strip()
            if (raw_id and raw_id in hidden_ids) or cand_id in hidden_ids:
                continue
            match_idx = movie_id_to_idx.get(raw_id) if raw_id else None
            if match_idx is None:
                match_idx = movie_id_to_idx.get(cand_id)
            if match_idx is None:
                match_idx = _find_movie_match(
                    m, keys, title_keys, movie_key_to_idx, title_only_to_indices, merged_movies
                )
            if match_idx is not None:
                _merge_movie_records(merged_movies[match_idx], m, src_name)
                if is_manual_prof or m.get("manual"):
                    merged_movies[match_idx]["manual"] = True
                if m.get("updated_at") and (m.get("updated_at") > (merged_movies[match_idx].get("updated_at") or "")):
                    merged_movies[match_idx]["updated_at"] = m.get("updated_at")
                if raw_id:
                    movie_id_to_idx.setdefault(raw_id, match_idx)
                movie_id_to_idx.setdefault(cand_id, match_idx)
                for k in _movie_keys(merged_movies[match_idx]) + keys:
                    movie_key_to_idx.setdefault(k, match_idx)
                for tk in title_keys:
                    lst = title_only_to_indices.setdefault(tk, [])
                    if match_idx not in lst:
                        lst.append(match_idx)
                merged_m += 1
            else:
                rec = dict(m)
                rec["type"] = "movie"
                rec["id"] = cand_id
                rec["category"] = (rec.get("category") or "movies").strip().lower()
                if is_manual_prof or m.get("manual"):
                    rec["manual"] = True
                _finalize_movie_streams(rec, _extract_stream_list(rec, src_name))
                idx = len(merged_movies)
                merged_movies.append(rec)
                movie_id_to_idx[cand_id] = idx
                if raw_id:
                    movie_id_to_idx[raw_id] = idx
                for k in keys:
                    movie_key_to_idx[k] = idx
                for tk in title_keys:
                    title_only_to_indices.setdefault(tk, []).append(idx)
                added_m += 1

        for s in src_series:
            keys = _series_keys(s)
            if not keys:
                continue
            cand_id = _stable_id("ser", keys[0], s.get("id") or "")
            raw_id = str(s.get("id") or "").strip()
            if (raw_id and raw_id in hidden_ids) or cand_id in hidden_ids:
                continue
            clean_seasons = _sort_seasons(s.get("seasons") or {})
            if not clean_seasons:
                continue
            match_idx = series_id_to_idx.get(raw_id) if raw_id else None
            if match_idx is None:
                match_idx = series_id_to_idx.get(cand_id)
            if match_idx is None:
                for k in keys:
                    if k in series_key_to_idx:
                        match_idx = series_key_to_idx[k]
                        break
            if match_idx is not None:
                _merge_series_records(merged_series[match_idx], s)
                if is_manual_prof or s.get("manual"):
                    merged_series[match_idx]["manual"] = True
                if s.get("updated_at") and (s.get("updated_at") > (merged_series[match_idx].get("updated_at") or "")):
                    merged_series[match_idx]["updated_at"] = s.get("updated_at")
                if raw_id:
                    series_id_to_idx.setdefault(raw_id, match_idx)
                series_id_to_idx.setdefault(cand_id, match_idx)
                for k in keys:
                    series_key_to_idx.setdefault(k, match_idx)
                merged_s += 1
            else:
                rec = dict(s)
                rec["type"] = "series"
                rec["id"] = cand_id
                rec["category"] = (rec.get("category") or "series").strip().lower()
                if is_manual_prof or s.get("manual"):
                    rec["manual"] = True
                rec["seasons"] = clean_seasons
                idx = len(merged_series)
                merged_series.append(rec)
                series_id_to_idx[cand_id] = idx
                if raw_id:
                    series_id_to_idx[raw_id] = idx
                for k in keys:
                    series_key_to_idx[k] = idx
                added_s += 1

        print(
            f"[MERGE] {src_name} (prio={prof['priority']}, dir={src_dir}) -> "
            f"movies: +{added_m} unique / {merged_m} merged | series: +{added_s} unique / {merged_s} merged",
            flush=True,
        )

    # Sort newest additions first (preserving stable order when added_at is absent)
    merged_movies.sort(key=lambda m: (m.get("updated_at") or m.get("added_at") or ""), reverse=True)
    merged_movies = merged_movies[:MAX_MOVIES]

    # Drop Guard: abort before touching out_dir if catalog unexpectedly shrank or emptied
    abort_reason = _check_drop_guard(len(merged_movies), len(merged_series), ex_movies, ex_series)
    if abort_reason:
        print(
            f"[ABORT][DROP_GUARD] {abort_reason}. Leaving {out_dir}/ untouched "
            "(set ALLOW_SHRINK=1 to override intentionally).",
            flush=True,
        )
        return 2

    # Prepare all payloads in memory and compute deterministic content_hash
    chunks_meta = []
    shard_blobs = []
    genre_set = set()
    total_chunks = (len(merged_movies) + CHUNK_SIZE - 1) // CHUNK_SIZE if merged_movies else 0
    hasher = hashlib.sha256()

    for c_idx in range(total_chunks):
        shard_items = merged_movies[c_idx * CHUNK_SIZE : (c_idx + 1) * CHUNK_SIZE]
        shard_name = f"movies_p{c_idx + 1}.json"
        payload = {"page": c_idx + 1, "count": len(shard_items), "movies": shard_items}
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        shard_blobs.append((shard_name, raw_bytes))
        chunks_meta.append({"file": shard_name, "count": len(shard_items), "bytes": len(raw_bytes)})
        hasher.update(shard_name.encode("utf-8"))
        hasher.update(raw_bytes)
        for item in shard_items:
            for g in (item.get("genre") or "").split(","):
                gt = g.strip()
                if gt:
                    genre_set.add(gt)

    for s in merged_series:
        for g in (s.get("genre") or "").split(","):
            gt = g.strip()
            if gt:
                genre_set.add(gt)

    sorted_genres = sorted(genre_set)
    catalog_bytes = json.dumps(merged_series, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    hasher.update(b"catalog.json")
    hasher.update(catalog_bytes)
    hasher.update(json.dumps(sorted_genres, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    content_hash = hasher.hexdigest()

    if ex_hash and ex_hash == content_hash and shards_intact:
        print(
            f"[NO_CHANGE] Catalog content unchanged (hash={content_hash[:12]}, "
            f"{len(merged_movies)} movies, {len(merged_series)} series) — skipping disk write.",
            flush=True,
        )
        return 0

    os.makedirs(out_dir, exist_ok=True)

    # Write shards and catalog.json first, then movies_index.json last, then prune obsolete shards
    for shard_name, raw_bytes in shard_blobs:
        _atomic_write_bytes(os.path.join(out_dir, shard_name), raw_bytes)

    _atomic_write_bytes(os.path.join(out_dir, "catalog.json"), catalog_bytes)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_payload = {
        "updated_at": now_iso,
        "content_hash": content_hash,
        "total_movies": len(merged_movies),
        "chunk_size": CHUNK_SIZE,
        "total_chunks": len(chunks_meta),
        "genres": sorted_genres,
        "chunks": chunks_meta,
    }
    _atomic_write_text(
        os.path.join(out_dir, "movies_index.json"),
        json.dumps(index_payload, ensure_ascii=False, separators=(",", ":")),
    )

    active_names = {cm["file"] for cm in chunks_meta}
    for existing_shard in glob.glob(os.path.join(out_dir, "movies_p*.json")):
        bname = os.path.basename(existing_shard)
        if _SHARD_RE.match(bname) and bname not in active_names:
            try:
                os.remove(existing_shard)
            except Exception as exc:
                print(f"[WARN] Failed removing obsolete shard {existing_shard}: {exc}", flush=True)

    print(
        f"[MERGE_DONE] Unified {out_dir}/ -> {len(merged_movies)} movies ({len(chunks_meta)} shards) + "
        f"{len(merged_series)} series from {len(profiles)} active sources (hash={content_hash[:12]})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(merge_all_catalogs())