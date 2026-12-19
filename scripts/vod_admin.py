import glob
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOST = "127.0.0.1"
PORT = int(os.environ.get("VOD_ADMIN_PORT", "8090"))
ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
PROFILES_DIR = os.path.join(ROOT_DIR, "profiles")
MANUAL_PROFILE_PATH = os.path.join(PROFILES_DIR, "00_manual.json")
MANUAL_DIR = os.path.join(ROOT_DIR, "raw_sources", "manual")
ADMIN_CONFIG_PATH = os.path.join(ROOT_DIR, "logs", "admin_config.json")
PLAYER_ORIGIN = os.environ.get("PLAYER_ORIGIN", "https://msx.ottgeo.net").strip().rstrip("/")
_PLAYER_ORIGIN_HOST = (urlparse(PLAYER_ORIGIN).hostname or PLAYER_ORIGIN).lower()
CHUNK_SIZE = 1000
_SHARD_RE = re.compile(r"^movies_p(\d+)\.json$")
_DATA_LOCK = threading.Lock()

_TMDB_GENRE_KA = {
    28: "მძაფრსიუჟეტიანი",
    12: "სათავგადასავლო",
    16: "ანიმაცია",
    35: "კომედია",
    80: "კრიმინალური",
    99: "დოკუმენტური",
    18: "დრამა",
    10751: "საოჯახო",
    14: "ფანტასტიკა",
    36: "ისტორიული",
    27: "საშინელებათა",
    10402: "მუსიკალური",
    9648: "დეტექტივი",
    10749: "მელოდრამა",
    878: "ფანტასტიკა",
    10770: "დრამა",
    53: "თრილერი",
    10752: "საომარი",
    37: "ვესტერნი",
    10759: "მძაფრსიუჟეტიანი",
    10762: "საოჯახო",
    10765: "ფანტასტიკა",
    10768: "საომარი",
}


def _atomic_write_text(path: str, text: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def ensure_manual_profile():
    """Creates profiles/00_manual.json (priority=0, manual=true) and raw_sources/manual/ if missing."""
    os.makedirs(PROFILES_DIR, exist_ok=True)
    os.makedirs(MANUAL_DIR, exist_ok=True)
    if not os.path.exists(MANUAL_PROFILE_PATH):
        cfg = {
            "name": "manual",
            "priority": 0,
            "enabled": True,
            "manual": True,
            "docs_dir": "raw_sources/manual",
        }
        _atomic_write_text(MANUAL_PROFILE_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
    else:
        try:
            with open(MANUAL_PROFILE_PATH, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict) and int(cfg.get("priority", 1)) > 0:
                cfg["priority"] = 0
                _atomic_write_text(MANUAL_PROFILE_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
        except Exception:
            pass


def get_tmdb_key() -> str:
    env_k = os.environ.get("TMDB_API_KEY", "").strip()
    if env_k:
        return env_k
    if os.path.exists(ADMIN_CONFIG_PATH):
        try:
            with open(ADMIN_CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                return str(cfg.get("tmdb_api_key") or "").strip()
        except Exception:
            pass
    return ""


def save_tmdb_key(key_val: str):
    clean = (key_val or "").strip()
    cfg = {}
    if os.path.exists(ADMIN_CONFIG_PATH):
        try:
            with open(ADMIN_CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            pass
    cfg["tmdb_api_key"] = clean
    _atomic_write_text(ADMIN_CONFIG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))


def _tmdb_get_json(endpoint: str, params: dict = None) -> dict:
    key = get_tmdb_key()
    if not key:
        raise ValueError("ჯერ შეიყვანეთ უფასო TMDB API გასაღები (ზედა ღილაკი „TMDB გასაღები“)")
    q = dict(params or {})
    headers = {"Accept": "application/json", "User-Agent": "OTTGEO-VOD-Admin/1.0"}
    # Support both v3 API Key (32 hex chars) and v4 Bearer Read Access Token (JWT)
    if len(key) > 60 and "." in key:
        headers["Authorization"] = f"Bearer {key}"
    else:
        q["api_key"] = key
    url = f"https://api.themoviedb.org/3{endpoint}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ValueError("TMDB API გასაღები არასწორია (HTTP 401) — შეამოწმეთ გასაღები")
        raise ValueError(f"TMDB HTTP შეცდომა: {e.code}")
    except Exception as e:
        raise ValueError(f"TMDB კავშირის შეცდომა: {e}")


def tmdb_search(query: str, media_type: str = "movie") -> list:
    q = (query or "").strip()
    if not q:
        raise ValueError("ჩაწერეთ ფილმის ან სერიალის სათაური საძიებლად")
    ep = "/search/tv" if media_type == "tv" else "/search/movie"
    data = _tmdb_get_json(ep, {"query": q, "language": "ka-GE", "include_adult": "false"})
    results = data.get("results") or []
    out = []
    for item in results[:8]:
        title = (item.get("title") or item.get("name") or "").strip()
        orig = (item.get("original_title") or item.get("original_name") or "").strip()
        rel = (item.get("release_date") or item.get("first_air_date") or "").strip()
        year = rel[:4] if len(rel) >= 4 else ""
        poster_path = item.get("poster_path") or ""
        rating = item.get("vote_average")
        out.append({
            "tmdb_id": item.get("id"),
            "title": title or orig,
            "original_title": orig,
            "year": year,
            "rating": f"{float(rating):.1f}" if rating else "",
            "poster": f"https://image.tmdb.org/t/p/w200{poster_path}" if poster_path else "",
        })
    return out


def _map_tmdb_genres_and_category(genres_list: list, orig_lang: str, media_type: str) -> tuple:
    ka_genres = []
    genre_ids = set()
    for g in (genres_list or []):
        gid = g.get("id")
        if gid is not None:
            genre_ids.add(int(gid))
        mapped = _TMDB_GENRE_KA.get(gid) or (g.get("name") or "").strip()
        if mapped and mapped not in ka_genres:
            ka_genres.append(mapped)

    is_animation = 16 in genre_ids
    is_jp = (orig_lang or "").strip().lower() == "ja"
    if is_animation and is_jp:
        cat = "anime"
        if "ანიმე" not in ka_genres:
            ka_genres.insert(0, "ანიმე")
    elif is_animation:
        cat = "animations"
    else:
        cat = "series" if media_type == "tv" else "movies"
    return ", ".join(ka_genres[:4]), cat


def tmdb_get_details(tmdb_id: int, media_type: str = "movie") -> dict:
    ep = f"/tv/{int(tmdb_id)}" if media_type == "tv" else f"/movie/{int(tmdb_id)}"
    ka = _tmdb_get_json(ep, {"language": "ka-GE", "append_to_response": "credits"})
    en = {}
    if not (ka.get("overview") or "").strip() or not (ka.get("title") or ka.get("name")):
        try:
            en = _tmdb_get_json(ep, {"language": "en-US"})
        except Exception:
            en = {}

    title_ka = (ka.get("title") or ka.get("name") or en.get("title") or en.get("name") or "").strip()
    title_en = (
        en.get("title")
        or en.get("name")
        or ka.get("original_title")
        or ka.get("original_name")
        or ""
    ).strip()
    rel = (ka.get("release_date") or ka.get("first_air_date") or "").strip()
    year = rel[:4] if len(rel) >= 4 else ""
    rating = ka.get("vote_average")
    rating_str = f"{float(rating):.1f}" if rating else ""
    poster_path = ka.get("poster_path") or en.get("poster_path") or ""
    poster = f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else ""
    desc = (ka.get("overview") or en.get("overview") or "").strip()[:500]

    genre_str, category = _map_tmdb_genres_and_category(
        ka.get("genres") or en.get("genres") or [],
        ka.get("original_language") or "",
        media_type,
    )

    credits = ka.get("credits") or {}
    actors = [
        (c.get("name") or "").strip()
        for c in (credits.get("cast") or [])[:8]
        if (c.get("name") or "").strip()
    ]
    directors = [
        (c.get("name") or "").strip()
        for c in (credits.get("crew") or [])
        if c.get("job") == "Director" and (c.get("name") or "").strip()
    ]
    if not directors and media_type == "tv":
        directors = [
            (c.get("name") or "").strip()
            for c in (ka.get("created_by") or [])
            if (c.get("name") or "").strip()
        ]

    return {
        "title_ka": title_ka,
        "title_en": title_en,
        "year": year,
        "rating": rating_str,
        "genre": genre_str,
        "category": category,
        "director": ", ".join(directors[:3]),
        "actors": ", ".join(actors),
        "poster": poster,
        "description": desc,
    }


def _is_safe_https_url(u: str) -> bool:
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
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    except ValueError:
        pass
    return True


def _resolve_is_public(hostname: str) -> bool:
    try:
        infos = socket.getaddrinfo(hostname, None)
        if not infos:
            return False
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        return True
    except Exception:
        return False


_PATH_EXP_RE = re.compile(r":(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])([01]\d|2[0-3])(?:\b|/)")
_QUERY_EXP_RE = re.compile(r"[?&](?:expires?|exp)=(\d{9,13})(?:&|$)", re.IGNORECASE)
_HTML_PAGE_RE = re.compile(r"\.(?:html?|php)(?:[?#]|$)", re.IGNORECASE)


def _check_url_token_warning(u: str) -> str:
    now_s = int(time.time())
    m = _PATH_EXP_RE.search(u)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), tzinfo=timezone.utc)
            if int(dt.timestamp()) <= now_s:
                return "ვადაგასული ტოკენი ბმულში"
            return "დროებითი ტოკენი ბმულში (მალე გაუვა ვადა)"
        except ValueError:
            pass
    qm = _QUERY_EXP_RE.search(u)
    if qm:
        try:
            exp_val = int(qm.group(1))
            if exp_val > 10_000_000_000:
                exp_val = exp_val // 1000
            if 1_500_000_000 <= exp_val <= now_s:
                return "ვადაგასული ტოკენი ბმულში"
            if exp_val > now_s:
                return "დროებითი ტოკენი ბმულში"
        except ValueError:
            pass
    return ""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforces HTTPS-only + public-IP SSRF checks on every redirect hop (max 5 hops)."""
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_safe_https_url(resolved):
            raise urllib.error.URLError("SSRF_BLOCKED_REDIRECT_SCHEME")
        rhost = (urlparse(resolved).hostname or "").strip().lower()
        if not _resolve_is_public(rhost):
            raise urllib.error.URLError("SSRF_BLOCKED_REDIRECT_HOST")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _validate_stream_payload(url_low: str, content_type: str, sample: bytes) -> str:
    """Returns Georgian error reason if HTTP 200/206 payload is actually an HTML error page or invalid HLS/MP4."""
    ct_low = (content_type or "").lower()
    head_txt = (sample or b"")[:512].lstrip().lower()
    if "text/html" in ct_low or head_txt.startswith(b"<!doctype") or head_txt.startswith(b"<html") or b"<head>" in head_txt:
        return "HTML გვერდია ვიდეოს ნაცვლად (დაბლოკილია ან 404)"
    if ".m3u8" in url_low or "mpegurl" in ct_low:
        if b"#extm3u" not in (sample or b"")[:2048].lower():
            return "არასწორი HLS (.m3u8) მანიფესტი (#EXTM3U აკლია)"
    elif ".mp4" in url_low:
        if "text/" in ct_low or "application/json" in ct_low:
            return f"MP4-ის ნაცვლად დაბრუნდა {content_type}"
    return ""


_HLS_MAP_URI_RE = re.compile(r'#EXT-X-MAP:[^\n]*URI="([^"]+)"', re.IGNORECASE)


def _extract_hls_targets(playlist_url: str, text: str) -> dict:
    """Parses HLS manifest text to extract variant playlist URL (if master), init map URI, and first media segment."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    low = (text or "").lower()
    is_master = "#ext-x-stream-inf" in low
    is_fmp4 = ("#ext-x-map:" in low) or (".m4s" in low)
    is_v7 = "#ext-x-version:7" in low

    variant_url = ""
    if is_master:
        expect_uri = False
        for ln in lines:
            if ln.upper().startswith("#EXT-X-STREAM-INF"):
                expect_uri = True
                continue
            if expect_uri and not ln.startswith("#"):
                variant_url = urllib.parse.urljoin(playlist_url, ln)
                break

    map_url = ""
    m_map = _HLS_MAP_URI_RE.search(text or "")
    if m_map:
        map_url = urllib.parse.urljoin(playlist_url, m_map.group(1).strip())

    seg_url = ""
    if not is_master:
        for ln in lines:
            if not ln.startswith("#"):
                seg_url = urllib.parse.urljoin(playlist_url, ln)
                break

    return {
        "is_master": is_master,
        "is_fmp4": is_fmp4,
        "is_v7": is_v7,
        "variant_url": variant_url,
        "map_url": map_url,
        "seg_url": seg_url,
    }


def _probe_hls_deep_segment(
    playlist_url: str,
    manifest_bytes: bytes,
    manifest_cors: bool,
    base_headers: dict,
    timeout: int = 6,
    _depth: int = 0,
) -> dict:
    """Verifies real HLS playback readiness by probing variant playlist (if master), #EXT-X-MAP init.mp4, and first .ts/.m4s segment."""
    text = (manifest_bytes or b"").decode("utf-8", errors="ignore")
    info = _extract_hls_targets(playlist_url, text)
    use_origin = bool(manifest_cors)

    def _fetch_piece(target_url: str, is_segment: bool):
        if not _is_safe_https_url(target_url):
            return None, "არასწორი HTTPS სეგმენტის ბმული"
        thost = (urlparse(target_url).hostname or "").strip().lower()
        if not _resolve_is_public(thost):
            return None, "სეგმენტის ჰოსტი არასაჯაროა"
        hdrs = dict(base_headers)
        if use_origin:
            hdrs["Origin"] = PLAYER_ORIGIN
        if is_segment:
            hdrs["Range"] = "bytes=0-2047"
        req = urllib.request.Request(target_url, headers=hdrs, method="GET")
        try:
            with _SAFE_OPENER.open(req, timeout=timeout) as r:
                st = getattr(r, "status", 200)
                acao = (r.headers.get("Access-Control-Allow-Origin") or "").strip().lower()
                c_ok = acao == "*" or (_PLAYER_ORIGIN_HOST and _PLAYER_ORIGIN_HOST in acao)
                ct = (r.headers.get("Content-Type") or "").strip()
                data = r.read(32768 if not is_segment else 2048)
                final_u = r.geturl() or target_url
                return {"status": st, "cors": bool(c_ok), "ct": ct, "data": data, "url": final_u}, ""
        except urllib.error.HTTPError as he:
            return None, f"HTTP {he.code}"
        except Exception as exc:
            return None, f"კავშირის შეცდომა ({exc})"

    # If master playlist, follow first variant playlist (depth capped at 1)
    if info["is_master"]:
        if _depth >= 1 or not info["variant_url"]:
            return {"ok": False, "cors": False, "message": "ცარიელი Master HLS ფლეილისტი (ვარიანტი ვერ მოიძებნა)"}
        vres, verr = _fetch_piece(info["variant_url"], is_segment=False)
        if verr or not vres:
            return {"ok": False, "cors": False, "message": f"HLS ვარიანტის ფლეილისტი მიუწვდომელია: {verr}"}
        v_err = _validate_stream_payload(vres["url"].lower(), vres["ct"], vres["data"])
        if v_err:
            return {"ok": False, "cors": False, "message": f"HLS ვარიანტის შეცდომა: {v_err}"}
        return _probe_hls_deep_segment(
            vres["url"], vres["data"], bool(manifest_cors and vres["cors"]), base_headers, timeout=timeout, _depth=_depth + 1
        )

    targets = []
    if info["map_url"]:
        targets.append(("init.mp4", info["map_url"]))
    if info["seg_url"]:
        seg_label = os.path.basename(urlparse(info["seg_url"]).path) or "სეგმენტი"
        targets.append((seg_label, info["seg_url"]))
    if not targets:
        return {"ok": False, "cors": False, "message": "ცარიელი HLS ფლეილისტი (სეგმენტები არ არის)"}

    seg_cors_all = bool(manifest_cors)
    for label, turl in targets:
        sres, serr = _fetch_piece(turl, is_segment=True)
        if serr or not sres:
            return {"ok": False, "cors": False, "message": f"სეგმენტი ({label}) დაბლოკილია/მიუწვდომელია: {serr}"}
        if sres["status"] not in (200, 206):
            return {"ok": False, "cors": False, "message": f"სეგმენტი ({label}) დააბრუნა HTTP {sres['status']}"}
        ct_low = sres["ct"].lower()
        head = sres["data"][:256].lstrip().lower()
        if (
            "text/html" in ct_low
            or "application/json" in ct_low
            or head.startswith(b"<!doctype")
            or head.startswith(b"<html")
            or not sres["data"]
        ):
            return {"ok": False, "cors": False, "message": f"სეგმენტის ({label}) ნაცვლად დაბრუნდა HTML/ცარიელი პასუხი"}
        if not sres["cors"]:
            seg_cors_all = False

    if info["is_fmp4"] and not seg_cors_all:
        return {
            "ok": False,
            "cors": False,
            "message": "HLS v7 fMP4 (.m4s) სეგმენტს CORS არ აქვს — არ დაუკრავს არც ბრაუზერში, არც Smart TV-ზე",
        }

    fmt_tag = "HLS v7 fMP4" if info["is_fmp4"] else "HLS.js"
    return {
        "ok": True,
        "cors": seg_cors_all,
        "fmp4": info["is_fmp4"],
        "message": (
            f"სეგმენტი OK • CORS OK ({fmt_tag})"
            if seg_cors_all
            else f"სეგმენტი OK • Native / Android (სეგმენტზე CORS არ არის)"
        ),
    }


def probe_stream_url(url: str, timeout: int = 7) -> dict:
    """Two-step stream probe with SSRF redirect protection & body/manifest validation."""
    u = (url or "").strip()
    if not _is_safe_https_url(u):
        return {"ok": False, "status": 0, "cors": False, "message": "ბმული უნდა იყოს ვალიდური HTTPS URL"}
    low = u.lower()
    if _HTML_PAGE_RE.search(low) and ".m3u8" not in low and ".mp4" not in low:
        return {"ok": False, "status": 0, "cors": False, "message": "ეს HTML გვერდია და არა პირდაპირი .m3u8/.mp4 სტრიმი"}
    host = (urlparse(u).hostname or "").strip().lower()
    if not _resolve_is_public(host):
        return {"ok": False, "status": 0, "cors": False, "message": "არასაჯარო ან მიუწვდომელი ჰოსტი"}

    token_warn = _check_url_token_warning(u)
    if token_warn.startswith("ვადაგასული"):
        return {"ok": False, "status": 0, "cors": False, "message": token_warn}
    warn_suffix = f" • ⚠ {token_warn}" if token_warn else ""

    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    }
    if ".mp4" in low and ".m3u8" not in low:
        base_headers["Range"] = "bytes=0-1023"

    hdrs_origin = dict(base_headers)
    hdrs_origin["Origin"] = PLAYER_ORIGIN
    req1 = urllib.request.Request(u, headers=hdrs_origin, method="GET")
    first_http_err = None
    try:
        with _SAFE_OPENER.open(req1, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            acao = (resp.headers.get("Access-Control-Allow-Origin") or "").strip().lower()
            cors_ok = acao == "*" or (_PLAYER_ORIGIN_HOST and _PLAYER_ORIGIN_HOST in acao)
            ct = (resp.headers.get("Content-Type") or "").strip()
            is_hls_resp = (".m3u8" in low) or ("mpegurl" in ct.lower())
            sample = resp.read(32768 if is_hls_resp else 4096) if status in (200, 206) else b""
            body_err = _validate_stream_payload(low, ct, sample) if status in (200, 206) else ""
            if body_err:
                return {"ok": False, "status": status, "cors": bool(cors_ok), "content_type": ct, "message": body_err}
            if status in (200, 206) and is_hls_resp:
                final_u = resp.geturl() or u
                seg_res = _probe_hls_deep_segment(final_u, sample, bool(cors_ok), base_headers, timeout=max(4, timeout - 1))
                if not seg_res["ok"]:
                    return {"ok": False, "status": status, "cors": False, "content_type": ct, "message": seg_res["message"]}
                return {
                    "ok": True,
                    "status": status,
                    "cors": bool(seg_res["cors"]),
                    "content_type": ct,
                    "message": f"HTTP {status} • {seg_res['message']}{warn_suffix}",
                }
            return {
                "ok": status in (200, 206),
                "status": status,
                "cors": bool(cors_ok),
                "content_type": ct,
                "message": f"HTTP {status} • {'CORS OK (MP4)' if cors_ok else 'Native / Android (CORS გარეშე)'}{warn_suffix}",
            }
    except urllib.error.HTTPError as e:
        first_http_err = e.code
    except Exception as e:
        return {"ok": False, "status": 0, "cors": False, "message": f"კავშირის შეცდომა: {e}"}

    if first_http_err in (400, 401, 403, 405):
        req2 = urllib.request.Request(u, headers=base_headers, method="GET")
        try:
            with _SAFE_OPENER.open(req2, timeout=timeout) as resp2:
                status2 = getattr(resp2, "status", 200)
                ct2 = (resp2.headers.get("Content-Type") or "").strip()
                is_hls_resp2 = (".m3u8" in low) or ("mpegurl" in ct2.lower())
                sample2 = resp2.read(32768 if is_hls_resp2 else 4096) if status2 in (200, 206) else b""
                body_err2 = _validate_stream_payload(low, ct2, sample2) if status2 in (200, 206) else ""
                if body_err2:
                    return {"ok": False, "status": status2, "cors": False, "content_type": ct2, "message": body_err2}
                if status2 in (200, 206) and is_hls_resp2:
                    final_u2 = resp2.geturl() or u
                    seg_res2 = _probe_hls_deep_segment(final_u2, sample2, False, base_headers, timeout=max(4, timeout - 1))
                    if not seg_res2["ok"]:
                        return {"ok": False, "status": status2, "cors": False, "content_type": ct2, "message": seg_res2["message"]}
                    return {
                        "ok": True,
                        "status": status2,
                        "cors": False,
                        "content_type": ct2,
                        "message": f"HTTP {status2} • {seg_res2['message']}{warn_suffix}",
                    }
                if status2 in (200, 206):
                    return {
                        "ok": True,
                        "status": status2,
                        "cors": False,
                        "content_type": ct2,
                        "message": f"HTTP {status2} • Native / Android (CORS გარეშე){warn_suffix}",
                    }
        except urllib.error.HTTPError as e2:
            return {"ok": False, "status": e2.code, "cors": False, "message": f"HTTP შეცდომა: {e2.code}"}
        except Exception as e2:
            return {"ok": False, "status": 0, "cors": False, "message": f"კავშირის შეცდომა: {e2}"}

    return {"ok": False, "status": first_http_err or 0, "cors": False, "message": f"HTTP შეცდომა: {first_http_err}"}


def _stable_id(prefix: str, key_str: str, existing_id: str = "") -> str:
    clean = (existing_id or "").strip()
    if clean:
        return clean
    return f"{prefix}_{hashlib.sha1(key_str.encode('utf-8')).hexdigest()[:12]}"


def load_manual_catalog() -> tuple:
    ensure_manual_profile()
    movies = []
    shard_matches = []
    for sp in glob.glob(os.path.join(MANUAL_DIR, "movies_p*.json")):
        m = _SHARD_RE.match(os.path.basename(sp))
        if m:
            shard_matches.append((int(m.group(1)), sp))
    for _, sp in sorted(shard_matches, key=lambda x: x[0]):
        try:
            with open(sp, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            for mv in data.get("movies", []):
                if isinstance(mv, dict):
                    movies.append(mv)
        except Exception:
            pass

    series = []
    cat_path = os.path.join(MANUAL_DIR, "catalog.json")
    if os.path.exists(cat_path):
        try:
            with open(cat_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, list):
                series = [s for s in data if isinstance(s, dict)]
        except Exception:
            pass
    return movies, series


def save_manual_catalog(movies: list, series: list):
    ensure_manual_profile()
    total_chunks = (len(movies) + CHUNK_SIZE - 1) // CHUNK_SIZE if movies else 0
    active_shards = set()
    for c_idx in range(total_chunks):
        chunk = movies[c_idx * CHUNK_SIZE : (c_idx + 1) * CHUNK_SIZE]
        name = f"movies_p{c_idx + 1}.json"
        active_shards.add(name)
        payload = {"page": c_idx + 1, "count": len(chunk), "movies": chunk}
        _atomic_write_text(
            os.path.join(MANUAL_DIR, name),
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
    for sp in glob.glob(os.path.join(MANUAL_DIR, "movies_p*.json")):
        bn = os.path.basename(sp)
        if _SHARD_RE.match(bn) and bn not in active_shards:
            try:
                os.remove(sp)
            except Exception:
                pass
    _atomic_write_text(
        os.path.join(MANUAL_DIR, "catalog.json"),
        json.dumps(series, ensure_ascii=False, indent=2),
    )


def _clean_actors(val) -> list:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    return [x.strip() for x in str(val or "").split(",") if x.strip()]


def upsert_manual_item(payload: dict) -> dict:
    item_type = (payload.get("type") or "movie").strip().lower()
    title_ka = (payload.get("title_ka") or "").strip()
    title_en = (payload.get("title_en") or "").strip()
    if not title_ka and not title_en:
        raise ValueError("მიუთითეთ ქართული ან ინგლისური სათაური")

    year = str(payload.get("year") or "").strip()
    rating = str(payload.get("rating") or "").strip().replace(",", ".")
    genre = ", ".join(g.strip() for g in str(payload.get("genre") or "").split(",") if g.strip())
    actors = _clean_actors(payload.get("actors"))
    director = (payload.get("director") or "").strip()
    description = (payload.get("description") or "").strip()[:500]
    poster = (payload.get("poster") or "").strip()
    if poster and not _is_safe_https_url(poster):
        raise ValueError("პოსტერის ბმული უნდა იყოს ვალიდური HTTPS URL")
    quality = (payload.get("quality") or "FHD").strip().upper()
    if quality not in ("4K", "FHD", "HD"):
        quality = "FHD"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing_id = (payload.get("id") or "").strip()

    with _DATA_LOCK:
        movies, series = load_manual_catalog()

        if item_type == "movie":
            category = (payload.get("category") or "movies").strip().lower()
            if category not in ("movies", "animations", "anime"):
                category = "movies"
            _LANG_LABELS = {
                "GEO": "ქართული",
                "ENG": "ინგლისური",
                "RUS": "რუსული",
                "TUR": "თურქული",
                "JPN": "იაპონური",
                "SUB": "სუბტიტრები",
            }
            raw_streams = payload.get("streams") or []
            clean_streams = []
            seen_u = set()
            lang_counts = {}
            for st in raw_streams:
                u = (st.get("url") if isinstance(st, dict) else str(st or "")).strip()
                if not u:
                    continue
                if not _is_safe_https_url(u):
                    raise ValueError(f"არასწორი HTTPS სტრიმის ბმული: {u}")
                if u in seen_u:
                    continue
                seen_u.add(u)
                st_cors = bool(st.get("cors", False)) if isinstance(st, dict) else False
                st_lang = (st.get("lang") if isinstance(st, dict) else "GEO") or "GEO"
                st_lang = str(st_lang).strip().upper()
                if st_lang not in _LANG_LABELS:
                    st_lang = "GEO"
                lang_counts[st_lang] = lang_counts.get(st_lang, 0) + 1
                base_lbl = _LANG_LABELS[st_lang]
                st_label = base_lbl if lang_counts[st_lang] == 1 else f"{base_lbl} (სერვერი {lang_counts[st_lang]})"
                clean_streams.append({
                    "lang": st_lang,
                    "label": st_label,
                    "url": u,
                    "source": "manual",
                    "cors": st_cors,
                })
            if not clean_streams:
                raise ValueError("მიუთითეთ მინიმუმ ერთი ვალიდური HTTPS სტრიმის ბმული")

            key = f"{(title_ka or title_en).lower()}|{year}"
            rec_id = _stable_id("mov", key, existing_id)
            rec = {
                "id": rec_id,
                "type": "movie",
                "title_ka": title_ka or title_en,
                "title_en": title_en,
                "year": year,
                "genre": genre,
                "actors": actors,
                "director": director,
                "description": description,
                "poster": poster,
                "quality": quality,
                "stream_url": clean_streams[0]["url"],
                "streams": clean_streams[:3],
                "cors": bool(clean_streams[0]["cors"]),
                "category": category,
                "manual": True,
                "added_at": now_iso,
                "updated_at": now_iso,
            }
            if rating:
                rec["rating"] = rating

            for i, mv in enumerate(movies):
                if mv.get("id") == rec_id:
                    movies.pop(i)
                    break
            movies.insert(0, rec)
            save_manual_catalog(movies, series)
            return rec

        category = (payload.get("category") or "series").strip().lower()
        if category not in ("series", "anime", "animations"):
            category = "series"
        raw_seasons = payload.get("seasons") or {}
        if not isinstance(raw_seasons, dict) or not raw_seasons:
            raise ValueError("დაამატეთ მინიმუმ ერთი სეზონი და ეპიზოდი")

        clean_seasons = {}
        all_cors = []
        for sk in sorted(raw_seasons.keys(), key=lambda k: int(k) if str(k).isdigit() else 999999):
            eps = raw_seasons.get(sk)
            if not isinstance(eps, list):
                continue
            clean_eps = []
            for idx, ep in enumerate(eps):
                if not isinstance(ep, dict):
                    continue
                eu = (ep.get("stream_url") or "").strip()
                if not eu:
                    continue
                if not _is_safe_https_url(eu):
                    raise ValueError(f"სეზონი {sk}, ეპიზოდი {idx + 1}: არასწორი HTTPS ბმული")
                ep_num = int(ep.get("episode") or (idx + 1))
                ep_cors = bool(ep.get("cors", False))
                all_cors.append(ep_cors)
                clean_eps.append({
                    "episode": ep_num,
                    "title": (ep.get("title") or f"სერია {ep_num}").strip(),
                    "stream_url": eu,
                    "cors": ep_cors,
                })
            if clean_eps:
                clean_eps.sort(key=lambda e: e["episode"])
                clean_seasons[str(sk)] = clean_eps
        if not clean_seasons:
            raise ValueError("დაამატეთ მინიმუმ ერთი ეპიზოდი ვალიდური HTTPS ბმულით")

        key = (title_ka or title_en).lower()
        rec_id = _stable_id("ser", key, existing_id)
        rec = {
            "id": rec_id,
            "type": "series",
            "title_ka": title_ka or title_en,
            "title_en": title_en,
            "year": year,
            "genre": genre,
            "actors": actors,
            "director": director,
            "description": description,
            "poster": poster,
            "quality": quality,
            "cors": bool(all_cors and all(all_cors)),
            "category": category,
            "seasons": clean_seasons,
            "manual": True,
            "added_at": now_iso,
            "updated_at": now_iso,
        }
        if rating:
            rec["rating"] = rating

        for i, sr in enumerate(series):
            if sr.get("id") == rec_id:
                series.pop(i)
                break
        series.insert(0, rec)
        save_manual_catalog(movies, series)
        return rec


def delete_manual_item(item_type: str, item_id: str) -> bool:
    with _DATA_LOCK:
        movies, series = load_manual_catalog()
        if item_type == "series":
            new_s = [s for s in series if s.get("id") != item_id]
            if len(new_s) == len(series):
                return False
            save_manual_catalog(movies, new_s)
            return True
        new_m = [m for m in movies if m.get("id") != item_id]
        if len(new_m) == len(movies):
            return False
        save_manual_catalog(new_m, series)
        return True


def _hidden_ids_path() -> str:
    return os.path.join(MANUAL_DIR, "hidden_ids.json")


def load_hidden_ids() -> set:
    p = _hidden_ids_path()
    if not os.path.exists(p):
        return set()
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, list):
            return {str(x).strip() for x in data if str(x).strip()}
    except Exception:
        pass
    return set()


def set_hidden_id(item_id: str, hidden: bool = True) -> dict:
    clean_id = (item_id or "").strip()
    if not clean_id:
        raise ValueError("მიუთითეთ ჩანაწერის ID")
    with _DATA_LOCK:
        ensure_manual_profile()
        hids = load_hidden_ids()
        if hidden:
            hids.add(clean_id)
        else:
            hids.discard(clean_id)
        _atomic_write_text(_hidden_ids_path(), json.dumps(sorted(hids), ensure_ascii=False, indent=2))
        return {"ok": True, "id": clean_id, "hidden": hidden, "hidden_count": len(hids)}


def set_hidden_ids_bulk(item_ids: list, hidden: bool = True) -> dict:
    clean_ids = []
    seen = set()
    for raw in (item_ids or []):
        cid = str(raw or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            clean_ids.append(cid)
    if not clean_ids:
        raise ValueError("დასამალი ჩანაწერების სია ცარიელია")
    with _DATA_LOCK:
        ensure_manual_profile()
        hids = load_hidden_ids()
        changed = 0
        for cid in clean_ids:
            if hidden:
                if cid not in hids:
                    hids.add(cid)
                    changed += 1
            else:
                if cid in hids:
                    hids.discard(cid)
                    changed += 1
        _atomic_write_text(_hidden_ids_path(), json.dumps(sorted(hids), ensure_ascii=False, indent=2))
        return {"ok": True, "requested": len(clean_ids), "changed": changed, "hidden": hidden, "hidden_count": len(hids)}


def load_docs_catalog() -> tuple:
    docs_dir = os.path.join(ROOT_DIR, "docs")
    movies = []
    series = []
    if not os.path.isdir(docs_dir):
        return movies, series
    shard_matches = []
    for sp in glob.glob(os.path.join(docs_dir, "movies_p*.json")):
        m = _SHARD_RE.match(os.path.basename(sp))
        if m:
            shard_matches.append((int(m.group(1)), sp))
    for _, sp in sorted(shard_matches, key=lambda x: x[0]):
        try:
            with open(sp, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            for mv in data.get("movies", []):
                if isinstance(mv, dict):
                    movies.append(mv)
        except Exception:
            pass
    cat_path = os.path.join(docs_dir, "catalog.json")
    if os.path.exists(cat_path):
        try:
            with open(cat_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, list):
                series = [s for s in data if isinstance(s, dict)]
        except Exception:
            pass
    return movies, series


def _load_hidden_items_from_sources(hidden_ids: set, manual_ids: set, existing_ids: set) -> list:
    """Recovers full metadata for hidden IDs already pruned from docs/ by scanning raw_sources/*/."""
    remaining = {hid for hid in hidden_ids if hid not in existing_ids}
    if not remaining:
        return []
    found = {}
    raw_root = os.path.join(ROOT_DIR, "raw_sources")
    if os.path.isdir(raw_root):
        try:
            subdirs = sorted(
                os.path.join(raw_root, d)
                for d in os.listdir(raw_root)
                if os.path.isdir(os.path.join(raw_root, d))
            )
        except Exception:
            subdirs = []
        for sdir in subdirs:
            # Movies shards
            for sp in sorted(glob.glob(os.path.join(sdir, "movies_p*.json"))):
                try:
                    with open(sp, "r", encoding="utf-8-sig") as f:
                        data = json.load(f)
                    arr = data.get("movies", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                    for mv in arr:
                        if not isinstance(mv, dict):
                            continue
                        raw_id = str(mv.get("id") or "").strip()
                        title = (mv.get("title_ka") or mv.get("title_en") or "").strip()
                        year = str(mv.get("year") or "").strip()
                        cand_id = _stable_id("mov", f"{title.lower()}|{year}", raw_id) if (title or raw_id) else ""
                        matched_id = raw_id if raw_id in remaining else (cand_id if cand_id in remaining else "")
                        if matched_id and matched_id not in found:
                            it = dict(mv)
                            it["id"] = matched_id
                            it["_kind"] = "movie"
                            it["_is_manual"] = matched_id in manual_ids
                            it["_hidden"] = True
                            found[matched_id] = it
                except Exception:
                    pass
            # Series catalog
            cpath = os.path.join(sdir, "catalog.json")
            if os.path.exists(cpath):
                try:
                    with open(cpath, "r", encoding="utf-8-sig") as f:
                        data = json.load(f)
                    arr = data if isinstance(data, list) else (data.get("series", []) if isinstance(data, dict) else [])
                    for sr in arr:
                        if not isinstance(sr, dict):
                            continue
                        raw_id = str(sr.get("id") or "").strip()
                        title = (sr.get("title_ka") or sr.get("title_en") or "").strip()
                        cand_id = _stable_id("ser", title.lower(), raw_id) if (title or raw_id) else ""
                        matched_id = raw_id if raw_id in remaining else (cand_id if cand_id in remaining else "")
                        if matched_id and matched_id not in found:
                            it = dict(sr)
                            it["id"] = matched_id
                            it["_kind"] = "series"
                            it["_is_manual"] = matched_id in manual_ids
                            it["_hidden"] = True
                            found[matched_id] = it
                except Exception:
                    pass
            if len(found) >= len(remaining):
                break

    out = []
    for hid in sorted(remaining):
        if hid in found:
            out.append(found[hid])
        else:
            out.append({
                "id": hid,
                "title_ka": f"დამალული ჩანაწერი ({hid})",
                "category": "movies",
                "_kind": "series" if hid.startswith("ser_") else "movie",
                "_is_manual": hid in manual_ids,
                "_hidden": True,
            })
    return out


def query_full_catalog(q: str = "", category: str = "all", page: int = 1, limit: int = 40) -> dict:
    docs_movies, docs_series = load_docs_catalog()
    man_movies, man_series = load_manual_catalog()
    manual_ids = {str(x.get("id") or "") for x in man_movies + man_series if x.get("id")}
    hidden_ids = load_hidden_ids()

    ql = (q or "").strip().lower()
    cat = (category or "all").strip().lower()
    page = max(1, int(page or 1))
    limit = min(100, max(10, int(limit or 40)))

    combined = []
    for m in docs_movies:
        mid = str(m.get("id") or "")
        item = dict(m)
        item["_kind"] = "movie"
        item["_is_manual"] = mid in manual_ids
        item["_hidden"] = mid in hidden_ids
        combined.append(item)
    for s in docs_series:
        sid = str(s.get("id") or "")
        item = dict(s)
        item["_kind"] = "series"
        item["_is_manual"] = sid in manual_ids
        item["_hidden"] = sid in hidden_ids
        combined.append(item)
    if cat == "hidden" and hidden_ids:
        existing_ids = {str(x.get("id") or "") for x in combined if x.get("id")}
        combined.extend(_load_hidden_items_from_sources(hidden_ids, manual_ids, existing_ids))

    filtered = []
    for it in combined:
        if cat == "hidden":
            if not it["_hidden"]:
                continue
        else:
            if it["_hidden"]:
                continue
            it_cat = str(it.get("category") or ("series" if it["_kind"] == "series" else "movies")).lower()
            if cat == "movies" and it_cat != "movies":
                continue
            elif cat == "series" and it_cat != "series":
                continue
            elif cat == "animations" and it_cat != "animations":
                continue
            elif cat == "anime" and it_cat != "anime":
                continue
            elif cat == "manual" and not it["_is_manual"]:
                continue
        if ql:
            hay = " ".join([
                str(it.get("title_ka") or ""),
                str(it.get("title_en") or ""),
                str(it.get("year") or ""),
                str(it.get("genre") or ""),
                str(it.get("id") or ""),
            ]).lower()
            if ql not in hay:
                continue
        filtered.append(it)

    total = len(filtered)
    pages = max(1, (total + limit - 1) // limit)
    if page > pages:
        page = pages
    start = (page - 1) * limit
    slice_items = filtered[start : start + limit]
    return {
        "total": total,
        "total_movies": len(docs_movies),
        "total_series": len(docs_series),
        "hidden_count": len(hidden_ids),
        "page": page,
        "pages": pages,
        "items": slice_items,
    }


def _quarantine_path() -> str:
    return os.path.join(ROOT_DIR, "logs", "quarantine.json")


def load_quarantine_map() -> dict:
    p = _quarantine_path()
    if not os.path.exists(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def clear_quarantine_id(item_id: str) -> bool:
    iid = str(item_id or "").strip()
    if not iid:
        return False
    p = _quarantine_path()
    if not os.path.exists(p):
        return False
    with _DATA_LOCK:
        qmap = load_quarantine_map()
        removed = False
        if iid in qmap:
            del qmap[iid]
            removed = True
        elif isinstance(qmap.get("items"), dict) and iid in qmap["items"]:
            del qmap["items"][iid]
            removed = True
        if removed:
            _atomic_write_text(p, json.dumps(qmap, ensure_ascii=False, indent=2))
        return removed


def _static_check_single_url(u: str) -> str:
    """Fast 0ms static check matching VOD player Mixed-Content / HTTPS / format / token rules."""
    url = str(u or "").strip()
    if not url:
        return "სტრიმის ბმული ცარიელია"
    low = url.lower()
    if low.startswith("http://"):
        return "არა-HTTPS ბმული (Mixed Content ბლოკავს ფლეერში)"
    if not _is_safe_https_url(url):
        return "არასწორი ან არასაჯარო/დაბლოკილი URL"
    if _HTML_PAGE_RE.search(low) and ".m3u8" not in low and ".mp4" not in low:
        return "HTML გვერდია და არა პირდაპირი .m3u8/.mp4 სტრიმი"
    tw = _check_url_token_warning(url)
    if tw.startswith("ვადაგასული"):
        return tw
    return ""


def _extract_item_urls(it: dict) -> list:
    """Returns list of dicts: {label, url} for movie mirrors or series episodes."""
    out = []
    if it.get("_kind") == "series" or isinstance(it.get("seasons"), dict):
        seasons = it.get("seasons") if isinstance(it.get("seasons"), dict) else {}
        for sk in sorted(seasons.keys(), key=lambda k: (int(k) if str(k).isdigit() else 9999, str(k))):
            eps = seasons.get(sk) or []
            if not isinstance(eps, list):
                continue
            for idx, ep in enumerate(eps, 1):
                if not isinstance(ep, dict):
                    continue
                ep_num = ep.get("episode") or ep.get("ep") or idx
                ep_u = str(ep.get("stream_url") or ep.get("url") or "").strip()
                out.append({"label": f"S{sk}E{ep_num}", "url": ep_u})
    else:
        streams = it.get("streams") if isinstance(it.get("streams"), list) else []
        if streams:
            for idx, s in enumerate(streams, 1):
                if isinstance(s, dict):
                    out.append({"label": f"ბმული #{idx}", "url": str(s.get("url") or "").strip()})
        else:
            out.append({"label": "მთავარი ბმული", "url": str(it.get("stream_url") or "").strip()})
    return out


def classify_static_stream_issue(it: dict, q_map: dict) -> dict:
    """Instant static + quarantine audit of one movie or series item. Returns None if statically healthy."""
    iid = str(it.get("id") or "").strip()
    q_items = q_map.get("items") if isinstance(q_map.get("items"), dict) else q_map
    q_entry = q_items.get(iid) if isinstance(q_items, dict) else None
    urls = _extract_item_urls(it)
    is_series = (it.get("_kind") == "series" or isinstance(it.get("seasons"), dict))

    if not urls:
        return {
            "reason": "სერიალს სეზონები/ეპიზოდები არ აქვს" if is_series else "სტრიმის ბმული არ აქვს",
            "failed_urls": [],
            "source": "static",
        }

    bad_urls = []
    good_count = 0
    for uo in urls:
        err = _static_check_single_url(uo["url"])
        if err:
            bad_urls.append({"label": uo["label"], "url": uo["url"], "reason": err})
        else:
            good_count += 1

    if (not is_series and good_count == 0) or (is_series and len(bad_urls) > 0):
        first_r = bad_urls[0]["reason"]
        if is_series and len(bad_urls) > 1:
            first_r = f"{len(bad_urls)} დაზიანებული ეპიზოდი ({bad_urls[0]['label']}: {first_r})"
        return {"reason": first_r, "failed_urls": bad_urls[:8], "source": "static"}

    if q_entry:
        q_reason = q_entry.get("reason") if isinstance(q_entry, dict) else "კარანტინშია (verify_catalog)"
        return {
            "reason": f"კარანტინი: {q_reason or 'არ იხსნება'}",
            "failed_urls": [{"label": urls[0]["label"], "url": urls[0]["url"], "reason": str(q_reason or "quarantined")}],
            "source": "quarantine",
        }
    return None


def _build_effective_catalog(scope: str = "all") -> list:
    """Loads active merged catalog (docs/ + manual overlay), excluding hidden_ids."""
    docs_movies, docs_series = load_docs_catalog()
    man_movies, man_series = load_manual_catalog()
    hidden_ids = load_hidden_ids()

    by_id = {}
    order = []
    def _ingest(arr, kind, is_manual):
        for raw in arr:
            if not isinstance(raw, dict):
                continue
            iid = str(raw.get("id") or "").strip()
            if not iid or iid in hidden_ids:
                continue
            copy_it = dict(raw)
            copy_it["_kind"] = kind
            copy_it["_is_manual"] = bool(is_manual)
            if iid not in by_id:
                order.append(iid)
            by_id[iid] = copy_it

    _ingest(docs_movies, "movie", False)
    _ingest(docs_series, "series", False)
    _ingest(man_movies, "movie", True)
    _ingest(man_series, "series", True)

    items = [by_id[iid] for iid in order if iid in by_id]
    sc = (scope or "all").strip().lower()
    if sc == "manual":
        items = [x for x in items if x.get("_is_manual")]
    elif sc == "movies":
        items = [x for x in items if x.get("_kind") == "movie"]
    elif sc == "series":
        items = [x for x in items if x.get("_kind") == "series"]
    return items


class BrokenScanManager:
    """Thread-safe background scanner for detecting unplayable VOD resources."""
    def __init__(self):
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread = None
        self._state = {
            "running": False,
            "mode": "quick",
            "scope": "all",
            "total": 0,
            "scanned": 0,
            "broken_count": 0,
            "started_at": "",
            "finished_at": "",
            "items": [],
        }

    def get_status(self) -> dict:
        with self._lock:
            return {
                "running": self._state["running"],
                "mode": self._state["mode"],
                "scope": self._state["scope"],
                "total": self._state["total"],
                "scanned": self._state["scanned"],
                "broken_count": len(self._state["items"]),
                "started_at": self._state["started_at"],
                "finished_at": self._state["finished_at"],
                "items": list(self._state["items"]),
            }

    def cancel(self) -> dict:
        self._cancel.set()
        return self.get_status()

    def remove_repaired(self, item_id: str):
        iid = str(item_id or "").strip()
        if not iid:
            return
        with self._lock:
            self._state["items"] = [x for x in self._state["items"] if str(x.get("id") or "") != iid]
            self._state["broken_count"] = len(self._state["items"])

    def _deep_probe_item(self, it: dict, q_map: dict) -> dict:
        st = classify_static_stream_issue(it, q_map)
        if st:
            return self._format_broken_record(it, st["reason"], st["failed_urls"], st["source"])
        urls = _extract_item_urls(it)
        is_series = (it.get("_kind") == "series")
        failed = []
        any_ok = False
        probe_targets = urls if (not is_series or len(urls) <= 2) else [urls[0], urls[-1]]
        for uo in probe_targets:
            if self._cancel.is_set():
                return None
            res = probe_stream_url(uo["url"], timeout=6)
            if res.get("ok"):
                any_ok = True
                if not is_series:
                    break
            else:
                failed.append({"label": uo["label"], "url": uo["url"], "reason": res.get("message") or "არ იხსნება"})
        if (not is_series and not any_ok and failed) or (is_series and failed):
            reason = failed[0]["reason"]
            if is_series and len(failed) > 1:
                reason = f"{len(failed)} გაუმართავი ეპიზოდი ({failed[0]['label']}: {reason})"
            return self._format_broken_record(it, reason, failed[:8], "deep")
        return None

    def _format_broken_record(self, it: dict, reason: str, failed_urls: list, source: str) -> dict:
        return {
            "id": str(it.get("id") or ""),
            "kind": it.get("_kind") or "movie",
            "category": it.get("category") or ("series" if it.get("_kind") == "series" else "movies"),
            "title_ka": it.get("title_ka") or it.get("title_en") or it.get("id") or "",
            "title_en": it.get("title_en") or "",
            "year": it.get("year") or "",
            "poster": it.get("poster") or "",
            "is_manual": bool(it.get("_is_manual")),
            "reason": reason,
            "source": source,
            "failed_urls": failed_urls,
            "item": it,
        }

    def start_scan(self, mode: str = "quick", scope: str = "all", limit: int = 0) -> dict:
        mode = "deep" if str(mode or "").lower() == "deep" else "quick"
        scope = str(scope or "all").lower()
        with self._lock:
            if self._state["running"]:
                return self.get_status()
            self._cancel.clear()
            items = _build_effective_catalog(scope)
            if limit and int(limit) > 0:
                items = items[:int(limit)]
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._state = {
                "running": True,
                "mode": mode,
                "scope": scope,
                "total": len(items),
                "scanned": 0,
                "broken_count": 0,
                "started_at": now_iso,
                "finished_at": "",
                "items": [],
            }

        if mode == "quick":
            q_map = load_quarantine_map()
            broken = []
            for it in items:
                st = classify_static_stream_issue(it, q_map)
                if st:
                    broken.append(self._format_broken_record(it, st["reason"], st["failed_urls"], st["source"]))
            with self._lock:
                self._state["scanned"] = len(items)
                self._state["items"] = broken
                self._state["broken_count"] = len(broken)
                self._state["running"] = False
                self._state["finished_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return self.get_status()

        def _worker():
            q_map = load_quarantine_map()
            try:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [pool.submit(self._deep_probe_item, it, q_map) for it in items]
                    for fut in as_completed(futures):
                        if self._cancel.is_set():
                            break
                        try:
                            rec = fut.result()
                        except Exception:
                            rec = None
                        with self._lock:
                            self._state["scanned"] += 1
                            if rec:
                                self._state["items"].append(rec)
                                self._state["broken_count"] = len(self._state["items"])
            finally:
                with self._lock:
                    self._state["running"] = False
                    self._state["finished_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        return self.get_status()


BROKEN_SCANNER = BrokenScanManager()


def repair_broken_item(payload: dict) -> dict:
    """Repairs a broken movie/series link by upserting it into manual catalog (priority 0) and clearing quarantine."""
    if not isinstance(payload, dict):
        raise ValueError("არასწორი მოთხოვნის ფორმატი")
    base = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    kind = str(payload.get("type") or base.get("_kind") or base.get("type") or "movie").lower()
    merged = dict(base)
    merged["type"] = "series" if kind == "series" else "movie"
    if payload.get("id"):
        merged["id"] = payload["id"]
    if kind != "series":
        new_url = str(payload.get("stream_url") or "").strip()
        if new_url:
            if not _is_safe_https_url(new_url):
                raise ValueError("ახალი ბმული უნდა იყოს ვალიდური HTTPS URL")
            cors_flag = bool(payload.get("cors", False))
            lang_val = str(payload.get("lang") or "GEO").upper()[:3]
            merged["stream_url"] = new_url
            merged["cors"] = cors_flag
            merged["streams"] = [{"url": new_url, "cors": cors_flag, "lang": lang_val}]
    elif isinstance(payload.get("seasons"), dict):
        merged["seasons"] = payload["seasons"]

    saved = upsert_manual_item(merged)
    clear_quarantine_id(saved.get("id") or "")
    try:
        set_hidden_id(saved.get("id") or "", False)
    except Exception:
        pass
    BROKEN_SCANNER.remove_repaired(saved.get("id") or "")
    return {"ok": True, "item": saved}


def run_publish_to_git() -> dict:
    """Runs merge_catalogs.py, stages official docs/ catalog files, commits, and pushes to GitHub."""
    logs = []
    ensure_manual_profile()

    def _run(cmd, env=None):
        p = subprocess.run(
            cmd,
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        out = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        if out:
            logs.append(out)
        return p.returncode

    merge_script = os.path.join(ROOT_DIR, "scripts", "merge_catalogs.py")
    if not os.path.exists(merge_script):
        return {"ok": False, "logs": "scripts/merge_catalogs.py ვერ მოიძებნა"}
    rc = _run([sys.executable, merge_script])
    if rc != 0:
        return {"ok": False, "logs": "\n".join(logs) or f"merge_catalogs.py შეცდომა (exit {rc})"}

    rx = re.compile(r"^docs/movies_p\d+\.json$")
    tr_p = subprocess.run(["git", "ls-files", "docs/"], cwd=ROOT_DIR, capture_output=True, text=True)
    tracked = (tr_p.stdout or "").splitlines()
    present = [
        os.path.relpath(p, ROOT_DIR).replace("\\", "/")
        for p in glob.glob(os.path.join(ROOT_DIR, "docs", "movies_p*.json"))
    ]
    targets = ["docs/movies_index.json", "docs/catalog.json"] + sorted({p for p in tracked + present if rx.match(p)})
    _run(["git", "add", "-A", "--"] + targets)

    diff_rc = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT_DIR).returncode
    if diff_rc != 0:
        rc = _run(["git", "commit", "-m", "feat: manual VOD catalog update via admin panel"])
        if rc != 0:
            return {"ok": False, "logs": "\n".join(logs)}
    else:
        logs.append("[INFO] docs/ არ შეცვლილა — ახალი commit საჭირო არ არის.")

    ahead_p = subprocess.run(
        ["git", "rev-list", "--count", "origin/main..HEAD"],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    ahead = int((ahead_p.stdout or "0").strip() or "0")
    if ahead > 0:
        rc = _run(["git", "pull", "--rebase", "--autostash", "origin", "main"])
        if rc != 0:
            _run(["git", "rebase", "--abort"])
            return {"ok": False, "logs": "\n".join(logs)}
        rc = _run(["git", "push", "origin", "main"])
        if rc != 0:
            return {"ok": False, "logs": "\n".join(logs)}
        logs.append("[OK] წარმატებით აიტვირთა GitHub-ზე!")
    else:
        logs.append("[OK] GitHub უკვე სინქრონიზებულია.")

    return {"ok": True, "logs": "\n".join(logs)}


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ka">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>OTTGEO VOD — ადმინ პანელი</title>
<style>
  :root {
    --bg: #0b0e14;
    --panel: #131924;
    --panel-2: #1a2232;
    --border: #273247;
    --text: #eef2f8;
    --muted: #8c9bb5;
    --accent: #e50914;
    --ok: #16a34a;
    --blue: #2563eb;
    --tmdb: #01b4e4;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 20px; }
  .topbar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 14px; padding: 16px 20px; background: var(--panel);
    border: 1px solid var(--border); border-radius: 14px; margin-bottom: 18px;
  }
  .brand { font-size: 20px; font-weight: 700; letter-spacing: 0.3px; }
  .brand span { color: var(--accent); }
  .stats { display: flex; gap: 10px; font-size: 13px; color: var(--muted); flex-wrap: wrap; align-items: center; }
  .badge {
    background: var(--panel-2); border: 1px solid var(--border);
    padding: 4px 10px; border-radius: 999px; color: var(--text); font-weight: 600;
  }
  .badge.tmdb-on { border-color: var(--tmdb); color: #7dd3fc; }
  .tabs { display: flex; gap: 8px; margin-bottom: 18px; flex-wrap: wrap; }
  .tab {
    background: var(--panel); color: var(--muted); border: 1px solid var(--border);
    padding: 10px 18px; border-radius: 10px; cursor: pointer; font-size: 14px; font-weight: 600;
  }
  .tab.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 14px; padding: 20px; margin-bottom: 18px;
  }
  .tmdb-bar {
    background: #0f1c2e; border: 1px solid #1e3a5f; border-radius: 11px;
    padding: 12px 14px; margin-bottom: 16px;
  }
  .tmdb-search-row { display: grid; grid-template-columns: 1fr auto; gap: 8px; }
  .tmdb-results {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 8px; margin-top: 10px;
  }
  .tmdb-hit {
    display: flex; gap: 10px; align-items: center; padding: 8px;
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 9px;
    cursor: pointer; text-align: left; color: var(--text);
  }
  .tmdb-hit:hover { border-color: var(--tmdb); background: #1e2d45; }
  .tmdb-hit img { width: 38px; height: 56px; object-fit: cover; border-radius: 5px; background: #0b0e14; flex-shrink: 0; }
  .tmdb-hit-title { font-size: 13px; font-weight: 600; }
  .tmdb-hit-sub { font-size: 11px; color: var(--muted); }
  .grid { display: grid; grid-template-columns: 1fr 220px; gap: 20px; }
  @media (max-width: 820px) { .grid { grid-template-columns: 1fr; } }
  .row { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; margin-bottom: 12px; }
  .row-3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 12px; }
  @media (max-width: 680px) { .row, .row-3 { grid-template-columns: 1fr; } }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 5px; font-weight: 600; }
  input, textarea, select {
    width: 100%; background: var(--panel-2); color: var(--text);
    border: 1px solid var(--border); border-radius: 9px; padding: 10px 12px;
    font-size: 14px; outline: none;
  }
  input:focus, textarea:focus, select:focus { border-color: var(--blue); }
  textarea { resize: vertical; min-height: 76px; }
  .poster-box {
    background: var(--panel-2); border: 1px dashed var(--border);
    border-radius: 12px; height: 310px; display: flex; align-items: center;
    justify-content: center; overflow: hidden; color: var(--muted); font-size: 13px; text-align: center; padding: 10px;
  }
  .poster-box img { width: 100%; height: 100%; object-fit: cover; border-radius: 10px; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .chip {
    background: var(--panel-2); border: 1px solid var(--border); color: var(--muted);
    padding: 4px 10px; border-radius: 999px; font-size: 12px; cursor: pointer;
  }
  .chip:hover { border-color: var(--blue); color: var(--text); }
  .btn {
    border: none; border-radius: 9px; padding: 10px 16px; font-size: 14px;
    font-weight: 600; cursor: pointer; color: #fff; background: var(--blue);
  }
  .btn:hover { opacity: 0.92; }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-red { background: var(--accent); }
  .btn-ok { background: var(--ok); }
  .btn-tmdb { background: #0284c7; }
  .btn-ghost { background: var(--panel-2); border: 1px solid var(--border); color: var(--text); }
  .btn-sm { padding: 6px 11px; font-size: 12px; }
  .actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 16px; align-items: center; }
  .stream-row { display: grid; grid-template-columns: 168px 1fr auto auto; gap: 8px; align-items: center; margin-bottom: 8px; }
  @media (max-width: 720px) { .stream-row { grid-template-columns: 1fr; } }
  .cors-pill {
    display: inline-flex; align-items: center; gap: 6px; font-size: 12px;
    background: var(--panel-2); border: 1px solid var(--border); padding: 7px 10px; border-radius: 8px; white-space: nowrap;
  }
  .cors-pill input { width: auto; margin: 0; }
  .season-box {
    background: var(--panel-2); border: 1px solid var(--border);
    border-radius: 11px; padding: 14px; margin-bottom: 12px;
  }
  .season-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
  .ep-row { display: grid; grid-template-columns: 70px 160px 1fr auto auto; gap: 8px; margin-bottom: 7px; align-items: center; }
  @media (max-width: 780px) { .ep-row { grid-template-columns: 1fr; } }
  .list-item {
    display: flex; align-items: center; gap: 14px; padding: 12px;
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 11px; margin-bottom: 10px;
  }
  .list-item img { width: 48px; height: 70px; object-fit: cover; border-radius: 6px; background: #0d1117; flex-shrink: 0; }
  .list-meta { flex: 1; min-width: 0; }
  .list-title { font-weight: 700; font-size: 15px; }
  .list-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .toast {
    padding: 12px 15px; border-radius: 10px; margin-bottom: 14px; font-size: 13px;
    white-space: pre-wrap; display: none; border: 1px solid var(--border); background: #0f172a;
  }
  .toast.ok { border-color: var(--ok); color: #bbf7d0; }
  .toast.err { border-color: var(--accent); color: #fecaca; }
  .hidden { display: none !important; }
  .probe-msg { font-size: 12px; margin-top: 4px; color: var(--muted); }
  a { color: #38bdf8; }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div>
      <div class="brand">OTTGEO <span>VOD</span> ადმინ პანელი</div>
      <div class="stats" style="margin-top:6px;">
        <span>ხელით დამატებული:</span>
        <span class="badge" id="statMovies">0 ფილმი</span>
        <span class="badge" id="statSeries">0 სერიალი</span>
        <span class="badge" id="statTmdb">TMDB: არ არის</span>
      </div>
    </div>
    <div style="display:flex; gap:10px; flex-wrap:wrap;">
      <button class="btn btn-tmdb" type="button" onclick="toggleTmdbSettings()">TMDB გასაღები</button>
      <button class="btn btn-ok" id="btnPublishTop" onclick="publishToGit()">GitHub-ზე ატვირთვა</button>
    </div>
  </div>

  <div id="tmdbSettingsBox" class="card hidden" style="border-color:#0284c7;">
    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
      <strong>TMDB API გასაღების პარამეტრები</strong>
      <button class="btn btn-ghost btn-sm" type="button" onclick="toggleTmdbSettings()">დახურვა</button>
    </div>
    <div style="font-size:12px; color:var(--muted); margin-bottom:10px;">
      უფასო API Key შეგიძლია აიღო <a href="https://www.themoviedb.org/settings/api" target="_blank" rel="noopener">themoviedb.org/settings/api</a>-დან. ინახება მხოლოდ ლოკალურად (<code>logs\admin_config.json</code>) და GitHub-ზე არ იტვირთება.
    </div>
    <div class="tmdb-search-row">
      <input id="tmdbKeyInput" type="password" placeholder="ჩასვით TMDB API Key (v3) ან Read Access Token">
      <button class="btn btn-tmdb" type="button" onclick="saveTmdbKey()">შენახვა</button>
    </div>
  </div>

  <div id="toast" class="toast"></div>

  <div class="tabs">
    <button class="tab active" data-tab="movie" onclick="switchTab('movie')">+ ფილმი / ანიმაცია</button>
    <button class="tab" data-tab="series" onclick="switchTab('series')">+ სერიალი / ანიმე</button>
    <button class="tab" data-tab="list" onclick="switchTab('list')">ჩემი დამატებულები</button>
    <button class="tab" data-tab="fulldb" onclick="switchTab('fulldb')" id="tabBtnFullDb">სრული VOD ბაზა</button>
    <button class="tab" data-tab="broken" onclick="switchTab('broken')" id="tabBtnBroken" style="color:#fda4af;">⚠ დაზიანებული ბმულები <span id="brokenTabCnt" style="background:#e11d48;color:#fff;border-radius:999px;padding:1px 7px;font-size:11px;margin-left:4px;display:none;">0</span></button>
    <button class="tab" data-tab="probe" onclick="switchTab('probe')" id="tabBtnProbe" style="color:#7dd3fc;">🔎 წყაროს ტესტი</button>
  </div>

  <!-- TAB 1: MOVIE -->
  <div id="tab-movie" class="card">
    <div class="tmdb-bar">
      <label style="color:#7dd3fc;">TMDB ავტო-შევსება — აკრიფე სათაური და 1 კლიკით შეივსება ყველა ველი</label>
      <div class="tmdb-search-row">
        <input id="m_tmdb_q" placeholder="მაგ: Dune: Part Two ან ინტერსტელარი" onkeydown="if(event.key==='Enter'){event.preventDefault();searchTmdb('movie');}">
        <button class="btn btn-tmdb" type="button" onclick="searchTmdb('movie')">TMDB ძებნა</button>
      </div>
      <div id="m_tmdb_results" class="tmdb-results"></div>
    </div>

    <input type="hidden" id="m_id">
    <div class="grid">
      <div>
        <div class="row">
          <div>
            <label>ქართული სათაური *</label>
            <input id="m_title_ka" placeholder="მაგ: დიუნი 2">
          </div>
          <div>
            <label>ინგლისური სათაური</label>
            <input id="m_title_en" placeholder="მაგ: Dune: Part Two">
          </div>
        </div>
        <div class="row-3">
          <div>
            <label>კატეგორია</label>
            <select id="m_category">
              <option value="movies">ფილმები</option>
              <option value="animations">ანიმაცია</option>
              <option value="anime">ანიმე</option>
            </select>
          </div>
          <div>
            <label>წელი</label>
            <input id="m_year" placeholder="2025">
          </div>
          <div>
            <label>IMDb / TMDB რეიტინგი</label>
            <input id="m_rating" placeholder="8.4">
          </div>
        </div>
        <div class="row">
          <div>
            <label>ხარისხი</label>
            <select id="m_quality">
              <option value="FHD">FHD (1080p)</option>
              <option value="4K">4K (UHD)</option>
              <option value="HD">HD (720p)</option>
            </select>
          </div>
          <div>
            <label>რეჟისორი</label>
            <input id="m_director" placeholder="დენი ვილნევი">
          </div>
        </div>
        <div style="margin-bottom:12px;">
          <label>ჟანრები (მძიმით გამოყოფილი)</label>
          <input id="m_genre" placeholder="ფანტასტიკა, მძაფრსიუჟეტიანი">
          <div class="chips" id="m_genre_chips"></div>
        </div>
        <div style="margin-bottom:12px;">
          <label>მსახიობები (მძიმით გამოყოფილი)</label>
          <input id="m_actors" placeholder="ტიმოთი შალამე, ზენდეია">
        </div>
        <div style="margin-bottom:12px;">
          <label>პოსტერის HTTPS ბმული</label>
          <input id="m_poster" placeholder="https://image.tmdb.org/t/p/w500/..." oninput="updatePreview('m_poster','m_preview')">
        </div>
        <div style="margin-bottom:12px;">
          <label>აღწერა</label>
          <textarea id="m_desc" placeholder="მოკლე აღწერა ქართულად..."></textarea>
        </div>

        <label>სტრიმის HTTPS ბმულები (.m3u8 ან .mp4 — შეგიძლია ჩასვა 3-მდე ენა)</label>
        <div class="stream-row">
          <select id="m_s1_lang" style="padding:8px 10px; font-size:13px;"><option value="GEO" selected>ქართული (GEO)</option><option value="ENG">ინგლისური (ENG)</option><option value="RUS">რუსული (RUS)</option><option value="TUR">თურქული (TUR)</option><option value="JPN">იაპონური (JPN)</option><option value="SUB">სუბტიტრები (SUB)</option></select>
          <input id="m_s1" placeholder="სერვერი 1 — https://.../master.m3u8">
          <label class="cors-pill"><input type="checkbox" id="m_s1_cors"> CORS</label>
          <button class="btn btn-ghost btn-sm" type="button" onclick="probeField('m_s1','m_s1_cors','m_probe_1')">შემოწმება</button>
        </div>
        <div id="m_probe_1" class="probe-msg"></div>

        <div class="stream-row" style="margin-top:8px;">
          <select id="m_s2_lang" style="padding:8px 10px; font-size:13px;"><option value="GEO">ქართული (GEO)</option><option value="ENG" selected>ინგლისური (ENG)</option><option value="RUS">რუსული (RUS)</option><option value="TUR">თურქული (TUR)</option><option value="JPN">იაპონური (JPN)</option><option value="SUB">სუბტიტრები (SUB)</option></select>
          <input id="m_s2" placeholder="სერვერი 2 (სურვილისამებრ) — https://...">
          <label class="cors-pill"><input type="checkbox" id="m_s2_cors"> CORS</label>
          <button class="btn btn-ghost btn-sm" type="button" onclick="probeField('m_s2','m_s2_cors','m_probe_2')">შემოწმება</button>
        </div>
        <div id="m_probe_2" class="probe-msg"></div>

        <div class="stream-row" style="margin-top:8px;">
          <select id="m_s3_lang" style="padding:8px 10px; font-size:13px;"><option value="GEO">ქართული (GEO)</option><option value="ENG">ინგლისური (ENG)</option><option value="RUS" selected>რუსული (RUS)</option><option value="TUR">თურქული (TUR)</option><option value="JPN">იაპონური (JPN)</option><option value="SUB">სუბტიტრები (SUB)</option></select>
          <input id="m_s3" placeholder="სერვერი 3 (სურვილისამებრ) — https://...">
          <label class="cors-pill"><input type="checkbox" id="m_s3_cors"> CORS</label>
          <button class="btn btn-ghost btn-sm" type="button" onclick="probeField('m_s3','m_s3_cors','m_probe_3')">შემოწმება</button>
        </div>
        <div id="m_probe_3" class="probe-msg"></div>

        <div class="actions">
          <button class="btn btn-red" type="button" onclick="saveMovie(true)">შენახვა და GitHub-ზე ატვირთვა</button>
          <button class="btn" type="button" onclick="saveMovie(false)">მხოლოდ შენახვა</button>
          <button class="btn btn-ghost" type="button" onclick="resetMovieForm()">გასუფთავება</button>
        </div>
      </div>
      <div>
        <label>პოსტერის პრევიუ</label>
        <div class="poster-box" id="m_preview">პოსტერის ბმულის ჩასმისას აქ გამოჩნდება</div>
      </div>
    </div>
  </div>

  <!-- TAB 2: SERIES -->
  <div id="tab-series" class="card hidden">
    <div class="tmdb-bar">
      <label style="color:#7dd3fc;">TMDB ავტო-შევსება სერიალისთვის / ანიმესთვის</label>
      <div class="tmdb-search-row">
        <input id="s_tmdb_q" placeholder="მაგ: Breaking Bad ან Attack on Titan" onkeydown="if(event.key==='Enter'){event.preventDefault();searchTmdb('tv');}">
        <button class="btn btn-tmdb" type="button" onclick="searchTmdb('tv')">TMDB ძებნა</button>
      </div>
      <div id="s_tmdb_results" class="tmdb-results"></div>
    </div>

    <input type="hidden" id="s_id">
    <div class="grid">
      <div>
        <div class="row">
          <div>
            <label>ქართული სათაური *</label>
            <input id="s_title_ka" placeholder="მაგ: მძიმე დანაშაული">
          </div>
          <div>
            <label>ინგლისური სათაური</label>
            <input id="s_title_en" placeholder="მაგ: Breaking Bad">
          </div>
        </div>
        <div class="row-3">
          <div>
            <label>კატეგორია</label>
            <select id="s_category">
              <option value="series">სერიალები</option>
              <option value="anime">ანიმე</option>
              <option value="animations">ანიმაციური სერიალი</option>
            </select>
          </div>
          <div>
            <label>წელი</label>
            <input id="s_year" placeholder="2024">
          </div>
          <div>
            <label>IMDb / TMDB რეიტინგი</label>
            <input id="s_rating" placeholder="9.5">
          </div>
        </div>
        <div class="row">
          <div>
            <label>ხარისხი</label>
            <select id="s_quality">
              <option value="FHD">FHD (1080p)</option>
              <option value="4K">4K (UHD)</option>
              <option value="HD">HD (720p)</option>
            </select>
          </div>
          <div>
            <label>რეჟისორი / შემქმნელი</label>
            <input id="s_director">
          </div>
        </div>
        <div style="margin-bottom:12px;">
          <label>ჟანრები</label>
          <input id="s_genre" placeholder="დრამა, კრიმინალური">
          <div class="chips" id="s_genre_chips"></div>
        </div>
        <div style="margin-bottom:12px;">
          <label>მსახიობები</label>
          <input id="s_actors">
        </div>
        <div style="margin-bottom:12px;">
          <label>პოსტერის HTTPS ბმული</label>
          <input id="s_poster" placeholder="https://image.tmdb.org/t/p/w500/..." oninput="updatePreview('s_poster','s_preview')">
        </div>
        <div style="margin-bottom:16px;">
          <label>აღწერა</label>
          <textarea id="s_desc"></textarea>
        </div>

        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <label style="margin:0; font-size:14px; color:var(--text);">სეზონები და ეპიზოდები</label>
          <button class="btn btn-ghost btn-sm" type="button" onclick="addSeasonBox()">+ სეზონის დამატება</button>
        </div>
        <div id="seasonsContainer"></div>

        <div class="actions">
          <button class="btn btn-red" type="button" onclick="saveSeries(true)">შენახვა და GitHub-ზე ატვირთვა</button>
          <button class="btn" type="button" onclick="saveSeries(false)">მხოლოდ შენახვა</button>
          <button class="btn btn-ghost" type="button" onclick="resetSeriesForm()">გასუფთავება</button>
        </div>
      </div>
      <div>
        <label>პოსტერის პრევიუ</label>
        <div class="poster-box" id="s_preview">პოსტერის ბმულის ჩასმისას აქ გამოჩნდება</div>
      </div>
    </div>
  </div>

  <!-- TAB 3: LIST -->
  <div id="tab-list" class="card hidden">
    <div class="row" style="margin-bottom:14px;">
      <input id="listSearch" placeholder="ძებნა სათაურით..." oninput="renderList()">
      <select id="listFilter" onchange="renderList()">
        <option value="all">ყველა</option>
        <option value="movie">მხოლოდ ფილმები / ანიმაცია</option>
        <option value="series">მხოლოდ სერიალები / ანიმე</option>
      </select>
    </div>
    <div id="itemsList"></div>
  </div>

  <!-- TAB 4: FULL VOD DATABASE (docs/) -->
  <div id="tab-fulldb" class="card hidden">
    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
      <div style="font-size:13px; color:var(--muted);" id="fullDbStats">ბაზა იტვირთება...</div>
      <button class="btn btn-ghost btn-sm" type="button" onclick="loadFullDb(fullDbPage)">განახლება</button>
    </div>
    <div class="row" style="margin-bottom:14px;">
      <input id="fullDbSearch" placeholder="ძებნა სრულ ბაზაში (სათაური, წელი, ID)..." oninput="debouncedFullDbSearch()">
      <select id="fullDbFilter" onchange="loadFullDb(1)">
        <option value="all">ყველა კატეგორია</option>
        <option value="movies">ფილმები</option>
        <option value="series">სერიალები</option>
        <option value="animations">ანიმაცია</option>
        <option value="anime">ანიმე</option>
        <option value="manual">მხოლოდ ხელით გასწორებულები</option>
        <option value="hidden">დამალულები</option>
      </select>
    </div>
    <div id="fullDbList"></div>
    <div id="fullDbPager" style="display:flex; justify-content:center; align-items:center; gap:10px; margin-top:14px;"></div>
  </div>

  <!-- TAB 5: BROKEN STREAM SCANNER & REPAIR -->
  <div id="tab-broken" class="card hidden">
    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:12px;">
      <div>
        <div style="font-size:15px; font-weight:800; color:#fda4af;">დაზიანებული VOD ბმულების სკანერი და შეკეთება</div>
        <div style="font-size:12px; color:var(--muted);">პოულობს არა-HTTPS, 403/404, HTML, ვადაგასულ და კარანტინში მოხვედრილ რესურსებს</div>
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn btn-ghost btn-sm" type="button" onclick="openHiddenInFullDb()">📂 დამალულების ნახვა / აღდგენა</button>
        <button class="btn btn-red btn-sm hidden" id="btnBulkHideBroken" type="button" onclick="bulkHideBroken()">👁 ნაპოვნის დროებითი დამალვა (0)</button>
        <button class="btn btn-ok btn-sm" type="button" onclick="publishToGit()">GitHub-ზე ატვირთვა</button>
      </div>
    </div>

    <div class="row" style="margin-bottom:12px; align-items:center;">
      <select id="brokenScope">
        <option value="all">მთლიანი კატალოგი (docs + ხელით)</option>
        <option value="manual">მხოლოდ ჩემი დამატებულები</option>
        <option value="movies">მხოლოდ ფილმები / ანიმაცია</option>
        <option value="series">მხოლოდ სერიალები / ანიმე</option>
      </select>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn btn-sm" type="button" onclick="startBrokenScan('quick')">⚡ სწრაფი სკანი</button>
        <button class="btn btn-tmdb btn-sm" type="button" onclick="startBrokenScan('deep')">🌐 ღრმა HTTP/HLS სკანი</button>
        <button class="btn btn-ghost btn-sm hidden" id="btnCancelBrokenScan" type="button" onclick="cancelBrokenScan()">⏹ გაჩერება</button>
      </div>
    </div>

    <div id="brokenProgressWrap" class="hidden" style="margin-bottom:12px; background:#0b1220; border:1px solid #1e293b; border-radius:8px; padding:10px;">
      <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:6px;">
        <span id="brokenProgressText">სკანირება...</span>
        <span id="brokenProgressPct" style="color:#fde047; font-weight:700;">0%</span>
      </div>
      <div style="height:6px; background:#1e293b; border-radius:999px; overflow:hidden;">
        <div id="brokenProgressBar" style="height:100%; width:0%; background:#e11d48; transition:width 0.2s;"></div>
      </div>
    </div>

    <div class="row-3" style="margin-bottom:12px; align-items:center;">
      <input id="brokenSearch" placeholder="ფილტრი ნაპოვნ დაზიანებულებში (სათაური, მიზეზი, URL)..." oninput="brokenPage=1;renderBrokenList()">
      <select id="brokenReasonFilter" onchange="brokenPage=1;renderBrokenList()">
        <option value="all">ყველა მიზეზი / HTTP კოდი</option>
        <option value="410">HTTP 410 (ვადაგასული)</option>
        <option value="404">HTTP 404 (არ მოიძებნა)</option>
        <option value="403">HTTP 403 (აკრძალული)</option>
        <option value="timeout">Timeout / ქსელის შეცდომა</option>
        <option value="payload">HTML / გაფუჭებული HLS</option>
        <option value="other">სხვა (ცარიელი / HTTP / კარანტინი)</option>
      </select>
      <div id="brokenStats" style="font-size:13px; color:var(--muted); display:flex; align-items:center;">დააჭირე „სწრაფი სკანი“ ან „ღრმა სკანი“</div>
    </div>

    <div id="brokenList"></div>
    <div id="brokenPager" style="display:flex; justify-content:center; align-items:center; gap:10px; margin-top:14px;"></div>
  </div>

  <!-- TAB 6: SOURCE PROBE -->
  <div id="tab-probe" class="card hidden">
    <h3 style="margin:0 0 6px 0; font-size:16px;">ახალი წყაროს და HLS სტრიმის შემოწმება</h3>
    <p style="margin:0 0 14px 0; font-size:13px; color:var(--muted);">
      ამოწმებს Cloudflare/anti-bot შეზღუდვებს, <code>.m3u8</code> + პირველ <code>.ts</code> სეგმენტს (<code>Origin: https://msx.ottgeo.net</code>, <code>no-referrer</code>, <code>Range: bytes=0-1023</code>), CORS-ს და დროებით (expiring) ტოკენებს.
    </p>

    <div style="background:#0b1220; border:1px solid #1e293b; border-radius:10px; padding:14px; margin-bottom:14px;">
      <label style="display:block; font-size:14px; font-weight:700; color:#7dd3fc; margin-bottom:6px;">საიტების სწრაფი შემოწმება (1 ან ბევრი ერთდროულად)</label>
      <textarea id="probeBatchUrls" rows="4" placeholder="ჩასვი ლინკები (თითო ხაზზე თითო საიტი, მაქსიმუმ 30), მაგ:&#10;https://mykadri.ai/&#10;https://croconet.cam/&#10;https://kinogo.online/" style="width:100%; box-sizing:border-box; margin-bottom:8px; resize:vertical;"></textarea>
      <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
        <button class="btn btn-primary btn-sm" id="probeBatchBtn" onclick="runProbeBatch()">შემოწმება</button>
        <span id="probeBatchStatus" style="font-size:12px; color:var(--muted);"></span>
      </div>
      <div id="probeBatchResults" style="margin-top:10px;"></div>
    </div>

    <div style="background:#0b1220; border:1px solid #1e293b; border-radius:10px; padding:14px; margin-bottom:14px;">
      <label style="display:block; font-size:13px; font-weight:600; color:#86efac; margin-bottom:6px;">2. HLS სტრიმის (.m3u8 + პირველი .ts სეგმენტის) შემოწმება</label>
      <div class="row-2" style="margin-bottom:8px;">
        <input id="probeStreamUrl" placeholder="https://cdn.example.com/path/index.m3u8">
        <input id="probeStreamReferer" placeholder="Referer (არასავალდებულო, მაგ: https://croconet.cam/)">
      </div>
      <div style="display:flex; gap:8px;">
        <button class="btn btn-primary btn-sm" onclick="runProbeStream()">სტრიმის შემოწმება</button>
      </div>
      <div id="probeStreamResult" style="margin-top:10px; font-size:13px;"></div>
    </div>

    <div style="background:#0b1220; border:1px solid #1e293b; border-radius:10px; padding:14px;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:10px; flex-wrap:wrap;">
        <label style="font-size:13px; font-weight:600; color:#fde047; margin:0;">3. წყაროების მართვა და 1-კლიკით შევსება (profiles/*.json)</label>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-ghost btn-sm" onclick="loadProfilesList()">↻ განახლება</button>
          <button class="btn btn-ghost btn-sm hidden" id="profileSyncCancelBtn" style="color:#fca5a5;" onclick="cancelProfileSync()">■ გაჩერება</button>
        </div>
      </div>
      <div id="profilesList"></div>
      <div id="profileSyncStatus" style="margin-top:10px; font-size:12px; color:var(--muted);"></div>
      <pre id="profileSyncLog" class="hidden" style="margin:8px 0 0 0; padding:10px; background:#020617; border:1px solid #1e293b; border-radius:8px; max-height:220px; overflow:auto; font-size:11px; color:#cbd5e1; white-space:pre-wrap; word-break:break-word;"></pre>
    </div>
  </div>
</div>

<script>
const GENRES = [
  "მძაფრსიუჟეტიანი", "კომედია", "დრამა", "ფანტასტიკა", "თრილერი",
  "სათავგადასავლო", "საშინელებათა", "კრიმინალური", "მელოდრამა", "ანიმაცია", "ანიმე", "დეტექტივი"
];
let catalogData = { movies: [], series: [], has_tmdb_key: false };

function escHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

function showToast(msg, isErr) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = "toast " + (isErr ? "err" : "ok");
  el.style.display = "block";
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function toggleTmdbSettings() {
  document.getElementById("tmdbSettingsBox").classList.toggle("hidden");
}

async function saveTmdbKey() {
  const key = document.getElementById("tmdbKeyInput").value.trim();
  try {
    const r = await api("/api/tmdb/config", { tmdb_api_key: key });
    updateTmdbBadge(!!r.has_tmdb_key);
    document.getElementById("tmdbKeyInput").value = "";
    document.getElementById("tmdbSettingsBox").classList.add("hidden");
    showToast(r.has_tmdb_key ? "TMDB გასაღები შენახულია!" : "TMDB გასაღები წაიშალა.", false);
  } catch (e) {
    showToast("შეცდომა: " + e.message, true);
  }
}

function updateTmdbBadge(isOn) {
  const b = document.getElementById("statTmdb");
  b.textContent = isOn ? "TMDB: ჩართულია" : "TMDB: გასაღები საჭიროა";
  b.className = "badge" + (isOn ? " tmdb-on" : "");
}

async function searchTmdb(mediaType) {
  const prefix = mediaType === "tv" ? "s" : "m";
  const q = document.getElementById(prefix + "_tmdb_q").value.trim();
  const box = document.getElementById(prefix + "_tmdb_results");
  if (!q) { showToast("ჩაწერეთ სათაური TMDB ძებნის ველში", true); return; }
  box.innerHTML = '<div style="color:var(--muted); font-size:12px;">იძებნება TMDB-ზე...</div>';
  try {
    const res = await api("/api/tmdb/search", { query: q, media_type: mediaType });
    const hits = res.results || [];
    if (!hits.length) {
      box.innerHTML = '<div style="color:var(--muted); font-size:12px;">ვერაფერი მოიძებნა — სცადე ინგლისური სათაურით.</div>';
      return;
    }
    box.innerHTML = "";
    hits.forEach(h => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tmdb-hit";
      btn.innerHTML = `
        <img src="${escHtml(h.poster)}" onerror="this.style.visibility='hidden'">
        <div>
          <div class="tmdb-hit-title">${escHtml(h.title)}</div>
          <div class="tmdb-hit-sub">${escHtml(h.year || '—')} ${h.rating ? '• ★ ' + escHtml(h.rating) : ''}</div>
        </div>
      `;
      btn.onclick = () => fillFromTmdb(h.tmdb_id, mediaType);
      box.appendChild(btn);
    });
  } catch (e) {
    box.innerHTML = "";
    if (e.message.includes("გასაღები")) document.getElementById("tmdbSettingsBox").classList.remove("hidden");
    showToast(e.message, true);
  }
}

async function fillFromTmdb(tmdbId, mediaType) {
  const prefix = mediaType === "tv" ? "s" : "m";
  try {
    const d = await api("/api/tmdb/details", { tmdb_id: tmdbId, media_type: mediaType });
    document.getElementById(prefix + "_title_ka").value = d.title_ka || "";
    document.getElementById(prefix + "_title_en").value = d.title_en || "";
    document.getElementById(prefix + "_year").value = d.year || "";
    document.getElementById(prefix + "_rating").value = d.rating || "";
    document.getElementById(prefix + "_genre").value = d.genre || "";
    document.getElementById(prefix + "_category").value = d.category || (mediaType === "tv" ? "series" : "movies");
    document.getElementById(prefix + "_director").value = d.director || "";
    document.getElementById(prefix + "_actors").value = d.actors || "";
    document.getElementById(prefix + "_poster").value = d.poster || "";
    document.getElementById(prefix + "_desc").value = d.description || "";
    updatePreview(prefix + "_poster", prefix + "_preview");
    document.getElementById(prefix + "_tmdb_results").innerHTML = "";
    showToast("შეივსო TMDB-დან: " + (d.title_ka || d.title_en) + " — დარჩა მხოლოდ სტრიმის ბმულის ჩასმა!", false);
  } catch (e) {
    showToast("TMDB შევსების შეცდომა: " + e.message, true);
  }
}

function initGenreChips(inputId, containerId) {
  const box = document.getElementById(containerId);
  box.innerHTML = "";
  GENRES.forEach(g => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chip";
    btn.textContent = "+ " + g;
    btn.onclick = () => {
      const inp = document.getElementById(inputId);
      const cur = inp.value.split(",").map(x => x.trim()).filter(Boolean);
      if (!cur.includes(g)) cur.push(g);
      inp.value = cur.join(", ");
    };
    box.appendChild(btn);
  });
}

let fullDbPage = 1;
let fullDbTimer = null;

function switchTab(name) {
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
  ["movie", "series", "list", "fulldb", "broken", "probe"].forEach(k => {
    document.getElementById("tab-" + k).classList.toggle("hidden", k !== name);
  });
  if (name === "list") renderList();
  if (name === "fulldb") loadFullDb(fullDbPage);
  if (name === "broken") pollBrokenStatus(true);
  if (name === "probe") { loadProfilesList(); pollProfileSyncStatus(); }
}

function debouncedFullDbSearch() {
  clearTimeout(fullDbTimer);
  fullDbTimer = setTimeout(() => loadFullDb(1), 220);
}

async function loadFullDb(page) {
  fullDbPage = page || 1;
  const q = encodeURIComponent(document.getElementById("fullDbSearch").value.trim());
  const cat = encodeURIComponent(document.getElementById("fullDbFilter").value);
  const box = document.getElementById("fullDbList");
  box.innerHTML = "<p style='color:var(--muted);'>იტვირთება...</p>";
  try {
    const res = await fetch(`/api/catalog?q=${q}&category=${cat}&page=${fullDbPage}&limit=40`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "შეცდომა");
    const totalAll = (data.total_movies || 0) + (data.total_series || 0);
    document.getElementById("tabBtnFullDb").textContent = `სრული VOD ბაზა (${totalAll})`;
    document.getElementById("fullDbStats").textContent =
      `ბაზაში სულ: ${data.total_movies} ფილმი • ${data.total_series} სერიალი • დამალული: ${data.hidden_count} • ნაპოვნია: ${data.total}`;
    if (!data.items.length) {
      box.innerHTML = "<p style='color:var(--muted);'>ჩანაწერები არ მოიძებნა.</p>";
      document.getElementById("fullDbPager").innerHTML = "";
      return;
    }
    box.innerHTML = "";
    data.items.forEach(it => {
      const div = document.createElement("div");
      div.className = "list-item";
      const extra = it._kind === "series"
        ? `${Object.keys(it.seasons || {}).length} სეზონი`
        : ((it.streams && it.streams.length) ? it.streams.map(s => s.lang || "GEO").join(" / ") : "GEO");
      const badge = it._is_manual ? ' <span class="badge" style="background:#0c4a6e;color:#7dd3fc;">ხელით გასწორებული</span>' : "";
      const actionBtn = it._hidden
        ? `<button class="btn btn-ok btn-sm" type="button">აღდგენა</button>`
        : `<button class="btn btn-red btn-sm" type="button">დამალვა</button>`;
      div.innerHTML = `
        <img src="${escHtml(it.poster || '')}" onerror="this.style.visibility='hidden'">
        <div class="list-meta">
          <div class="list-title">${escHtml(it.title_ka || it.title_en)}${badge}</div>
          <div class="list-sub">${escHtml(it.category || '')} • ${escHtml(it.year || '-')} • ${escHtml(extra)}${it.rating ? ' • ★ ' + escHtml(it.rating) : ''} • ID: ${escHtml(it.id || '')}</div>
        </div>
        <button class="btn btn-ghost btn-sm" type="button">რედაქტირება</button>
        ${actionBtn}
      `;
      const btns = div.querySelectorAll("button");
      btns[0].onclick = () => {
        editItem(it);
        showToast("რედაქტირება: შენახვისას ჩაანაცვლებს ბაზაში არსებულ ჩანაწერს (priority 0)", false);
      };
      btns[1].onclick = () => toggleHideDbItem(it.id, it.title_ka || it.title_en, !it._hidden);
      box.appendChild(div);
    });
    const pager = document.getElementById("fullDbPager");
    pager.innerHTML = "";
    if (data.pages > 1) {
      const prev = document.createElement("button");
      prev.className = "btn btn-ghost btn-sm";
      prev.textContent = "← წინა";
      prev.disabled = data.page <= 1;
      prev.onclick = () => loadFullDb(data.page - 1);
      const info = document.createElement("span");
      info.style.fontSize = "13px";
      info.style.color = "var(--muted)";
      info.textContent = `გვერდი ${data.page} / ${data.pages}`;
      const next = document.createElement("button");
      next.className = "btn btn-ghost btn-sm";
      next.textContent = "შემდეგი →";
      next.disabled = data.page >= data.pages;
      next.onclick = () => loadFullDb(data.page + 1);
      pager.appendChild(prev);
      pager.appendChild(info);
      pager.appendChild(next);
    }
  } catch (e) {
    box.innerHTML = `<p style='color:#fca5a5;'>შეცდომა: ${escHtml(e.message)}</p>`;
  }
}

async function toggleHideDbItem(id, title, hide) {
  const msg = hide
    ? `დავმალოთ "${title}" VOD ბაზიდან? (GitHub-ზე ატვირთვის შემდეგ გაქრება)`
    : `აღვადგინოთ "${title}" VOD ბაზაში?`;
  if (!confirm(msg)) return;
  try {
    await api("/api/hide", { id, hidden: hide });
    await loadFullDb(fullDbPage);
    showToast((hide ? "დამალულია: " : "აღდგენილია: ") + title + " — ბაზაში ასახვისთვის დააჭირე „GitHub-ზე ატვირთვა“", false);
  } catch (e) {
    showToast("შეცდომა: " + e.message, true);
  }
}

function updatePreview(inputId, boxId) {
  const u = document.getElementById(inputId).value.trim();
  const box = document.getElementById(boxId);
  if (u.startsWith("https://")) {
    box.innerHTML = "";
    const img = document.createElement("img");
    img.src = u;
    img.alt = "Poster";
    img.onerror = () => { box.textContent = "პოსტერი ვერ ჩაიტვირთა"; };
    box.appendChild(img);
  } else {
    box.textContent = "პოსტერის ბმულის ჩასმისას აქ გამოჩნდება";
  }
}

async function api(path, body) {
  const opts = body !== undefined
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : { method: "GET" };
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

async function probeField(urlId, corsId, msgId) {
  const u = document.getElementById(urlId).value.trim();
  const msg = document.getElementById(msgId);
  if (!u) { msg.textContent = "ჩასვით HTTPS ბმული"; return; }
  msg.textContent = "მოწმდება...";
  try {
    const r = await api("/api/probe", { url: u });
    document.getElementById(corsId).checked = !!r.cors;
    msg.textContent = (r.ok ? "OK: " : "პრობლემა: ") + r.message;
    msg.style.color = r.ok ? "#4ade80" : "#f87171";
  } catch (e) {
    msg.textContent = "შეცდომა: " + e.message;
    msg.style.color = "#f87171";
  }
}

async function loadCatalog() {
  try {
    catalogData = await api("/api/items");
    document.getElementById("statMovies").textContent = catalogData.movies.length + " ფილმი";
    document.getElementById("statSeries").textContent = catalogData.series.length + " სერიალი";
    updateTmdbBadge(!!catalogData.has_tmdb_key);
    renderList();
  } catch (e) {
    showToast("კატალოგის წაკითხვა ვერ მოხერხდა: " + e.message, true);
  }
}

function resetMovieForm() {
  ["m_id","m_tmdb_q","m_title_ka","m_title_en","m_year","m_rating","m_director","m_genre","m_actors","m_poster","m_desc","m_s1","m_s2","m_s3"].forEach(id => {
    document.getElementById(id).value = "";
  });
  ["m_s1_cors","m_s2_cors","m_s3_cors"].forEach(id => document.getElementById(id).checked = false);
  ["m_probe_1","m_probe_2","m_probe_3"].forEach(id => document.getElementById(id).textContent = "");
  document.getElementById("m_tmdb_results").innerHTML = "";
  document.getElementById("m_s1_lang").value = "GEO";
  document.getElementById("m_s2_lang").value = "ENG";
  document.getElementById("m_s3_lang").value = "RUS";
  document.getElementById("m_category").value = "movies";
  document.getElementById("m_quality").value = "FHD";
  updatePreview("m_poster", "m_preview");
}

async function saveMovie(andPublish) {
  const streams = [
    { url: document.getElementById("m_s1").value.trim(), cors: document.getElementById("m_s1_cors").checked, lang: document.getElementById("m_s1_lang").value },
    { url: document.getElementById("m_s2").value.trim(), cors: document.getElementById("m_s2_cors").checked, lang: document.getElementById("m_s2_lang").value },
    { url: document.getElementById("m_s3").value.trim(), cors: document.getElementById("m_s3_cors").checked, lang: document.getElementById("m_s3_lang").value }
  ].filter(s => s.url);

  const payload = {
    id: document.getElementById("m_id").value.trim(),
    type: "movie",
    title_ka: document.getElementById("m_title_ka").value.trim(),
    title_en: document.getElementById("m_title_en").value.trim(),
    category: document.getElementById("m_category").value,
    year: document.getElementById("m_year").value.trim(),
    rating: document.getElementById("m_rating").value.trim(),
    quality: document.getElementById("m_quality").value,
    director: document.getElementById("m_director").value.trim(),
    genre: document.getElementById("m_genre").value.trim(),
    actors: document.getElementById("m_actors").value.trim(),
    poster: document.getElementById("m_poster").value.trim(),
    description: document.getElementById("m_desc").value.trim(),
    streams
  };
  try {
    const saved = await api("/api/save", payload);
    await loadCatalog();
    resetMovieForm();
    if (andPublish) {
      await publishToGit("შენახულია: " + saved.item.title_ka + "\n\n");
    } else {
      showToast("შენახულია ლოკალურად: " + saved.item.title_ka, false);
    }
  } catch (e) {
    showToast("შეცდომა: " + e.message, true);
  }
}

function addSeasonBox(seasonNum, episodes) {
  const cont = document.getElementById("seasonsContainer");
  const num = seasonNum || (cont.children.length + 1);
  const box = document.createElement("div");
  box.className = "season-box";
  box.innerHTML = `
    <div class="season-head">
      <div style="display:flex; align-items:center; gap:8px;">
        <strong>სეზონი</strong>
        <input type="number" min="1" class="s-num" value="${num}" style="width:74px; padding:6px 8px;">
      </div>
      <div style="display:flex; gap:6px; flex-wrap:wrap;">
        <button type="button" class="btn btn-ghost btn-sm" onclick="addEpisodeRow(this.closest('.season-box'))">+ ეპიზოდი</button>
        <button type="button" class="btn btn-ghost btn-sm" onclick="toggleBulkBox(this.closest('.season-box'))">მასობრივი ჩასმა</button>
        <button type="button" class="btn btn-red btn-sm" onclick="this.closest('.season-box').remove()">წაშლა</button>
      </div>
    </div>
    <div class="bulk-area hidden" style="margin-bottom:10px;">
      <textarea class="bulk-urls" placeholder="ჩასვით ეპიზოდების HTTPS ბმულები (თითო ხაზზე 1 სერია)..."></textarea>
      <button type="button" class="btn btn-sm" style="margin-top:6px;" onclick="applyBulkUrls(this.closest('.season-box'))">ხაზების დამატება სერიებად</button>
    </div>
    <div class="eps-list"></div>
  `;
  cont.appendChild(box);
  if (Array.isArray(episodes) && episodes.length) {
    episodes.forEach(ep => addEpisodeRow(box, ep));
  } else {
    addEpisodeRow(box);
  }
}

function toggleBulkBox(seasonBox) {
  seasonBox.querySelector(".bulk-area").classList.toggle("hidden");
}

function applyBulkUrls(seasonBox) {
  const ta = seasonBox.querySelector(".bulk-urls");
  const lines = ta.value.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
  if (!lines.length) return;
  const list = seasonBox.querySelector(".eps-list");
  if (list.children.length === 1 && !list.children[0].querySelector(".ep-url").value.trim()) {
    list.innerHTML = "";
  }
  lines.forEach(u => {
    const nextNum = list.children.length + 1;
    addEpisodeRow(seasonBox, { episode: nextNum, title: "სერია " + nextNum, stream_url: u, cors: false });
  });
  ta.value = "";
  seasonBox.querySelector(".bulk-area").classList.add("hidden");
}

function addEpisodeRow(seasonBox, ep) {
  const list = seasonBox.querySelector(".eps-list");
  const idx = (ep && ep.episode) ? ep.episode : (list.children.length + 1);
  const row = document.createElement("div");
  row.className = "ep-row";
  row.innerHTML = `
    <input type="number" min="1" class="ep-num" value="${idx}" title="ეპიზოდის ნომერი">
    <input class="ep-title" value="${escHtml((ep && ep.title) ? ep.title : ('სერია ' + idx))}" placeholder="სათაური">
    <input class="ep-url" value="${escHtml((ep && ep.stream_url) ? ep.stream_url : '')}" placeholder="https://.../ep.m3u8">
    <label class="cors-pill"><input type="checkbox" class="ep-cors" ${(ep && ep.cors) ? "checked" : ""}> CORS</label>
    <button type="button" class="btn btn-ghost btn-sm" onclick="this.closest('.ep-row').remove()">✕</button>
  `;
  list.appendChild(row);
}

function resetSeriesForm() {
  ["s_id","s_tmdb_q","s_title_ka","s_title_en","s_year","s_rating","s_director","s_genre","s_actors","s_poster","s_desc"].forEach(id => {
    document.getElementById(id).value = "";
  });
  document.getElementById("s_tmdb_results").innerHTML = "";
  document.getElementById("s_category").value = "series";
  document.getElementById("s_quality").value = "FHD";
  document.getElementById("seasonsContainer").innerHTML = "";
  addSeasonBox(1);
  updatePreview("s_poster", "s_preview");
}

async function saveSeries(andPublish) {
  const seasons = {};
  document.querySelectorAll("#seasonsContainer .season-box").forEach(sb => {
    const sNum = String(sb.querySelector(".s-num").value || "1").trim();
    const eps = [];
    sb.querySelectorAll(".ep-row").forEach(er => {
      const u = er.querySelector(".ep-url").value.trim();
      if (!u) return;
      eps.push({
        episode: parseInt(er.querySelector(".ep-num").value || (eps.length + 1), 10),
        title: er.querySelector(".ep-title").value.trim() || ("სერია " + (eps.length + 1)),
        stream_url: u,
        cors: er.querySelector(".ep-cors").checked
      });
    });
    if (eps.length) seasons[sNum] = eps;
  });

  const payload = {
    id: document.getElementById("s_id").value.trim(),
    type: "series",
    title_ka: document.getElementById("s_title_ka").value.trim(),
    title_en: document.getElementById("s_title_en").value.trim(),
    category: document.getElementById("s_category").value,
    year: document.getElementById("s_year").value.trim(),
    rating: document.getElementById("s_rating").value.trim(),
    quality: document.getElementById("s_quality").value,
    director: document.getElementById("s_director").value.trim(),
    genre: document.getElementById("s_genre").value.trim(),
    actors: document.getElementById("s_actors").value.trim(),
    poster: document.getElementById("s_poster").value.trim(),
    description: document.getElementById("s_desc").value.trim(),
    seasons
  };
  try {
    const saved = await api("/api/save", payload);
    await loadCatalog();
    resetSeriesForm();
    if (andPublish) {
      await publishToGit("შენახულია: " + saved.item.title_ka + "\n\n");
    } else {
      showToast("შენახულია ლოკალურად: " + saved.item.title_ka, false);
    }
  } catch (e) {
    showToast("შეცდომა: " + e.message, true);
  }
}

function renderList() {
  const q = document.getElementById("listSearch").value.trim().toLowerCase();
  const flt = document.getElementById("listFilter").value;
  const cont = document.getElementById("itemsList");
  const all = [
    ...catalogData.movies.map(m => ({ ...m, _kind: "movie" })),
    ...catalogData.series.map(s => ({ ...s, _kind: "series" }))
  ].filter(it => {
    if (flt !== "all" && it._kind !== flt) return false;
    if (q && !((it.title_ka || "") + " " + (it.title_en || "")).toLowerCase().includes(q)) return false;
    return true;
  });

  if (!all.length) {
    cont.innerHTML = '<div style="color:var(--muted); padding:20px; text-align:center;">ხელით დამატებული ჩანაწერები ჯერ არ არის.</div>';
    return;
  }
  cont.innerHTML = "";
  all.forEach(it => {
    const div = document.createElement("div");
    div.className = "list-item";
    const info = it._kind === "series"
      ? `${Object.keys(it.seasons || {}).length} სეზონი`
      : ((it.streams && it.streams.length) ? it.streams.map(s => s.lang || "GEO").join(" / ") : "GEO");
    div.innerHTML = `
      <img src="${escHtml(it.poster || '')}" onerror="this.style.visibility='hidden'">
      <div class="list-meta">
        <div class="list-title">${escHtml(it.title_ka || it.title_en)} ${it.year ? '(' + escHtml(it.year) + ')' : ''}</div>
        <div class="list-sub">${escHtml(it.category)} • ${escHtml(it.quality || 'HD')} • ${info} ${it.rating ? '• ★ ' + escHtml(it.rating) : ''}</div>
      </div>
      <div style="display:flex; gap:8px;">
        <button class="btn btn-ghost btn-sm">რედაქტირება</button>
        <button class="btn btn-red btn-sm">წაშლა</button>
      </div>
    `;
    const btns = div.querySelectorAll("button");
    btns[0].onclick = () => editItem(it);
    btns[1].onclick = () => deleteItem(it._kind, it.id, it.title_ka || it.title_en);
    cont.appendChild(div);
  });
}

function editItem(it) {
  if (it._kind === "movie") {
    resetMovieForm();
    document.getElementById("m_id").value = it.id || "";
    document.getElementById("m_title_ka").value = it.title_ka || "";
    document.getElementById("m_title_en").value = it.title_en || "";
    document.getElementById("m_category").value = it.category || "movies";
    document.getElementById("m_year").value = it.year || "";
    document.getElementById("m_rating").value = it.rating || "";
    document.getElementById("m_quality").value = it.quality || "FHD";
    document.getElementById("m_director").value = it.director || "";
    document.getElementById("m_genre").value = it.genre || "";
    document.getElementById("m_actors").value = Array.isArray(it.actors) ? it.actors.join(", ") : (it.actors || "");
    document.getElementById("m_poster").value = it.poster || "";
    document.getElementById("m_desc").value = it.description || "";
    const sts = (it.streams && it.streams.length) ? it.streams : (it.stream_url ? [{ url: it.stream_url, cors: !!it.cors }] : []);
    sts.slice(0, 3).forEach((s, i) => {
      document.getElementById("m_s" + (i + 1)).value = s.url || "";
      document.getElementById("m_s" + (i + 1) + "_cors").checked = !!s.cors;
      const langSel = document.getElementById("m_s" + (i + 1) + "_lang");
      if (langSel && s.lang) langSel.value = String(s.lang).toUpperCase();
    });
    updatePreview("m_poster", "m_preview");
    switchTab("movie");
  } else {
    resetSeriesForm();
    document.getElementById("s_id").value = it.id || "";
    document.getElementById("s_title_ka").value = it.title_ka || "";
    document.getElementById("s_title_en").value = it.title_en || "";
    document.getElementById("s_category").value = it.category || "series";
    document.getElementById("s_year").value = it.year || "";
    document.getElementById("s_rating").value = it.rating || "";
    document.getElementById("s_quality").value = it.quality || "FHD";
    document.getElementById("s_director").value = it.director || "";
    document.getElementById("s_genre").value = it.genre || "";
    document.getElementById("s_actors").value = Array.isArray(it.actors) ? it.actors.join(", ") : (it.actors || "");
    document.getElementById("s_poster").value = it.poster || "";
    document.getElementById("s_desc").value = it.description || "";
    document.getElementById("seasonsContainer").innerHTML = "";
    const keys = Object.keys(it.seasons || {}).sort((a, b) => Number(a) - Number(b));
    if (keys.length) keys.forEach(k => addSeasonBox(k, it.seasons[k]));
    else addSeasonBox(1);
    updatePreview("s_poster", "s_preview");
    switchTab("series");
  }
}

async function deleteItem(kind, id, title) {
  if (!confirm("წავშალოთ \"" + title + "\"?")) return;
  try {
    await api("/api/delete", { type: kind, id });
    await loadCatalog();
    showToast("წაიშალა: " + title + " (GitHub-ზე ასახვისთვის დააჭირე „GitHub-ზე ატვირთვა“)", false);
  } catch (e) {
    showToast("წაშლის შეცდომა: " + e.message, true);
  }
}

async function publishToGit(prefix) {
  const btn = document.getElementById("btnPublishTop");
  btn.disabled = true;
  btn.textContent = "იტვირთება...";
  try {
    const res = await api("/api/publish", {});
    showToast((prefix || "") + (res.logs || "დასრულდა"), !res.ok);
    if (res.ok) {
      await loadCatalog();
      loadFullDb(fullDbPage);
    }
  } catch (e) {
    showToast("ატვირთვის შეცდომა: " + e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "GitHub-ზე ატვირთვა";
  }
}

initGenreChips("m_genre", "m_genre_chips");
initGenreChips("s_genre", "s_genre_chips");
addSeasonBox(1);
let brokenState = { running: false, items: [], total: 0, scanned: 0 };
let brokenPage = 1;
const BROKEN_PAGE_SIZE = 50;
let brokenPollTimer = null;

async function startBrokenScan(mode) {
  const scope = document.getElementById("brokenScope").value;
  try {
    const res = await api("/api/broken/scan", { mode, scope });
    brokenState = res;
    updateBrokenUi();
    if (res.running) {
      clearInterval(brokenPollTimer);
      brokenPollTimer = setInterval(() => pollBrokenStatus(false), 900);
    } else {
      showToast(`სკანი დასრულდა: ${res.broken_count} დაზიანებული (${res.total}-დან)`, res.broken_count > 0);
    }
  } catch (e) {
    showToast("სკანის შეცდომა: " + e.message, true);
  }
}

async function cancelBrokenScan() {
  try {
    brokenState = await api("/api/broken/cancel", {});
    clearInterval(brokenPollTimer);
    updateBrokenUi();
    showToast("სკანირება შეჩერდა", false);
  } catch (e) {}
}

async function pollBrokenStatus(autoQuickIfEmpty) {
  try {
    const res = await fetch("/api/broken/status");
    const data = await res.json();
    brokenState = data;
    updateBrokenUi();
    if (!data.running) {
      clearInterval(brokenPollTimer);
      if (autoQuickIfEmpty && !data.finished_at && data.total === 0) {
        startBrokenScan("quick");
      }
    }
  } catch (e) {}
}

function updateBrokenUi() {
  const badge = document.getElementById("brokenTabCnt");
  if (badge) {
    badge.textContent = String(brokenState.broken_count || 0);
    badge.style.display = (brokenState.broken_count > 0) ? "inline-block" : "none";
  }
  const cancelBtn = document.getElementById("btnCancelBrokenScan");
  if (cancelBtn) cancelBtn.classList.toggle("hidden", !brokenState.running);
  const pWrap = document.getElementById("brokenProgressWrap");
  if (pWrap) pWrap.classList.toggle("hidden", !brokenState.running && brokenState.total === 0);
  const pct = brokenState.total > 0 ? Math.round((brokenState.scanned / brokenState.total) * 100) : 0;
  document.getElementById("brokenProgressBar").style.width = pct + "%";
  document.getElementById("brokenProgressPct").textContent = pct + "%";
  document.getElementById("brokenProgressText").textContent = brokenState.running
    ? `მიმდინარეობს ${brokenState.mode === "deep" ? "ღრმა" : "სწრაფი"} სკანი: ${brokenState.scanned} / ${brokenState.total} • ნაპოვნია ${brokenState.broken_count}`
    : `დასრულებულია (${brokenState.scanned} / ${brokenState.total}) • დაზიანებული: ${brokenState.broken_count}`;
  document.getElementById("brokenStats").textContent = `ნაპოვნია ${brokenState.broken_count || 0} დაზიანებული რესურსი`;
  renderBrokenList();
}

function getFilteredBrokenRows() {
  const q = (document.getElementById("brokenSearch").value || "").trim().toLowerCase();
  const rf = (document.getElementById("brokenReasonFilter") ? document.getElementById("brokenReasonFilter").value : "all");
  return (brokenState.items || []).filter(r => {
    const reasonLow = String(r.reason || "").toLowerCase();
    if (rf === "410" && !reasonLow.includes("410")) return false;
    if (rf === "404" && !reasonLow.includes("404")) return false;
    if (rf === "403" && !reasonLow.includes("403")) return false;
    if (rf === "timeout" && !(reasonLow.includes("timeout") || reasonLow.includes("timed out") || reasonLow.includes("ქსელ") || reasonLow.includes("connection"))) return false;
    if (rf === "payload" && !(reasonLow.includes("html") || reasonLow.includes("extm3u") || reasonLow.includes("hls") || reasonLow.includes("mp4"))) return false;
    if (rf === "other" && (reasonLow.includes("410") || reasonLow.includes("404") || reasonLow.includes("403") || reasonLow.includes("timeout") || reasonLow.includes("html"))) return false;
    if (!q) return true;
    const blob = `${r.title_ka} ${r.title_en} ${r.reason} ${r.id} ${(r.failed_urls || []).map(u => u.url).join(" ")}`.toLowerCase();
    return blob.includes(q);
  });
}

function openHiddenInFullDb() {
  const sel = document.getElementById("fullDbFilter");
  if (sel) sel.value = "hidden";
  fullDbPage = 1;
  switchTab("fulldb");
}

async function bulkHideBroken() {
  const rows = getFilteredBrokenRows();
  if (!rows.length) {
    showToast("დასამალი ჩანაწერები არ არის", true);
    return;
  }
  const msg = `დროებით დავმალოთ ${rows.length} დაზიანებული ჩანაწერი (hidden_ids.json)?\nმოგვიანებით „სრული VOD ბაზა → დამალულები“-დან ნებისმიერ დროს შეძლებ აღდგენას.`;
  if (!confirm(msg)) return;
  const ids = rows.map(r => r.id).filter(Boolean);
  const btn = document.getElementById("btnBulkHideBroken");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/broken/hide-bulk", { ids, hidden: true });
    const hiddenSet = new Set(ids);
    brokenState.items = (brokenState.items || []).filter(x => !hiddenSet.has(x.id));
    brokenState.broken_count = brokenState.items.length;
    brokenPage = 1;
    updateBrokenUi();
    showToast(`დროებით დაიმალა ${res.changed} ჩანაწერი (სულ დამალული: ${res.hidden_count}) — კატალოგში ასახვისთვის დააჭირე „GitHub-ზე ატვირთვა“`, false);
  } catch (e) {
    showToast("მასობრივი დამალვის შეცდომა: " + e.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderBrokenList() {
  const box = document.getElementById("brokenList");
  const pager = document.getElementById("brokenPager");
  if (!box) return;
  const rows = getFilteredBrokenRows();
  const bulkBtn = document.getElementById("btnBulkHideBroken");
  if (bulkBtn) {
    bulkBtn.classList.toggle("hidden", rows.length === 0);
    bulkBtn.textContent = `👁 ნაპოვნის დროებითი დამალვა (${rows.length})`;
  }
  const totalPages = Math.max(1, Math.ceil(rows.length / BROKEN_PAGE_SIZE));
  if (brokenPage > totalPages) brokenPage = totalPages;
  if (brokenPage < 1) brokenPage = 1;
  box.innerHTML = "";
  if (pager) pager.innerHTML = "";
  if (!rows.length) {
    box.innerHTML = `<p style="color:var(--muted);">${brokenState.total > 0 ? "ამ ფილტრით დაზიანებული ბმული ვერ მოიძებნა ✓" : "ჯერ სკანი არ გაშვებულა."}</p>`;
    return;
  }
  const startIdx = (brokenPage - 1) * BROKEN_PAGE_SIZE;
  rows.slice(startIdx, startIdx + BROKEN_PAGE_SIZE).forEach((r, idx) => {
    const div = document.createElement("div");
    div.className = "list-item";
    div.style.flexDirection = "column";
    div.style.alignItems = "stretch";
    div.style.gap = "8px";
    const firstUrl = (r.failed_urls && r.failed_urls[0]) ? r.failed_urls[0].url : "";
    const inpId = "brk_url_" + idx;
    const probeId = "brk_prb_" + idx;
    div.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap;">
        <div class="list-meta">
          <div class="list-title">${escHtml(r.title_ka)} ${r.year ? "(" + escHtml(r.year) + ")" : ""} <span style="font-size:11px; color:#94a3b8;">[${escHtml(r.category)}]</span></div>
          <div class="list-sub" style="color:#fda4af; font-weight:700;">✖ ${escHtml(r.reason)}</div>
          <div class="list-sub" style="word-break:break-all; font-family:monospace; font-size:11px;">${escHtml(firstUrl || "(ბმული ცარიელია)")}</div>
        </div>
        <div style="display:flex; gap:6px; flex-wrap:wrap;">
          <button class="btn btn-ghost btn-sm" type="button" data-act="edit">✏️ სრული რედაქტირება</button>
          <button class="btn btn-red btn-sm" type="button" data-act="hide">👁 დამალვა</button>
        </div>
      </div>
      ${r.kind === "movie" ? `
      <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
        <input id="${inpId}" value="${escHtml(firstUrl)}" placeholder="ჩასვი ახალი გამართული https://... (.m3u8 / .mp4)" style="flex:1; min-width:240px;">
        <button class="btn btn-ghost btn-sm" type="button" data-act="probe">🔍 ტესტი</button>
        <button class="btn btn-sm" type="button" data-act="save">💾 შენახვა</button>
      </div>
      <div id="${probeId}" style="font-size:12px; color:var(--muted);"></div>
      ` : ""}
    `;
    div.querySelector('[data-act="edit"]').onclick = () => editItem(r.item);
    div.querySelector('[data-act="hide"]').onclick = async () => {
      if (!confirm(`დავმალოთ "${r.title_ka || r.id}" კატალოგიდან?`)) return;
      await api("/api/hide", { id: r.id, hidden: true });
      brokenState.items = brokenState.items.filter(x => x.id !== r.id);
      brokenState.broken_count = brokenState.items.length;
      updateBrokenUi();
      showToast("დაიმალა: " + r.title_ka + " (ასახვისთვის დააჭირე GitHub-ზე ატვირთვას)", false);
    };
    const prbBtn = div.querySelector('[data-act="probe"]');
    if (prbBtn) {
      prbBtn.onclick = async () => {
        const u = document.getElementById(inpId).value.trim();
        const stEl = document.getElementById(probeId);
        stEl.textContent = "მოწმდება...";
        const p = await api("/api/probe", { url: u });
        stEl.style.color = p.ok ? "#4ade80" : "#f87171";
        stEl.textContent = (p.ok ? "✓ " : "✖ ") + p.message;
        stEl.dataset.cors = p.cors ? "1" : "0";
      };
    }
    const svBtn = div.querySelector('[data-act="save"]');
    if (svBtn) {
      svBtn.onclick = async () => {
        const u = document.getElementById(inpId).value.trim();
        const stEl = document.getElementById(probeId);
        try {
          await api("/api/broken/repair", {
            id: r.id, type: r.kind, stream_url: u,
            cors: stEl.dataset.cors === "1", item: r.item
          });
          brokenState.items = brokenState.items.filter(x => x.id !== r.id);
          brokenState.broken_count = brokenState.items.length;
          updateBrokenUi();
          await loadCatalog();
          showToast("შეკეთდა: " + r.title_ka + " — ახლა დააჭირე „GitHub-ზე ატვირთვა“", false);
        } catch (e) {
          showToast("შეცდომა: " + e.message, true);
        }
      };
    }
    box.appendChild(div);
  });
  if (pager && totalPages > 1) {
    const prev = document.createElement("button");
    prev.className = "btn btn-ghost btn-sm";
    prev.textContent = "← წინა";
    prev.disabled = brokenPage <= 1;
    prev.onclick = () => { brokenPage--; renderBrokenList(); window.scrollTo({ top: 0, behavior: "smooth" }); };
    const info = document.createElement("span");
    info.style.fontSize = "13px";
    info.style.color = "var(--muted)";
    info.textContent = `გვერდი ${brokenPage} / ${totalPages} (${rows.length} ჩანაწერი)`;
    const next = document.createElement("button");
    next.className = "btn btn-ghost btn-sm";
    next.textContent = "შემდეგი →";
    next.disabled = brokenPage >= totalPages;
    next.onclick = () => { brokenPage++; renderBrokenList(); window.scrollTo({ top: 0, behavior: "smooth" }); };
    pager.appendChild(prev);
    pager.appendChild(info);
    pager.appendChild(next);
  }
}

function _probeAddLine(parent, text, color) {
  const div = document.createElement("div");
  div.style.marginTop = "4px";
  if (color) div.style.color = color;
  div.textContent = text;
  parent.appendChild(div);
}

function _probeClear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
}

async function runProbeBatch() {
  const ta = document.getElementById("probeBatchUrls");
  const btn = document.getElementById("probeBatchBtn");
  const stEl = document.getElementById("probeBatchStatus");
  const out = document.getElementById("probeBatchResults");
  _probeClear(out);
  const urls = (ta.value || "")
    .split(/\r?\n/)
    .map(s => s.trim())
    .filter(Boolean);
  if (!urls.length) {
    stEl.style.color = "#fca5a5";
    stEl.textContent = "ჩასვი მინიმუმ 1 საიტის ლინკი.";
    return;
  }
  btn.disabled = true;
  stEl.style.color = "#fde047";
  stEl.textContent = `მოწმდება ${urls.length} საიტი...`;
  try {
    const r = await api("/api/source/probe-batch", { urls });
    const rows = r.results || [];
    const good = rows.filter(x => x.status_key === "pass").length;
    const apk = rows.filter(x => x.status_key === "apk").length;
    const open = rows.filter(x => x.status_key === "open").length;
    const bad = rows.filter(x => x.status_key === "blocked" || x.status_key === "error").length;
    stEl.style.color = "#e2e8f0";
    stEl.textContent = `დასრულდა: ${rows.length} საიტი | ✅ ${good} | 📱 ${apk} | ℹ ${open} | ❌ ${bad}`;

    rows.forEach(item => {
      const card = document.createElement("div");
      card.style.cssText = "display:flex; justify-content:space-between; align-items:center; gap:10px; padding:9px 11px; margin-bottom:6px; background:#020617; border:1px solid #1e293b; border-radius:8px; flex-wrap:wrap;";
      if (item.status_key === "pass") card.style.borderColor = "#10b981";
      else if (item.status_key === "apk") card.style.borderColor = "#f59e0b";
      else if (item.status_key === "blocked" || item.status_key === "error") card.style.borderColor = "#7f1d1d";

      const left = document.createElement("div");
      left.style.cssText = "min-width:220px; flex:1;";
      const top = document.createElement("div");
      top.style.cssText = "display:flex; align-items:center; gap:8px; flex-wrap:wrap;";
      const badge = document.createElement("span");
      badge.style.cssText = "font-size:12px; font-weight:700;";
      badge.style.color = item.status_key === "pass" ? "#86efac" : (item.status_key === "apk" ? "#fde047" : (item.status_key === "open" ? "#7dd3fc" : "#fca5a5"));
      badge.textContent = item.label || item.status_key;
      const urlEl = document.createElement("span");
      urlEl.style.cssText = "font-size:13px; font-weight:600; color:#e2e8f0;";
      urlEl.textContent = item.final_url || item.url;
      top.appendChild(badge);
      top.appendChild(urlEl);

      const meta = document.createElement("div");
      meta.style.cssText = "font-size:11px; color:var(--muted); margin-top:3px;";
      const parts = [];
      if (item.is_dle_hint !== undefined) parts.push(item.is_dle_hint ? "DLE ✓" : "არა-DLE");
      if (item.title) parts.push(item.title.slice(0, 60));
      if (item.stream_verdict) parts.push("სტრიმი: " + item.stream_verdict);
      if (item.error) parts.push(item.error);
      meta.textContent = parts.join("  |  ");
      left.appendChild(top);
      left.appendChild(meta);

      const right = document.createElement("div");
      right.style.cssText = "display:flex; gap:6px; align-items:center;";
      if (item.status_key !== "blocked" && item.status_key !== "error") {
        const addBtn = document.createElement("button");
        addBtn.className = "btn btn-ghost btn-sm";
        addBtn.textContent = "+ პროფილი";
        addBtn.onclick = async () => {
          addBtn.disabled = true;
          try {
            const nameGuess = (item.slug || "site").replace(/[^a-z0-9_-]/g, "");
            const pr = await api("/api/source/probe-site", {
              url: item.final_url || item.url,
              write_profile: nameGuess,
              priority: 2,
            });
            if (pr.profile_created) {
              addBtn.textContent = "დამატებულია ✓";
              loadProfilesList();
            } else {
              addBtn.textContent = pr.profile_error || "შეცდომა";
            }
          } catch (e) {
            addBtn.textContent = "შეცდომა";
          }
        };
        right.appendChild(addBtn);
      }
      card.appendChild(left);
      card.appendChild(right);
      out.appendChild(card);
    });
  } catch (e) {
    stEl.style.color = "#fca5a5";
    stEl.textContent = "შეცდომა: " + e.message;
  } finally {
    btn.disabled = false;
  }
}

async function runProbeSite(createProfile) {
  const url = document.getElementById("probeSiteUrl").value.trim();
  const out = document.getElementById("probeSiteResult");
  const banner = document.getElementById("probeSiteVerdict");
  _probeClear(out);
  if (banner) { banner.classList.add("hidden"); banner.textContent = ""; }
  if (!url) { _probeAddLine(out, "ჩაწერე საიტის ლინკი.", "#fca5a5"); return; }
  const payload = { url, auto_stream: true };
  if (createProfile) {
    const pname = document.getElementById("probeProfileName").value.trim();
    if (!pname) { _probeAddLine(out, "ჩაწერე პროფილის მოკლე სახელი (მაგ: newsite).", "#fca5a5"); return; }
    payload.write_profile = pname;
    payload.priority = parseInt(document.getElementById("probeProfilePrio").value || "2", 10) || 2;
  }
  _probeAddLine(out, "მოწმდება საიტი და ვიდეო სტრიმი...", "var(--muted)");
  try {
    const r = await api("/api/source/probe-site", payload);
    _probeClear(out);
    const s = r.site || {};
    const auto = r.auto_stream || null;
    if (banner) {
      banner.classList.remove("hidden");
      if (s.gated_by_challenge) {
        banner.style.cssText = "margin-top:10px; padding:10px 12px; border-radius:8px; font-size:14px; font-weight:700; background:rgba(225,29,72,0.18); border:1px solid #e11d48; color:#fda4af;";
        banner.textContent = "❌ არ გამოდგება — საიტს აქვს Cloudflare anti-bot დაცვა";
      } else if (auto && (auto.verdict === "PASS" || auto.verdict === "PASS_MIXED_CONTENT_APK")) {
        banner.style.cssText = "margin-top:10px; padding:10px 12px; border-radius:8px; font-size:14px; font-weight:700; background:rgba(16,185,129,0.16); border:1px solid #10b981; color:#86efac;";
        banner.textContent = "✅ გამოდგება — ვიდეო სტრიმი მუშაობს!";
      } else if (auto && (auto.verdict === "ANDROID_APK_WITH_REFERER" || auto.verdict === "ANDROID_APK_ONLY")) {
        banner.style.cssText = "margin-top:10px; padding:10px 12px; border-radius:8px; font-size:14px; font-weight:700; background:rgba(245,158,11,0.16); border:1px solid #f59e0b; color:#fde047;";
        banner.textContent = "📱 გამოდგება მხოლოდ Android APK-ზე (Web/Smart TV ბრაუზერში დაბლოკილია)";
      } else if (auto && auto.verdict === "EXPIRING_TOKEN") {
        banner.style.cssText = "margin-top:10px; padding:10px 12px; border-radius:8px; font-size:14px; font-weight:700; background:rgba(245,158,11,0.16); border:1px solid #f59e0b; color:#fde047;";
        banner.textContent = "⚠ დროებითი ტოკენი — სტატიკურად ბაზაში ვერ შეინახება";
      } else if (auto && auto.verdict === "BLOCKED") {
        banner.style.cssText = "margin-top:10px; padding:10px 12px; border-radius:8px; font-size:14px; font-weight:700; background:rgba(225,29,72,0.18); border:1px solid #e11d48; color:#fda4af;";
        banner.textContent = "❌ არ გამოდგება — ვიდეო სეგმენტი დაბლოკილია";
      } else {
        banner.style.cssText = "margin-top:10px; padding:10px 12px; border-radius:8px; font-size:14px; font-weight:700; background:rgba(56,189,248,0.14); border:1px solid #38bdf8; color:#7dd3fc;";
        banner.textContent = "ℹ საიტი ღიაა — ვიდეოს შესამოწმებლად ჩასვი 1 ფილმის .m3u8 ქვემოთ";
      }
    }
    if (s.title) _probeAddLine(out, `სათაური: ${s.title}`, "var(--muted)");
    if (!s.gated_by_challenge) {
      _probeAddLine(out, `სტრუქტურა: ${s.is_dle_hint ? "DLE (თავსებადია build_vod.py-სთან)" : "არა-DLE (სჭირდება ცალკე ადაპტერი)"} | კატეგორიები: ${(s.sample_categories || []).length}`, "var(--muted)");
    }
    if (auto && auto.url) {
      _probeAddLine(out, `ავტო-შემოწმებული სტრიმი: ${auto.url} → ${auto.verdict}`, "var(--muted)");
    }
    if (r.profile_created) {
      _probeAddLine(out, `შეიქმნა გამორთული პროფილი: ${r.profile_created}`, "#86efac");
      loadProfilesList();
    }
    if (r.profile_error) _probeAddLine(out, r.profile_error, "#fca5a5");
  } catch (e) {
    _probeClear(out);
    _probeAddLine(out, `შეცდომა: ${e.message}`, "#fca5a5");
  }
}

async function runProbeStream() {
  const url = document.getElementById("probeStreamUrl").value.trim();
  const referer = document.getElementById("probeStreamReferer").value.trim();
  const out = document.getElementById("probeStreamResult");
  _probeClear(out);
  if (!url) { _probeAddLine(out, "ჩაწერე .m3u8 URL.", "#fca5a5"); return; }
  _probeAddLine(out, "მოწმდება .m3u8 და პირველი .ts სეგმენტი...", "var(--muted)");
  try {
    const r = await api("/api/source/probe-stream", { url, referer });
    _probeClear(out);
    const st = r.stream || {};
    const v = st.verdict || "BLOCKED";
    const vColor = (v === "PASS" || v === "PASS_MIXED_CONTENT_APK") ? "#86efac" : (v === "BLOCKED" ? "#fca5a5" : "#fde047");
    _probeAddLine(out, `ვერდიქტი: ${v}`, vColor);
    const m = st.m3u8 || {};
    _probeAddLine(out, `m3u8: HTTP ${m.status} | CORS: ${m.cors_ok ? "OK" : "NO"} | ACAO: ${m.acao || "-"}`, "#e2e8f0");
    const sg = st.segment || {};
    if (sg.status !== undefined) {
      _probeAddLine(out, `segment (no-referrer): HTTP ${sg.status} | CORS: ${sg.cors_ok ? "OK" : "NO"} | TS(0x47): ${sg.is_ts_sync_0x47 ? "OK" : "NO"} | fMP4: ${sg.is_fmp4 ? "OK" : "NO"} | ${sg.bytes_read || 0} B`, "#e2e8f0");
    }
    const rs = st.segment_with_referer || {};
    if (rs.status !== undefined) {
      _probeAddLine(out, `segment (with Referer): HTTP ${rs.status} | ACAO: ${rs.acao || "-"} | TS(0x47): ${rs.is_ts_sync_0x47 ? "OK" : "NO"} | fMP4: ${rs.is_fmp4 ? "OK" : "NO"} | ${rs.bytes_read || 0} B`, "#86efac");
    }
    if ((st.expiring_hints || []).length) {
      _probeAddLine(out, `დროებითი ტოკენის ნიშნები: ${st.expiring_hints.join(", ")}`, "#fde047");
    }
    (st.notes || []).forEach(n => _probeAddLine(out, "• " + n, "var(--muted)"));
  } catch (e) {
    _probeClear(out);
    _probeAddLine(out, `შეცდომა: ${e.message}`, "#fca5a5");
  }
}

let profileSyncTimer = null;

async function loadProfilesList() {
  const box = document.getElementById("profilesList");
  if (!box) return;
  _probeClear(box);
  try {
    const r = await apiGet("/api/profiles");
    const rows = r.profiles || [];
    if (!rows.length) {
      _probeAddLine(box, "profiles/ საქაღალდეში პროფილები ვერ მოიძებნა.", "var(--muted)");
      return;
    }
    rows.forEach(p => {
      const row = document.createElement("div");
      row.style.cssText = "display:flex; justify-content:space-between; align-items:center; gap:10px; padding:8px 10px; margin-bottom:6px; background:#020617; border:1px solid #1e293b; border-radius:8px; flex-wrap:wrap;";
      const info = document.createElement("div");
      info.style.cssText = "font-size:12px; min-width:220px;";
      const title = document.createElement("div");
      title.style.fontWeight = "600";
      title.style.color = p.enabled ? "#e2e8f0" : "var(--muted)";
      title.textContent = `${p.file}  (${p.name || "-"})` + (p.manual ? " [manual]" : "");
      const meta = document.createElement("div");
      meta.style.color = "var(--muted)";
      meta.textContent = `${p.base_url || p.docs_dir || "-"} | პრიორიტეტი: ${p.priority} | სტატუსი: ${p.enabled ? "ჩართული" : "გამორთული"}`;
      info.appendChild(title);
      info.appendChild(meta);

      const actions = document.createElement("div");
      actions.style.cssText = "display:flex; gap:6px; align-items:center;";
      if (!p.manual) {
        const togBtn = document.createElement("button");
        togBtn.className = "btn btn-ghost btn-sm";
        togBtn.textContent = p.enabled ? "გამორთვა" : "ჩართვა";
        togBtn.onclick = () => toggleProfileEnabled(p.file, !p.enabled);
        actions.appendChild(togBtn);

        const syncBtn = document.createElement("button");
        syncBtn.className = "btn btn-primary btn-sm";
        syncBtn.textContent = "შევსება (Import)";
        syncBtn.disabled = !p.enabled;
        syncBtn.onclick = () => startProfileSync(p.file);
        actions.appendChild(syncBtn);
      }
      row.appendChild(info);
      row.appendChild(actions);
      box.appendChild(row);
    });
  } catch (e) {
    _probeAddLine(box, `შეცდომა: ${e.message}`, "#fca5a5");
  }
}

async function apiGet(url) {
  const res = await fetch(url, { cache: "no-store" });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

async function toggleProfileEnabled(file, enabled) {
  try {
    await api("/api/profiles/toggle", { file, enabled });
    loadProfilesList();
  } catch (e) {
    const st = document.getElementById("profileSyncStatus");
    if (st) { st.style.color = "#fca5a5"; st.textContent = "შეცდომა: " + e.message; }
  }
}

async function startProfileSync(file) {
  const st = document.getElementById("profileSyncStatus");
  if (st) { st.style.color = "#fde047"; st.textContent = `იწყება შევსება: ${file}...`; }
  try {
    await api("/api/profiles/sync", { file });
    pollProfileSyncStatus();
  } catch (e) {
    if (st) { st.style.color = "#fca5a5"; st.textContent = "შეცდომა: " + e.message; }
  }
}

async function cancelProfileSync() {
  try { await api("/api/profiles/sync-cancel", {}); } catch (_) {}
}

async function pollProfileSyncStatus() {
  clearTimeout(profileSyncTimer);
  const st = document.getElementById("profileSyncStatus");
  const logEl = document.getElementById("profileSyncLog");
  const cancelBtn = document.getElementById("profileSyncCancelBtn");
  try {
    const r = await apiGet("/api/profiles/sync-status");
    if (cancelBtn) cancelBtn.classList.toggle("hidden", !r.running);
    if (st) {
      if (r.running) {
        st.style.color = "#fde047";
        st.textContent = `მიმდინარეობს: ${r.profile || "-"} (${r.step || "running"})...`;
      } else if (r.profile) {
        st.style.color = r.ok ? "#86efac" : "#fca5a5";
        st.textContent = `დასრულდა: ${r.profile} | ${r.step || "-"} | exit=${r.exit_code}`;
      } else {
        st.style.color = "var(--muted)";
        st.textContent = "არჩიე ჩართული პროფილი და დააჭირე „შევსება (Import)“ — გაეშვება build_vod.py → merge_catalogs.py (Drop Guard-ით).";
      }
    }
    if (logEl) {
      const lines = r.log_lines || [];
      logEl.classList.toggle("hidden", !lines.length);
      logEl.textContent = lines.join("\n");
      logEl.scrollTop = logEl.scrollHeight;
    }
    if (r.running) {
      profileSyncTimer = setTimeout(pollProfileSyncStatus, 1500);
    }
  } catch (_) {}
}

loadCatalog();
</script>
</body>
</html>
"""


_PROFILE_FILE_RE = re.compile(r"^[A-Za-z0-9_-]+\.json$")


def _safe_profile_path(filename: str) -> str:
    fn = str(filename or "").strip()
    if not _PROFILE_FILE_RE.match(fn):
        raise ValueError("Invalid profile filename")
    base = os.path.abspath(PROFILES_DIR)
    full = os.path.abspath(os.path.join(base, fn))
    if os.path.commonpath([base, full]) != base or not os.path.isfile(full):
        raise ValueError("Profile not found")
    return full


def list_profiles() -> list:
    out = []
    if not os.path.isdir(PROFILES_DIR):
        return out
    for fn in sorted(os.listdir(PROFILES_DIR)):
        if not _PROFILE_FILE_RE.match(fn):
            continue
        full = os.path.join(PROFILES_DIR, fn)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, "r", encoding="utf-8-sig") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                continue
        except Exception:
            continue
        dd = str(d.get("docs_dir") or "").strip()
        out.append({
            "file": fn,
            "name": str(d.get("name") or fn),
            "priority": int(d.get("priority") or 0),
            "enabled": d.get("enabled", True) is not False,
            "manual": d.get("manual", False) is True or str(d.get("name") or "").lower() == "manual",
            "base_url": str(d.get("base_url") or ""),
            "docs_dir": dd,
        })
    return out


def toggle_profile_enabled(filename: str, enabled: bool) -> dict:
    full = _safe_profile_path(filename)
    with _DATA_LOCK:
        with open(full, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("Invalid profile JSON")
        if d.get("manual", False) is True or str(d.get("name") or "").lower() == "manual":
            raise ValueError("Manual profile cannot be disabled")
        d["enabled"] = bool(enabled)
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, full)
    return {"ok": True, "file": filename, "enabled": bool(enabled)}


class _ProfileSyncRunner:
    def __init__(self):
        self._lock = threading.Lock()
        self._running = False
        self._profile = ""
        self._step = ""
        self._ok = False
        self._exit_code = None
        self._logs = []
        self._proc = None
        self._cancelled = False

    def _log(self, line: str):
        with self._lock:
            self._logs.append(line)
            if len(self._logs) > 120:
                self._logs = self._logs[-120:]

    def get_status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "profile": self._profile,
                "step": self._step,
                "ok": self._ok,
                "exit_code": self._exit_code,
                "log_lines": list(self._logs),
            }

    def cancel(self) -> dict:
        with self._lock:
            self._cancelled = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return {"ok": True}

    def start(self, filename: str) -> dict:
        full = _safe_profile_path(filename)
        with open(full, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if d.get("manual", False) is True or str(d.get("name") or "").lower() == "manual":
            raise ValueError("Manual profile does not run build_vod.py")
        if d.get("enabled", True) is False:
            raise ValueError("Profile is disabled — enable it first")
        dd = str(d.get("docs_dir") or "").strip().replace("\\", "/").strip("/")
        if not dd or dd.lower() == "docs" or ".." in dd.split("/") or os.path.isabs(dd) or (len(dd) >= 2 and dd[1] == ":"):
            raise ValueError("Unsafe or missing docs_dir in profile")
        with self._lock:
            if self._running:
                raise ValueError("Another profile sync is already running")
            self._running = True
            self._cancelled = False
            self._profile = filename
            self._step = "build_vod.py"
            self._ok = False
            self._exit_code = None
            self._logs = [f"[START] {filename}"]
        t = threading.Thread(target=self._worker, args=(full,), daemon=True)
        t.start()
        return {"ok": True, "profile": filename}

    def _run_step(self, cmd: list, env: dict) -> int:
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        with self._lock:
            self._proc = proc
        try:
            if proc.stdout:
                for line in proc.stdout:
                    s = line.rstrip("\r\n")
                    if s:
                        self._log(s)
            return proc.wait()
        finally:
            with self._lock:
                self._proc = None

    def _worker(self, profile_path: str):
        try:
            env = dict(os.environ)
            env.pop("DOCS_DIR", None)
            env.pop("STATE_FILE", None)
            env.pop("BASE_URL", None)
            env["SITE_CONFIG"] = profile_path
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            build_script = os.path.join(ROOT_DIR, "scripts", "build_vod.py")
            merge_script = os.path.join(ROOT_DIR, "scripts", "merge_catalogs.py")
            rc = self._run_step([sys.executable, "-u", build_script], env)
            if self._cancelled:
                self._finish(False, rc, "cancelled")
                return
            if rc != 0:
                self._log(f"[WARN] build_vod.py exited with code {rc}")
            with self._lock:
                self._step = "merge_catalogs.py"
            self._log("[MERGE] Running merge_catalogs.py (with Drop Guard)...")
            m_env = dict(os.environ)
            m_env.pop("SITE_CONFIG", None)
            m_env["PYTHONUNBUFFERED"] = "1"
            m_env["PYTHONIOENCODING"] = "utf-8"
            m_env["PYTHONUTF8"] = "1"
            mrc = self._run_step([sys.executable, "-u", merge_script], m_env)
            if self._cancelled:
                self._finish(False, mrc, "cancelled")
                return
            if mrc == 2:
                self._log("[ABORT] Drop Guard blocked publish — docs/ untouched.")
                self._finish(False, mrc, "drop_guard_abort")
                return
            if mrc != 0:
                self._log(f"[ERROR] merge_catalogs.py exited with code {mrc}")
                self._finish(False, mrc, "merge_failed")
                return
            self._log("[OK] Sync and merge completed.")
            self._finish(True, 0, "done")
        except Exception as e:
            self._log(f"[ERROR] {e}")
            self._finish(False, 1, "error")

    def _finish(self, ok: bool, rc: int, step: str):
        with self._lock:
            self._running = False
            self._ok = ok
            self._exit_code = rc
            self._step = step
            self._proc = None


PROFILE_SYNC = _ProfileSyncRunner()


class _PayloadTooLargeError(Exception):
    pass


class VodAdminHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[ADMIN] {self.address_string()} - {fmt % args}", flush=True)

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _is_valid_local_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        if host.startswith("[::1]"):
            rest = host[5:]
            return rest == "" or (rest.startswith(":") and rest[1:].isdigit())
        if ":" in host:
            name, port = host.rsplit(":", 1)
            if not port.isdigit():
                return False
            return name in ("127.0.0.1", "localhost")
        return host in ("127.0.0.1", "localhost")

    def _is_valid_local_origin(self) -> bool:
        if not self._is_valid_local_host():
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not origin:
            return True
        return origin in (
            f"http://127.0.0.1:{PORT}",
            f"http://localhost:{PORT}",
            f"http://[::1]:{PORT}",
        )

    def _read_json_body(self) -> dict:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("Invalid Content-Length")
        if length < 0:
            raise ValueError("Invalid Content-Length")
        if length == 0:
            return {}
        if length > 5 * 1024 * 1024:
            raise _PayloadTooLargeError("Payload too large (max 5 MB)")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        if not self._is_valid_local_host():
            self._send_json(403, {"error": "Forbidden host"})
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/items":
            movies, series = load_manual_catalog()
            self._send_json(200, {"movies": movies, "series": series, "has_tmdb_key": bool(get_tmdb_key())})
            return
        if path == "/api/catalog":
            qs = parse_qs(urlparse(self.path).query)
            q = (qs.get("q") or [""])[0]
            cat = (qs.get("category") or ["all"])[0]
            try:
                page = int((qs.get("page") or ["1"])[0] or "1")
                limit = int((qs.get("limit") or ["40"])[0] or "40")
            except ValueError:
                self._send_json(400, {"error": "Invalid page or limit parameter"})
                return
            self._send_json(200, query_full_catalog(q=q, category=cat, page=page, limit=limit))
            return
        if path == "/api/broken/status":
            self._send_json(200, BROKEN_SCANNER.get_status())
            return
        if path == "/api/profiles":
            self._send_json(200, {"ok": True, "profiles": list_profiles()})
            return
        if path == "/api/profiles/sync-status":
            self._send_json(200, PROFILE_SYNC.get_status())
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        if not self._is_valid_local_origin():
            self._send_json(403, {"error": "Forbidden origin"})
            return
        path = urlparse(self.path).path
        try:
            data = self._read_json_body()
            if path == "/api/tmdb/config":
                save_tmdb_key(data.get("tmdb_api_key") or "")
                self._send_json(200, {"ok": True, "has_tmdb_key": bool(get_tmdb_key())})
                return
            if path == "/api/tmdb/search":
                results = tmdb_search(data.get("query") or "", data.get("media_type") or "movie")
                self._send_json(200, {"ok": True, "results": results})
                return
            if path == "/api/tmdb/details":
                details = tmdb_get_details(int(data.get("tmdb_id")), data.get("media_type") or "movie")
                self._send_json(200, details)
                return
            if path == "/api/probe":
                self._send_json(200, probe_stream_url(data.get("url") or ""))
                return
            if path == "/api/save":
                item = upsert_manual_item(data)
                clear_quarantine_id(item.get("id") or "")
                BROKEN_SCANNER.remove_repaired(item.get("id") or "")
                self._send_json(200, {"ok": True, "item": item})
                return
            if path == "/api/delete":
                ok = delete_manual_item(data.get("type") or "movie", data.get("id") or "")
                self._send_json(200, {"ok": ok})
                return
            if path == "/api/hide":
                hid = data.get("id") or ""
                is_hide = bool(data.get("hidden", True))
                res = set_hidden_id(hid, is_hide)
                if is_hide and hid:
                    BROKEN_SCANNER.remove_repaired(hid)
                self._send_json(200, res)
                return
            if path == "/api/broken/hide-bulk":
                ids = data.get("ids") if isinstance(data.get("ids"), list) else []
                is_hide = bool(data.get("hidden", True))
                res = set_hidden_ids_bulk(ids, is_hide)
                if is_hide:
                    for hid in ids:
                        BROKEN_SCANNER.remove_repaired(str(hid or "").strip())
                self._send_json(200, res)
                return
            if path == "/api/broken/scan":
                res = BROKEN_SCANNER.start_scan(
                    mode=data.get("mode") or "quick",
                    scope=data.get("scope") or "all",
                    limit=int(data.get("limit") or 0),
                )
                self._send_json(200, res)
                return
            if path == "/api/broken/cancel":
                self._send_json(200, BROKEN_SCANNER.cancel())
                return
            if path == "/api/broken/repair":
                res = repair_broken_item(data)
                self._send_json(200, res)
                return
            if path == "/api/publish":
                res = run_publish_to_git()
                self._send_json(200, res)
                return
            if path == "/api/source/probe-batch":
                scripts_dir = os.path.dirname(os.path.abspath(__file__))
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                import source_probe
                raw_urls = data.get("urls") if isinstance(data.get("urls"), list) else []
                clean_urls = []
                seen_u = set()
                for u in raw_urls:
                    s = str(u or "").strip()
                    if not s or s in seen_u:
                        continue
                    seen_u.add(s)
                    clean_urls.append(s)
                    if len(clean_urls) >= 30:
                        break
                if not clean_urls:
                    raise ValueError("Missing urls")

                def _check_one(target_url: str) -> dict:
                    slug = ""
                    try:
                        host = (urlparse(target_url).hostname or "").lower().replace("www.", "")
                        slug = re.sub(r"[^a-z0-9_-]", "", host.split(".")[0])[:24] or "site"
                    except Exception:
                        slug = "site"
                    try:
                        s = source_probe.probe_site(target_url)
                    except Exception as ex:
                        return {
                            "url": target_url,
                            "slug": slug,
                            "status_key": "error",
                            "label": "❌ შეცდომა",
                            "error": str(ex)[:120],
                        }
                    if s.get("gated_by_challenge"):
                        return {
                            "url": target_url,
                            "final_url": s.get("final_url"),
                            "title": s.get("title"),
                            "slug": slug,
                            "status_key": "blocked",
                            "label": "❌ Cloudflare / დაბლოკილია",
                            "is_dle_hint": False,
                        }
                    if s.get("status") != 200:
                        return {
                            "url": target_url,
                            "final_url": s.get("final_url"),
                            "title": s.get("title"),
                            "slug": slug,
                            "status_key": "blocked",
                            "label": f"❌ HTTP {s.get('status')}",
                            "is_dle_hint": bool(s.get("is_dle_hint")),
                        }
                    st_verdict = ""
                    status_key = "open"
                    label = "ℹ ღიაა (სტრიმი ხელით)"
                    inlines = s.get("inline_m3u8") or []
                    if inlines:
                        try:
                            st = source_probe.probe_stream(
                                inlines[0], origin=PLAYER_ORIGIN, referer=s.get("final_url") or target_url
                            )
                            st_verdict = st.get("verdict") or ""
                            if st_verdict in ("PASS", "PASS_MIXED_CONTENT_APK"):
                                status_key = "pass"
                                label = "✅ გამოდგება (Web+APK)"
                            elif st_verdict in ("ANDROID_APK_WITH_REFERER", "ANDROID_APK_ONLY"):
                                status_key = "apk"
                                label = "📱 მარტო APK"
                            elif st_verdict == "EXPIRING_TOKEN":
                                status_key = "apk"
                                label = "⚠ დროებითი ტოკენი"
                            elif st_verdict == "BLOCKED":
                                status_key = "blocked"
                                label = "❌ სტრიმი დაბლოკილია"
                        except Exception:
                            st_verdict = "ERR"
                    return {
                        "url": target_url,
                        "final_url": s.get("final_url"),
                        "title": s.get("title"),
                        "slug": slug,
                        "is_dle_hint": bool(s.get("is_dle_hint")),
                        "stream_verdict": st_verdict,
                        "status_key": status_key,
                        "label": label,
                    }

                results = []
                with ThreadPoolExecutor(max_workers=5) as ex:
                    futs = [ex.submit(_check_one, u) for u in clean_urls]
                    for fut in futs:
                        results.append(fut.result())
                order = {"pass": 0, "open": 1, "apk": 2, "blocked": 3, "error": 4}
                results.sort(key=lambda r: (order.get(r.get("status_key"), 9), 0 if r.get("is_dle_hint") else 1))
                self._send_json(200, {"ok": True, "results": results})
                return
            if path == "/api/source/probe-site":
                scripts_dir = os.path.dirname(os.path.abspath(__file__))
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                import source_probe
                url = str(data.get("url") or "").strip()
                if not url:
                    raise ValueError("Missing url")
                site_info = source_probe.probe_site(url)
                resp = {"ok": True, "site": site_info}
                if data.get("auto_stream") and not site_info.get("gated_by_challenge"):
                    inlines = site_info.get("inline_m3u8") or []
                    if inlines:
                        try:
                            resp["auto_stream"] = source_probe.probe_stream(
                                inlines[0], origin=PLAYER_ORIGIN, referer=site_info.get("final_url") or url
                            )
                        except Exception as se:
                            resp["auto_stream_error"] = str(se)
                wp = str(data.get("write_profile") or "").strip()
                if wp:
                    if site_info.get("gated_by_challenge"):
                        resp["profile_error"] = "საიტი დაბლოკილია anti-bot შემოწმებით — პროფილის შაბლონი არ შეიქმნა."
                    else:
                        prio = int(data.get("priority") or 2)
                        try:
                            resp["profile_created"] = source_probe.write_disabled_profile(
                                site_info, wp, prio, PROFILES_DIR
                            )
                        except FileExistsError as fe:
                            resp["profile_error"] = str(fe)
                self._send_json(200, resp)
                return
            if path == "/api/source/probe-stream":
                scripts_dir = os.path.dirname(os.path.abspath(__file__))
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                import source_probe
                url = str(data.get("url") or "").strip()
                if not url:
                    raise ValueError("Missing url")
                referer = str(data.get("referer") or "").strip()
                st_info = source_probe.probe_stream(url, origin=PLAYER_ORIGIN, referer=referer)
                self._send_json(200, {"ok": True, "stream": st_info})
                return
            if path == "/api/profiles/toggle":
                res = toggle_profile_enabled(data.get("file") or "", bool(data.get("enabled", False)))
                self._send_json(200, res)
                return
            if path == "/api/profiles/sync":
                res = PROFILE_SYNC.start(data.get("file") or "")
                self._send_json(200, res)
                return
            if path == "/api/profiles/sync-cancel":
                self._send_json(200, PROFILE_SYNC.cancel())
                return
            self._send_json(404, {"error": "Not found"})
        except _PayloadTooLargeError as pe:
            self._send_json(413, {"error": str(pe)})
        except ValueError as ve:
            self._send_json(400, {"error": str(ve)})
        except Exception as e:
            print(f"[ADMIN][ERROR] POST {path}: {e}", flush=True)
            self._send_json(500, {"error": "Internal server error"})


def main():
    ensure_manual_profile()
    server = ThreadingHTTPServer((HOST, PORT), VodAdminHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"================================================================", flush=True)
    print(f"  OTTGEO VOD Admin Panel: {url}", flush=True)
    print(f"  Storage: raw_sources\\manual\\  |  Profile: profiles\\00_manual.json", flush=True)
    print(f"  Gachereba: Ctrl+C", flush=True)
    print(f"================================================================", flush=True)
    if os.environ.get("NO_BROWSER", "").strip() != "1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[STOP] VOD Admin Panel stopped.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()