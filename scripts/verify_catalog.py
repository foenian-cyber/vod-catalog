import asyncio
import glob
import hashlib
import ipaddress
import json
import os
import re
import ssl
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import aiohttp

DOCS_DIR = os.environ.get("DOCS_DIR", "docs").strip() or "docs"
QUARANTINE_FILE = os.environ.get("QUARANTINE_FILE", os.path.join("logs", "quarantine.json")).strip()
PLAYER_ORIGIN = (os.environ.get("PLAYER_ORIGIN", "https://msx.ottgeo.net").strip() or "https://msx.ottgeo.net").rstrip("/")
_PLAYER_ORIGIN_HOST = (urlparse(PLAYER_ORIGIN).hostname or PLAYER_ORIGIN).lower()

CHUNK_SIZE = max(50, int(os.environ.get("CHUNK_SIZE", "1000")))
VERIFY_MOVIE_BATCH = max(0, int(os.environ.get("VERIFY_MOVIE_BATCH", "80")))
VERIFY_SERIES_BATCH = max(0, int(os.environ.get("VERIFY_SERIES_BATCH", "15")))
VERIFY_CONCURRENCY = max(1, int(os.environ.get("VERIFY_CONCURRENCY", "8")))

MIN_MOVIE_SEC = max(60, int(os.environ.get("MIN_MOVIE_SEC", "2400")))        # 40 min
MIN_EPISODE_SEC = max(60, int(os.environ.get("MIN_EPISODE_SEC", "600")))     # 10 min
MIN_ANIMATION_SEC = max(60, int(os.environ.get("MIN_ANIMATION_SEC", "300"))) # 5 min

MIN_MOVIE_MP4_BYTES = max(5, int(os.environ.get("MIN_MOVIE_MP4_MB", "80"))) * 1024 * 1024
MIN_EPISODE_MP4_BYTES = max(5, int(os.environ.get("MIN_EPISODE_MP4_MB", "25"))) * 1024 * 1024

QUARANTINE_TTL_SEC = max(1, int(os.environ.get("QUARANTINE_TTL_DAYS", "7"))) * 86400
MAX_DROP_RATIO = min(0.95, max(0.05, float(os.environ.get("MAX_DROP_RATIO", "0.30"))))
ALLOW_SHRINK = os.environ.get("ALLOW_SHRINK", "").strip().lower() in ("1", "true", "yes")
MAX_MANIFEST_BYTES = 2 * 1024 * 1024

_SHARD_RE = re.compile(r"^movies_p(\d+)\.json$")
_EPHEMERAL_RE = re.compile(r"[?&](?:expires?|exp|token|sig|signature|hmac|hdnts|md5)=", re.IGNORECASE)
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)
_CODECS_RE = re.compile(r'CODECS="([^"]+)"', re.IGNORECASE)
_DECOY_TOKENS = ("peach", "big_buck_bunny", "preroll", "doubleclick")

PLAYER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Origin": PLAYER_ORIGIN,
}


def _sanitize_rel_dir(raw_dir: str, fallback: str = "docs") -> str:
    raw = (raw_dir or fallback).strip().replace("\\", "/")
    if not raw or raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":") or os.path.isabs(raw):
        return fallback
    cand = raw.strip("/")
    if not cand or cand in (".", "..") or ".." in cand.split("/"):
        return fallback
    return cand


def _is_safe_https_url(u: str) -> bool:
    """Strict HTTPS-only URL check rejecting localhost, private, loopback, and reserved IP literals."""
    if not u or not isinstance(u, str):
        return False
    try:
        p = urlparse(u.strip())
    except Exception:
        return False
    if p.scheme != "https" or not p.hostname:
        return False
    host = p.hostname.strip().lower().rstrip(".")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home")
    ):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    except ValueError:
        pass
    return True


def _is_cors_allowed(headers) -> bool:
    acao = (headers.get("Access-Control-Allow-Origin") or "").strip().lower()
    if not acao:
        return False
    return acao == "*" or (_PLAYER_ORIGIN_HOST and _PLAYER_ORIGIN_HOST in acao)


def _is_html_or_json_ct(headers) -> bool:
    ct = (headers.get("Content-Type") or "").strip().lower()
    return any(tok in ct for tok in ("text/html", "application/json", "text/plain"))


def _min_duration_for(item_type: str, category: str) -> int:
    cat = (category or "").strip().lower()
    if item_type == "series":
        return MIN_ANIMATION_SEC if cat == "animations" else MIN_EPISODE_SEC
    if cat == "animations":
        return MIN_ANIMATION_SEC
    if cat == "anime":
        return MIN_EPISODE_SEC
    return MIN_MOVIE_SEC


def _min_mp4_bytes_for(item_type: str, category: str) -> int:
    cat = (category or "").strip().lower()
    if item_type == "series" or cat in ("animations", "anime"):
        return MIN_EPISODE_MP4_BYTES
    return MIN_MOVIE_MP4_BYTES


def _parse_m3u8_duration_and_segments(m3u8_text: str, base_url: str) -> tuple:
    """Returns (total_duration_seconds, list_of_absolute_segment_urls)."""
    total = 0.0
    segments = []
    for raw_line in m3u8_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            val = line[8:].split(",", 1)[0].strip()
            try:
                total += float(val)
            except ValueError:
                pass
        elif not line.startswith("#"):
            segments.append(urljoin(base_url, line))
    return total, segments


def _select_best_hls_variant(master_text: str, master_url: str) -> str:
    """Selects the highest-bandwidth video variant from an HLS master playlist (skipping audio-only)."""
    lines = [ln.strip() for ln in master_text.splitlines() if ln.strip()]
    best_url = ""
    best_bw = -1
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.upper().startswith("#EXT-X-STREAM-INF:"):
            bw_m = _BANDWIDTH_RE.search(ln)
            bw = int(bw_m.group(1)) if bw_m else 0
            codecs_m = _CODECS_RE.search(ln)
            codecs = (codecs_m.group(1) or "").lower() if codecs_m else ""
            # Skip audio-only variants (e.g., mp4a without avc1/hvc1/hev1/vp09/av01)
            is_audio_only = bool(codecs) and ("mp4a" in codecs) and not any(
                v in codecs for v in ("avc", "hvc", "hev", "vp0", "vp9", "av01")
            )
            j = i + 1
            while j < len(lines) and lines[j].startswith("#"):
                j += 1
            if j < len(lines) and not is_audio_only:
                cand_u = urljoin(master_url, lines[j])
                if bw > best_bw:
                    best_bw = bw
                    best_url = cand_u
            i = j + 1
            continue
        i += 1
    if not best_url:
        for ln in lines:
            if not ln.startswith("#"):
                return urljoin(master_url, ln)
    return best_url


async def _fetch_text_capped(session: aiohttp.ClientSession, url: str) -> tuple:
    """Returns (status, text, cors_ok, final_url)."""
    if not _is_safe_https_url(url):
        return 0, "", False, url
    try:
        async with session.get(url, headers=PLAYER_HEADERS, allow_redirects=True) as resp:
            final_u = str(resp.url)
            if resp.status != 200:
                return resp.status, "", False, final_u
            if not _is_safe_https_url(final_u):
                return 403, "", False, final_u
            cors_ok = _is_cors_allowed(resp.headers)
            chunks = []
            total = 0
            async for chunk in resp.content.iter_chunked(16384):
                total += len(chunk)
                if total > MAX_MANIFEST_BYTES:
                    return 413, "", cors_ok, final_u
                chunks.append(chunk)
            return 200, b"".join(chunks).decode("utf-8", errors="replace"), cors_ok, final_u
    except (aiohttp.ClientSSLError, ssl.SSLError):
        return -1, "", False, url
    except Exception:
        return 0, "", False, url


async def _probe_segment_range(session: aiohttp.ClientSession, seg_url: str) -> tuple:
    """Probes a single media segment (.ts/.m4s) with Range: bytes=0-1023. Returns (verdict, reason)."""
    if not _is_safe_https_url(seg_url):
        return "bad", "seg_non_https"
    hdrs = dict(PLAYER_HEADERS)
    hdrs["Range"] = "bytes=0-1023"
    try:
        async with session.get(seg_url, headers=hdrs, allow_redirects=True) as resp:
            if resp.status in (200, 206):
                if not _is_safe_https_url(str(resp.url)):
                    return "bad", "seg_redirect_non_https"
                if _is_html_or_json_ct(resp.headers):
                    return "bad", "seg_html_or_json_ct"
                head = await resp.content.read(256)
                if not head:
                    return "bad", "seg_empty_body"
                low_head = head[:64].lstrip().lower()
                if low_head.startswith((b"<!doctype", b"<html", b"<?xml", b'{"error')):
                    return "bad", "seg_html_payload"
                return "ok", "seg_ok"
            if resp.status in (401, 403, 404, 410):
                return "bad", f"seg_http_{resp.status}"
            return "transient", f"seg_http_{resp.status}"
    except (aiohttp.ClientSSLError, ssl.SSLError):
        return "bad", "seg_ssl_error"
    except Exception:
        return "transient", "seg_net_error"


async def probe_stream(
    session: aiohttp.ClientSession,
    stream_url: str,
    item_type: str = "movie",
    category: str = "movies",
) -> tuple:
    """
    Deep stream probe for Smart TV readiness:
    - Enforces HTTPS + SSRF safety
    - For HLS (.m3u8): selects highest-bandwidth video variant, enforces category duration floor,
      and probes first + middle real media segments (.ts/.m4s).
    - For MP4 (.mp4): enforces category MB size floor + ISO BMFF 'ftyp' box header check.
    Returns (verdict, reason, cors_ok, is_ephemeral) where verdict is 'ok' | 'bad' | 'transient'.
    """
    u = (stream_url or "").strip()
    is_ephemeral = bool(_EPHEMERAL_RE.search(u))
    if not _is_safe_https_url(u):
        return "bad", "invalid_or_non_https_url", False, is_ephemeral

    low = u.lower()
    if any(tok in low for tok in _DECOY_TOKENS):
        return "bad", "decoy_token_in_url", False, is_ephemeral

    # --- MP4 Deep Check ---
    if ".mp4" in low and ".m3u8" not in low:
        min_bytes = _min_mp4_bytes_for(item_type, category)
        hdrs = dict(PLAYER_HEADERS)
        hdrs["Range"] = "bytes=0-1023"
        try:
            async with session.get(u, headers=hdrs, allow_redirects=True) as resp:
                if resp.status in (200, 206):
                    if not _is_safe_https_url(str(resp.url)):
                        return "bad", "mp4_redirect_non_https", False, is_ephemeral
                    if _is_html_or_json_ct(resp.headers):
                        return "bad", "mp4_html_ct", False, is_ephemeral
                    total_bytes = 0
                    cr = resp.headers.get("Content-Range") or ""
                    if "/" in cr:
                        try:
                            total_bytes = int(cr.split("/")[-1].strip())
                        except ValueError:
                            total_bytes = 0
                    if total_bytes <= 0:
                        try:
                            total_bytes = int(resp.headers.get("Content-Length") or "0")
                        except ValueError:
                            total_bytes = 0
                    if 0 < total_bytes < min_bytes:
                        return "bad", f"mp4_too_small:{total_bytes // (1024 * 1024)}MB", False, is_ephemeral
                    head = await resp.content.read(1024)
                    if len(head) < 12 or b"ftyp" not in head[:32]:
                        return "bad", "mp4_missing_ftyp", False, is_ephemeral
                    cors_ok = _is_cors_allowed(resp.headers)
                    return "ok", f"mp4_ok:{total_bytes // (1024 * 1024)}MB", cors_ok, is_ephemeral
                if resp.status in (401, 403, 404, 410):
                    return "bad", f"mp4_http_{resp.status}", False, is_ephemeral
                return "transient", f"mp4_http_{resp.status}", False, is_ephemeral
        except (aiohttp.ClientSSLError, ssl.SSLError):
            return "bad", "mp4_ssl_error", False, is_ephemeral
        except Exception:
            return "transient", "mp4_net_error", False, is_ephemeral

    # --- HLS (.m3u8) Deep Check ---
    status, body, cors_ok, final_u = await _fetch_text_capped(session, u)
    if status in (-1, 401, 403, 404, 410):
        return "bad", f"manifest_http_{status}", False, is_ephemeral
    if status != 200:
        return "transient", f"manifest_http_{status}", False, is_ephemeral
    if "#EXTM3U" not in body:
        return "bad", "not_m3u8", False, is_ephemeral
    if any(tok in body.lower() for tok in _DECOY_TOKENS):
        return "bad", "decoy_in_manifest", False, is_ephemeral

    media_body = body
    media_url = final_u
    final_cors = cors_ok

    if "#EXT-X-STREAM-INF" in body:
        variant_url = _select_best_hls_variant(body, final_u)
        if not variant_url:
            return "bad", "empty_master_variants", False, is_ephemeral
        v_status, v_body, v_cors, v_final = await _fetch_text_capped(session, variant_url)
        if v_status in (-1, 401, 403, 404, 410):
            return "bad", f"variant_http_{v_status}", False, is_ephemeral
        if v_status != 200:
            return "transient", f"variant_http_{v_status}", False, is_ephemeral
        if "#EXTM3U" not in v_body:
            return "bad", "variant_not_m3u8", False, is_ephemeral
        if any(tok in v_body.lower() for tok in _DECOY_TOKENS):
            return "bad", "decoy_in_variant", False, is_ephemeral
        media_body = v_body
        media_url = v_final
        final_cors = bool(cors_ok and v_cors)

    min_sec = _min_duration_for(item_type, category)
    dur_sec, segments = _parse_m3u8_duration_and_segments(media_body, media_url)
    if dur_sec < min_sec:
        return "bad", f"too_short:{int(dur_sec)}s<{min_sec}s", False, is_ephemeral
    if not segments:
        return "bad", "no_media_segments", False, is_ephemeral

    # Probe first and middle real media segments (.ts / .m4s)
    probe_targets = [segments[0]]
    if len(segments) >= 3:
        mid_seg = segments[len(segments) // 2]
        if mid_seg != segments[0]:
            probe_targets.append(mid_seg)

    for seg_u in probe_targets:
        seg_verdict, seg_reason = await _probe_segment_range(session, seg_u)
        if seg_verdict == "bad":
            return "bad", seg_reason, False, is_ephemeral
        if seg_verdict == "transient":
            return "transient", seg_reason, final_cors, is_ephemeral

    return "ok", f"hls_ok:{int(dur_sec)}s:{len(segments)}segs", final_cors, is_ephemeral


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


def load_quarantine(path: str = QUARANTINE_FILE) -> dict:
    state = {
        "movie_cursor": 0,
        "series_cursor": 0,
        "urls": {},
        "stats": {},
    }
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception as exc:
            print(f"[WARN] Could not read {path}: {exc}", flush=True)
    if not isinstance(state.get("urls"), dict):
        state["urls"] = {}

    # Prune expired quarantine entries
    now_ts = int(time.time())
    state["urls"] = {
        u: meta
        for u, meta in state["urls"].items()
        if isinstance(meta, dict) and int(meta.get("expires_at") or 0) > now_ts
    }
    return state


def save_quarantine(q_state: dict, path: str = QUARANTINE_FILE):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    q_state["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _atomic_write_text(path, json.dumps(q_state, ensure_ascii=False, indent=2))


def _record_quarantine(q_urls: dict, url: str, reason: str, title: str = ""):
    now_ts = int(time.time())
    q_urls[url] = {
        "reason": reason,
        "title": (title or "")[:80],
        "quarantined_at": now_ts,
        "expires_at": now_ts + QUARANTINE_TTL_SEC,
    }


def load_unified_docs(docs_dir: str) -> tuple:
    movies = []
    series = []
    shard_matches = []
    for sp in glob.glob(os.path.join(docs_dir, "movies_p*.json")):
        m = _SHARD_RE.match(os.path.basename(sp))
        if m:
            shard_matches.append((int(m.group(1)), sp))
    for _, sp in sorted(shard_matches, key=lambda x: x[0]):
        with open(sp, "r", encoding="utf-8") as f:
            data = json.load(f)
        for mv in data.get("movies", []):
            if isinstance(mv, dict):
                movies.append(mv)

    cat_path = os.path.join(docs_dir, "catalog.json")
    if os.path.exists(cat_path):
        with open(cat_path, "r", encoding="utf-8") as f:
            cat_data = json.load(f)
        if isinstance(cat_data, list):
            series = [s for s in cat_data if isinstance(s, dict)]
    return movies, series


def _relabel_mirrors(streams: list) -> list:
    for idx, st in enumerate(streams):
        st["label"] = "ქართული" if idx == 0 else f"სერვერი {idx + 1}"
    return streams


def _sweep_movie_with_quarantine(mv: dict, q_urls: dict) -> tuple:
    """Filters out already-quarantined mirrors; returns (kept_movie_or_None, changed_bool)."""
    orig_primary = (mv.get("stream_url") or "").strip()
    raw_streams = list(mv.get("streams") or [])
    if not raw_streams and orig_primary:
        raw_streams = [{"lang": "GEO", "label": "ქართული", "url": orig_primary, "cors": bool(mv.get("cors", False))}]

    healthy = [
        dict(st)
        for st in raw_streams
        if isinstance(st, dict)
        and (st.get("url") or "").strip()
        and (st.get("url") or "").strip() not in q_urls
    ]
    if not healthy:
        return None, True

    changed = len(healthy) != len(raw_streams) or healthy[0]["url"].strip() != orig_primary
    if changed:
        mv = dict(mv)
        healthy.sort(key=lambda s: (0 if s.get("cors") else 1))
        mv["streams"] = _relabel_mirrors(healthy)
        mv["stream_url"] = healthy[0]["url"].strip()
        mv["cors"] = bool(healthy[0].get("cors", False))
    return mv, changed


async def verify_catalog(docs_dir: str = DOCS_DIR, quarantine_file: str = QUARANTINE_FILE) -> int:
    """
    Post-merge health & real-segment verifier with rolling cursor and quarantine.json.
    Returns: 0 = success, 1 = error, 2 = Drop Guard abort.
    """
    out_dir = _sanitize_rel_dir(docs_dir, "docs")
    if not os.path.isdir(out_dir):
        print(f"[WARN] Output directory not found: {out_dir}", flush=True)
        return 0

    movies, series = load_unified_docs(out_dir)
    orig_movie_cnt = len(movies)
    orig_series_cnt = len(series)
    if orig_movie_cnt == 0 and orig_series_cnt == 0:
        print("[INFO] Catalog is empty — nothing to verify.", flush=True)
        return 0

    q_state = load_quarantine(quarantine_file)
    q_urls = q_state["urls"]

    # Step 1: Instant sweep against active quarantine.json (0 network calls)
    swept_movies = []
    quarantined_hits = 0
    promoted_mirrors = 0
    changed_any = False

    for mv in movies:
        kept, ch = _sweep_movie_with_quarantine(mv, q_urls)
        if kept is None:
            quarantined_hits += 1
            changed_any = True
        else:
            if ch:
                promoted_mirrors += 1
                changed_any = True
            swept_movies.append(kept)

    swept_series = []
    quarantined_eps = 0
    for ser in series:
        seasons = ser.get("seasons")
        if not isinstance(seasons, dict):
            continue
        new_seasons = {}
        ser_changed = False
        for sk, eps in seasons.items():
            if not isinstance(eps, list):
                continue
            kept_eps = []
            for ep in eps:
                if not isinstance(ep, dict):
                    continue
                eu = (ep.get("stream_url") or "").strip()
                if eu in q_urls:
                    quarantined_eps += 1
                    ser_changed = True
                else:
                    kept_eps.append(ep)
            if kept_eps:
                new_seasons[str(sk)] = kept_eps
        if new_seasons:
            if ser_changed:
                ser = dict(ser)
                ser["seasons"] = new_seasons
                changed_any = True
            swept_series.append(ser)
        else:
            changed_any = True

    # Step 2: Rolling-cursor deep segment probe via aiohttp
    timeout_cfg = aiohttp.ClientTimeout(total=12, connect=6)
    connector = aiohttp.TCPConnector(limit=max(16, VERIFY_CONCURRENCY * 2))
    sem = asyncio.Semaphore(VERIFY_CONCURRENCY)

    probed_movies = 0
    newly_quarantined_m = 0
    newly_promoted_m = 0
    probed_eps = 0
    newly_quarantined_ep = 0

    async with aiohttp.ClientSession(timeout=timeout_cfg, connector=connector) as session:
        # 2a. Probe movie batch
        if swept_movies and VERIFY_MOVIE_BATCH > 0:
            total_m = len(swept_movies)
            m_cur = int(q_state.get("movie_cursor") or 0)
            if m_cur < 0 or m_cur >= total_m:
                m_cur = 0
            m_end = min(total_m, m_cur + VERIFY_MOVIE_BATCH)
            batch_indices = list(range(m_cur, m_end))

            async def _verify_one_movie(idx: int):
                mv = swept_movies[idx]
                title = mv.get("title_ka") or mv.get("title_en") or ""
                cat = mv.get("category") or "movies"
                streams = list(mv.get("streams") or [])
                if not streams and mv.get("stream_url"):
                    streams = [{"lang": "GEO", "label": "ქართული", "url": mv["stream_url"], "cors": bool(mv.get("cors", False))}]

                healthy_streams = []
                bad_urls = []
                found_good_primary = False
                for s_i, st in enumerate(streams):
                    su = (st.get("url") or "").strip()
                    if not su:
                        continue
                    if found_good_primary:
                        # Keep remaining backup mirrors untouched once primary is verified
                        healthy_streams.append(dict(st))
                        continue
                    async with sem:
                        verdict, reason, cors_ok, _ = await probe_stream(session, su, "movie", cat)
                    if verdict == "ok":
                        copy_st = dict(st)
                        copy_st["cors"] = bool(cors_ok)
                        healthy_streams.append(copy_st)
                        found_good_primary = True
                    elif verdict == "transient":
                        healthy_streams.append(dict(st))
                        found_good_primary = True
                    else:
                        bad_urls.append((su, reason))
                return idx, title, healthy_streams, bad_urls

            results = await asyncio.gather(*(_verify_one_movie(i) for i in batch_indices))
            drop_movie_indices = set()
            for idx, title, healthy_streams, bad_urls in results:
                probed_movies += 1
                for bu, breason in bad_urls:
                    _record_quarantine(q_urls, bu, breason, title)
                    newly_quarantined_m += 1
                if not healthy_streams:
                    drop_movie_indices.add(idx)
                    changed_any = True
                elif bad_urls:
                    mv = dict(swept_movies[idx])
                    healthy_streams.sort(key=lambda s: (0 if s.get("cors") else 1))
                    mv["streams"] = _relabel_mirrors(healthy_streams)
                    mv["stream_url"] = healthy_streams[0]["url"].strip()
                    mv["cors"] = bool(healthy_streams[0].get("cors", False))
                    swept_movies[idx] = mv
                    newly_promoted_m += 1
                    changed_any = True
                else:
                    # Sync updated cors flag if probe confirmed change
                    new_cors = bool(healthy_streams[0].get("cors", False))
                    if bool(swept_movies[idx].get("cors", False)) != new_cors:
                        mv = dict(swept_movies[idx])
                        mv["cors"] = new_cors
                        mv["streams"] = _relabel_mirrors(healthy_streams)
                        swept_movies[idx] = mv
                        changed_any = True

            if drop_movie_indices:
                swept_movies = [m for i, m in enumerate(swept_movies) if i not in drop_movie_indices]
            next_m_cur = m_end - len(drop_movie_indices)
            q_state["movie_cursor"] = next_m_cur if 0 <= next_m_cur < len(swept_movies) else 0

        # 2b. Probe series batch (first + last episode of each season)
        if swept_series and VERIFY_SERIES_BATCH > 0:
            total_s = len(swept_series)
            s_cur = int(q_state.get("series_cursor") or 0)
            if s_cur < 0 or s_cur >= total_s:
                s_cur = 0
            s_end = min(total_s, s_cur + VERIFY_SERIES_BATCH)
            s_indices = list(range(s_cur, s_end))

            drop_series_indices = set()
            for s_idx in s_indices:
                ser = swept_series[s_idx]
                title = ser.get("title_ka") or ser.get("title_en") or ""
                cat = ser.get("category") or "series"
                seasons = ser.get("seasons") or {}
                new_seasons = {}
                ser_changed = False

                for sk, eps in seasons.items():
                    if not isinstance(eps, list) or not eps:
                        continue
                    # Probe first and last episode of each season to keep cycle fast
                    check_positions = {0, len(eps) - 1}
                    kept_eps = []
                    for pos, ep in enumerate(eps):
                        eu = (ep.get("stream_url") or "").strip()
                        if pos not in check_positions:
                            kept_eps.append(ep)
                            continue
                        async with sem:
                            verdict, reason, cors_ok, _ = await probe_stream(session, eu, "series", cat)
                        probed_eps += 1
                        if verdict == "bad":
                            _record_quarantine(q_urls, eu, reason, f"{title} S{sk}E{ep.get('episode')}")
                            newly_quarantined_ep += 1
                            ser_changed = True
                        else:
                            ep_copy = dict(ep)
                            if verdict == "ok" and bool(ep_copy.get("cors", False)) != bool(cors_ok):
                                ep_copy["cors"] = bool(cors_ok)
                                ser_changed = True
                            kept_eps.append(ep_copy)
                    if kept_eps:
                        new_seasons[str(sk)] = kept_eps

                if not new_seasons:
                    drop_series_indices.add(s_idx)
                    changed_any = True
                elif ser_changed:
                    ser_copy = dict(ser)
                    ser_copy["seasons"] = new_seasons
                    all_c = [bool(e.get("cors", False)) for eps in new_seasons.values() for e in eps]
                    ser_copy["cors"] = bool(all_c and all(all_c))
                    swept_series[s_idx] = ser_copy
                    changed_any = True

            if drop_series_indices:
                swept_series = [s for i, s in enumerate(swept_series) if i not in drop_series_indices]
            next_s_cur = s_end - len(drop_series_indices)
            q_state["series_cursor"] = next_s_cur if 0 <= next_s_cur < len(swept_series) else 0

    q_state["stats"] = {
        "quarantined_urls_total": len(q_urls),
        "last_probed_movies": probed_movies,
        "last_probed_episodes": probed_eps,
        "last_newly_quarantined_movies": newly_quarantined_m,
        "last_newly_quarantined_episodes": newly_quarantined_ep,
        "last_promoted_mirrors": promoted_mirrors + newly_promoted_m,
    }
    save_quarantine(q_state, quarantine_file)

    # Drop Guard before rewriting docs/
    if not ALLOW_SHRINK:
        if orig_movie_cnt >= 50:
            drop_m = (orig_movie_cnt - len(swept_movies)) / float(orig_movie_cnt)
            if drop_m > MAX_DROP_RATIO:
                print(
                    f"[ABORT][VERIFY_DROP_GUARD] movies dropped by {drop_m * 100:.1f}% "
                    f"({orig_movie_cnt} -> {len(swept_movies)}). Leaving {out_dir}/ untouched.",
                    flush=True,
                )
                return 2
        if orig_series_cnt >= 10:
            drop_s = (orig_series_cnt - len(swept_series)) / float(orig_series_cnt)
            if drop_s > MAX_DROP_RATIO:
                print(
                    f"[ABORT][VERIFY_DROP_GUARD] series dropped by {drop_s * 100:.1f}% "
                    f"({orig_series_cnt} -> {len(swept_series)}). Leaving {out_dir}/ untouched.",
                    flush=True,
                )
                return 2

    if not changed_any:
        print(
            f"[VERIFY_OK] Probed {probed_movies} movies + {probed_eps} episodes | "
            f"0 catalog changes | active quarantine={len(q_urls)} URLs",
            flush=True,
        )
        return 0

    # Rewrite shards, catalog.json, and movies_index.json with matching content_hash
    chunks_meta = []
    shard_blobs = []
    genre_set = set()
    total_chunks = (len(swept_movies) + CHUNK_SIZE - 1) // CHUNK_SIZE if swept_movies else 0
    hasher = hashlib.sha256()

    for c_idx in range(total_chunks):
        shard_items = swept_movies[c_idx * CHUNK_SIZE : (c_idx + 1) * CHUNK_SIZE]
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

    for s in swept_series:
        for g in (s.get("genre") or "").split(","):
            gt = g.strip()
            if gt:
                genre_set.add(gt)

    sorted_genres = sorted(genre_set)
    catalog_bytes = json.dumps(swept_series, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    hasher.update(b"catalog.json")
    hasher.update(catalog_bytes)
    hasher.update(json.dumps(sorted_genres, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    content_hash = hasher.hexdigest()

    for shard_name, raw_bytes in shard_blobs:
        _atomic_write_bytes(os.path.join(out_dir, shard_name), raw_bytes)
    _atomic_write_bytes(os.path.join(out_dir, "catalog.json"), catalog_bytes)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_payload = {
        "updated_at": now_iso,
        "content_hash": content_hash,
        "total_movies": len(swept_movies),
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
        f"[VERIFY_DONE] Probed {probed_movies} movies + {probed_eps} eps | "
        f"movies: {orig_movie_cnt} -> {len(swept_movies)} (mirrors promoted: {promoted_mirrors + newly_promoted_m}) | "
        f"series: {orig_series_cnt} -> {len(swept_series)} (eps quarantined: {quarantined_eps + newly_quarantined_ep}) | "
        f"active quarantine={len(q_urls)} URLs (hash={content_hash[:12]})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(verify_catalog()))