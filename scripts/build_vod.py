import asyncio
import glob
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

# ---------------------------------------------------------------------------
# Universal Site Profile Loader (SITE_CONFIG JSON + env var overrides)
# Set SITE_CONFIG=profiles/mysite.json to target any catalog without editing code.
# ---------------------------------------------------------------------------
_DEFAULT_SITE_CONFIG = {
    "base_url": "https://kinolab.cc",
    "docs_dir": "docs",
    "state_file": "movies_state.json",
    "player_origin": "https://msx.ottgeo.net",
    "accept_language": "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7",
    "categories": {
        "movies_url": "{base_url}/films/",
        "animations_url": "{base_url}/films/animatsia/",
        "anime_url": "{base_url}/animeebi/",
        "series": {
            "სერიალები": "{base_url}/serialebi/",
            "თურქული სერიალები": "{base_url}/turquli-serialebi/",
        },
    },
    "pagination": {
        "template": "{base}/page/{page}/",
        "exclude_path_parts": ["/page/", "/xfsearch/", "/user/"],
    },
    "post_href_patterns": [
        r"/\d+-[^/]+(?:\.html|/?)$",
        r"^/(?:movie|film|serial|anime)/[^/]+(?:\.html|/?)$",
    ],
    "title_strip_regex": r"\s*[-|–]\s*kinolab\.cc.*$",
    "extra_rating_selectors": [".kinolab-imdb"],
    "priority_cdns": [
        "gaaxmovane.cc",
        "kaifilmebi.fun",
        "kaifilmebi.cc",
        "kargifilmebi.fun",
    ],
    "block_stream_tokens": [
        "preroll",
        "asvlashow",
        "asvhlashow",
        "asvla",
        "asvhla",
        "as-cashout",
        "pi-catfish",
        "cashout",
        "free cashouts",
        "statline",
        "/ads/",
        "doubleclick",
        "peach",
        "big_buck_bunny",
        "videos-cloudfront.jwpsrv.com",
    ],
    "block_title_tokens": ["ასვლა შოუ", "asvlashow", "asvhlashow"],
    "decoy_filenames": ["npripu9l-329.mp4"],
}


def _deep_merge_config(base: dict, override: dict) -> dict:
    merged = json.loads(json.dumps(base))
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_config(merged[k], v)
        else:
            merged[k] = v
    return merged


def _sanitize_docs_dir(raw_dir: str) -> str:
    """Validates DOCS_DIR as a safe relative directory path (rejects absolute/drive/parent traversal)."""
    raw = (raw_dir or "docs").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":") or os.path.isabs(raw):
        return "docs"
    cand = raw.strip("/")
    if not cand or cand in (".", "..") or ".." in cand.split("/"):
        return "docs"
    return cand


def _resolve_site_url(val: str, base_url: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    return s.replace("{base_url}", base_url.rstrip("/"))


def _load_site_config() -> dict:
    cfg = json.loads(json.dumps(_DEFAULT_SITE_CONFIG))
    cfg_path = os.environ.get("SITE_CONFIG", "").strip()
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8") as cf:
                loaded = json.load(cf)
            if isinstance(loaded, dict):
                cfg = _deep_merge_config(cfg, loaded)
                print(f"[CONFIG] Loaded SITE_CONFIG: {cfg_path}", flush=True)
            else:
                print(f"[WARN] SITE_CONFIG is not a JSON object: {cfg_path} — using defaults", flush=True)
        except Exception as e:
            print(f"[WARN] Could not load SITE_CONFIG ({cfg_path}): {e} — using defaults", flush=True)
    return cfg


SITE_CONFIG = _load_site_config()

BASE_URL = (os.environ.get("BASE_URL", "").strip() or SITE_CONFIG.get("base_url") or "https://kinolab.cc").rstrip("/")
DOCS_DIR = _sanitize_docs_dir(os.environ.get("DOCS_DIR", "").strip() or SITE_CONFIG.get("docs_dir") or "docs")
PLAYER_ORIGIN = (os.environ.get("PLAYER_ORIGIN", "").strip() or SITE_CONFIG.get("player_origin") or "https://msx.ottgeo.net").rstrip("/")
_PLAYER_ORIGIN_HOST = (urlparse(PLAYER_ORIGIN).hostname or PLAYER_ORIGIN).lower()
STREAM_REFERER = (os.environ.get("STREAM_REFERER", "").strip() or str(SITE_CONFIG.get("stream_referer") or "")).strip()
APK_ONLY_SOURCE = bool(SITE_CONFIG.get("apk_only", False)) or (
    os.environ.get("APK_ONLY_SOURCE", "").strip().lower() in ("1", "true", "yes")
)
ACCEPT_LANGUAGE = os.environ.get("ACCEPT_LANGUAGE", "").strip() or SITE_CONFIG.get("accept_language") or "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7"

_PAG_CFG = SITE_CONFIG.get("pagination") or {}
PAGINATION_TEMPLATE = os.environ.get("PAGINATION_TEMPLATE", "").strip() or _PAG_CFG.get("template") or "{base}/page/{page}/"
EXCLUDE_PATH_PARTS = tuple(_PAG_CFG.get("exclude_path_parts") or ("/page/", "/xfsearch/", "/user/"))

_ENV_POST_REGEX = os.environ.get("POST_HREF_REGEX", "").strip()
POST_HREF_PATTERNS = [_ENV_POST_REGEX] if _ENV_POST_REGEX else list(SITE_CONFIG.get("post_href_patterns") or [])
TITLE_STRIP_REGEX = SITE_CONFIG.get("title_strip_regex") or ""
EXTRA_RATING_SELECTORS = tuple(SITE_CONFIG.get("extra_rating_selectors") or ())
PRIORITY_CDNS = tuple(c.lower() for c in (SITE_CONFIG.get("priority_cdns") or ()))
BLOCK_STREAM_TOKENS = tuple(t.lower() for t in (SITE_CONFIG.get("block_stream_tokens") or ()))
BLOCK_TITLE_TOKENS = tuple(t.lower() for t in (SITE_CONFIG.get("block_title_tokens") or ()))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": ACCEPT_LANGUAGE,
}

# Player runs with Referrer-Policy: no-referrer and Origin: PLAYER_ORIGIN
PLAYER_STREAM_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Origin": PLAYER_ORIGIN,
}
_REF_BASE = STREAM_REFERER if STREAM_REFERER else f"{BASE_URL}/"
_REF_ORIGIN = (
    f"{urlparse(_REF_BASE).scheme}://{urlparse(_REF_BASE).netloc}"
    if urlparse(_REF_BASE).scheme and urlparse(_REF_BASE).netloc
    else BASE_URL
)
PLAYER_REFERER_FALLBACK_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Referer": _REF_BASE,
    "Origin": _REF_ORIGIN,
}

# Primary category URLs resolved from SITE_CONFIG (auto-refined from homepage nav when available)
_CAT_CFG = SITE_CONFIG.get("categories") or {}
MOVIES_CAT_URL = _resolve_site_url(os.environ.get("MOVIES_CAT_URL", "").strip() or _CAT_CFG.get("movies_url", f"{BASE_URL}/films/"), BASE_URL)
ANIMATIONS_CAT_URL = _resolve_site_url(os.environ.get("ANIMATIONS_CAT_URL", "").strip() or _CAT_CFG.get("animations_url", f"{BASE_URL}/films/animatsia/"), BASE_URL)
CUSTOM_MOVIES_URL = os.environ.get("CUSTOM_MOVIES_URL", "").strip()
ANIME_CAT_URL = _resolve_site_url(os.environ.get("ANIME_CAT_URL", "").strip() or _CAT_CFG.get("anime_url", f"{BASE_URL}/animeebi/"), BASE_URL)

SERIES_CATEGORIES = {
    str(label): _resolve_site_url(str(url_tpl), BASE_URL)
    for label, url_tpl in (_CAT_CFG.get("series") or {}).items()
    if label and url_tpl
}

CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "1000"))
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "360"))
MAX_NEW_MOVIES_PER_RUN = int(
    os.environ.get("MAX_NEW_MOVIES_PER_RUN", str(max(1, int(MAX_NEW_PER_RUN * 0.75))))
)
MAX_NEW_ANIMATIONS_PER_RUN = int(
    os.environ.get(
        "MAX_NEW_ANIMATIONS_PER_RUN",
        str(0 if CUSTOM_MOVIES_URL else min(60, max(0, MAX_NEW_MOVIES_PER_RUN // 4))),
    )
)
MAX_NEW_ANIME_PER_RUN = int(
    os.environ.get("MAX_NEW_ANIME_PER_RUN", str(max(1, MAX_NEW_PER_RUN - MAX_NEW_MOVIES_PER_RUN)))
)
MAX_MOVIES = int(os.environ.get("MAX_MOVIES", "20000"))
MAX_PAGES_PER_CAT = int(os.environ.get("MAX_PAGES_PER_CAT", "20"))
MAX_SERIES_PER_RUN = int(os.environ.get("MAX_SERIES_PER_RUN", "2"))
MAX_SERIES_ATTEMPTS_PER_RUN = int(
    os.environ.get("MAX_SERIES_ATTEMPTS_PER_RUN", str(max(12, MAX_SERIES_PER_RUN * 4)))
)
# 0 = unlimited (fetch ALL episodes of EVERY season for complete series/anime)
MAX_EPISODES_PER_SEASON = int(os.environ.get("MAX_EPISODES_PER_SEASON", "0"))
MIN_DURATION_SEC = int(os.environ.get("MIN_DURATION_SEC", "120"))
PURGE_CHECK_BATCH = int(os.environ.get("PURGE_CHECK_BATCH", "40"))
SERIES_PURGE_BATCH = int(os.environ.get("SERIES_PURGE_BATCH", "12"))

# Hybrid parallel engine & smart series controls
HTTP_CONCURRENCY = max(1, int(os.environ.get("HTTP_CONCURRENCY", "6")))
BROWSER_CONCURRENCY = max(1, int(os.environ.get("BROWSER_CONCURRENCY", "3")))
SERIES_CONCURRENCY = max(1, int(os.environ.get("SERIES_CONCURRENCY", "2")))
SERIES_MISS_CIRCUIT_BREAKER = max(2, int(os.environ.get("SERIES_MISS_CIRCUIT_BREAKER", "3")))
MAX_ANIMATION_SERIES_PER_RUN = max(0, int(os.environ.get("MAX_ANIMATION_SERIES_PER_RUN", "1")))
CHECKPOINT_EVERY = max(5, int(os.environ.get("CHECKPOINT_EVERY", "25")))
SERIES_RECHECK_HOURS = max(1, int(os.environ.get("SERIES_RECHECK_HOURS", "24")))
FAILED_URL_TTL_DAYS = max(1, int(os.environ.get("FAILED_URL_TTL_DAYS", "7")))
RATING_BACKFILL_BATCH = max(0, int(os.environ.get("RATING_BACKFILL_BATCH", "150")))
def _sanitize_state_file(raw_name: str) -> str:
    """Normalizes STATE_FILE to a safe .json basename, rejecting '.', '..', and non-JSON names."""
    cand = os.path.basename((raw_name or "").strip())
    if not cand or cand in (".", "..") or not cand.lower().endswith(".json"):
        return "movies_state.json"
    return cand


STATE_FILE = _sanitize_state_file(os.environ.get("STATE_FILE", "").strip() or SITE_CONFIG.get("state_file") or "movies_state.json")

# Static + runtime-learned decoy placeholder MP4 filenames (0ms reject + Playwright abort)
_DECOY_FILENAMES = set(str(x).strip().lower() for x in (SITE_CONFIG.get("decoy_filenames") or ()) if str(x).strip())

MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MB cap to prevent memory exhaustion
PUBLIC_DNS_SERVERS = ("1.1.1.1", "8.8.8.8")
_DNS_CACHE_TTL_SEC = 600
_DNS_HOST_CACHE = {}  # hostname -> (expires_at_epoch, [ips])


def _is_public_ip_str(addr: str) -> bool:
    """Returns True only if addr parses as a non-private, non-loopback, non-reserved IP."""
    try:
        ip = ipaddress.ip_address(addr)
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def _ip_socket_family(addr: str):
    """Returns socket.AF_INET6 for IPv6 or socket.AF_INET for IPv4 addresses."""
    try:
        ip = ipaddress.ip_address(addr)
        return socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    except ValueError:
        return socket.AF_INET


def _is_literal_non_public_host(hostname: str) -> bool:
    """Fast synchronous check for localhost, private domains, and non-public IP literals (0 network I/O)."""
    if not hostname:
        return True
    host = hostname.strip().lower().rstrip(".")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home")
    ):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def _query_dns_a_records(hostname: str, dns_server: str, timeout_sec: float = 2.0) -> list:
    """Sends a minimal raw UDP DNS A-record query to dns_server without external dependencies."""
    labels = [lbl.encode("ascii", errors="ignore") for lbl in hostname.split(".") if lbl]
    if not labels:
        return []
    qname = b"".join(bytes([len(lbl)]) + lbl for lbl in labels) + b"\x00"
    txid = os.urandom(2)
    header = txid + struct.pack("!HHHHH", 0x0100, 1, 0, 0, 0)
    packet = header + qname + struct.pack("!HH", 1, 1)  # QTYPE=A (1), QCLASS=IN (1)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout_sec)
    ips = []
    try:
        sock.sendto(packet, (dns_server, 53))
        data, _ = sock.recvfrom(2048)
        if len(data) < 12 or data[:2] != txid:
            return []
        _, flags, qdcount, ancount, _, _ = struct.unpack("!HHHHHH", data[:12])
        if (flags & 0x000F) != 0 or ancount == 0:
            return []
        offset = 12
        for _ in range(qdcount):
            while offset < len(data) and data[offset] != 0:
                if (data[offset] & 0xC0) == 0xC0:
                    offset += 2
                    break
                offset += 1 + data[offset]
            else:
                offset += 1
            offset += 4
        for _ in range(ancount):
            if offset + 10 > len(data):
                break
            if (data[offset] & 0xC0) == 0xC0:
                offset += 2
            else:
                while offset < len(data) and data[offset] != 0:
                    offset += 1 + data[offset]
                offset += 1
            if offset + 10 > len(data):
                break
            rtype, rclass, _, rdlen = struct.unpack("!HHIH", data[offset : offset + 10])
            offset += 10
            if offset + rdlen > len(data):
                break
            if rtype == 1 and rclass == 1 and rdlen == 4:
                ip_str = socket.inet_ntoa(data[offset : offset + 4])
                if _is_public_ip_str(ip_str) and ip_str not in ips:
                    ips.append(ip_str)
            offset += rdlen
    except Exception:
        return []
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return ips


def resolve_public_ips(hostname: str) -> list:
    """Resolves public IPv4 addresses via system resolver with 1.1.1.1 / 8.8.8.8 fallback."""
    if not hostname:
        return []
    host = hostname.strip().lower().rstrip(".")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home")
    ):
        return []
    if _is_public_ip_str(host):
        return [host]
    cached_dns = _DNS_HOST_CACHE.get(host)
    if cached_dns and cached_dns[0] > time.time():
        return list(cached_dns[1])

    resolved = []
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            addr = info[4][0]
            if _is_public_ip_str(addr) and addr not in resolved:
                resolved.append(addr)
    except Exception:
        resolved = []

    if not resolved:
        for dns_srv in PUBLIC_DNS_SERVERS:
            resolved = _query_dns_a_records(host, dns_srv)
            if resolved:
                break

    if resolved:
        if len(_DNS_HOST_CACHE) > 2000:
            _DNS_HOST_CACHE.clear()
        _DNS_HOST_CACHE[host] = (time.time() + _DNS_CACHE_TTL_SEC, list(resolved))
    return resolved


class PublicDnsResolver(AbstractResolver):
    """aiohttp resolver that falls back to 1.1.1.1 / 8.8.8.8 when system DNS fails."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC):
        loop = asyncio.get_running_loop()
        ips = await loop.run_in_executor(None, resolve_public_ips, host)
        if family in (socket.AF_INET, socket.AF_INET6):
            ips = [ip for ip in ips if _ip_socket_family(ip) == family]
        if not ips:
            raise OSError(f"DNS resolution failed for {host}")
        return [
            {
                "hostname": host,
                "host": ip,
                "port": port,
                "family": _ip_socket_family(ip),
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for ip in ips
        ]

    async def close(self):
        return None


def is_safe_public_host(hostname: str) -> bool:
    if _is_literal_non_public_host(hostname):
        return False
    host = hostname.strip().lower().rstrip(".")
    if _is_public_ip_str(host):
        return True
    return len(resolve_public_ips(host)) > 0


async def is_safe_public_host_async(hostname: str) -> bool:
    """Non-blocking SSRF host validation suitable for async coroutines."""
    if _is_literal_non_public_host(hostname):
        return False
    host = hostname.strip().lower().rstrip(".")
    if _is_public_ip_str(host):
        return True
    cached_dns = _DNS_HOST_CACHE.get(host)
    if cached_dns and cached_dns[0] > time.time():
        return len(cached_dns[1]) > 0
    loop = asyncio.get_running_loop()
    ips = await loop.run_in_executor(None, resolve_public_ips, host)
    return len(ips) > 0


def is_valid_http_url_syntax(u: str) -> bool:
    """Fast non-blocking URL syntax and IP-literal SSRF check (no DNS network I/O)."""
    if not u or not isinstance(u, str):
        return False
    s = u.strip()
    try:
        parsed = urlparse(s)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname or _is_literal_non_public_host(parsed.hostname):
        return False
    return True


def is_valid_https_url_syntax(u: str) -> bool:
    """Strict HTTPS-only syntax and IP-literal SSRF check to prevent Mixed Content on Smart TVs."""
    if not is_valid_http_url_syntax(u):
        return False
    try:
        return urlparse(u.strip()).scheme == "https"
    except Exception:
        return False


def is_valid_http_url(u: str) -> bool:
    if not is_valid_http_url_syntax(u):
        return False
    parsed = urlparse(u.strip())
    return is_safe_public_host(parsed.hostname)


async def is_valid_http_url_async(u: str, require_https: bool = False) -> bool:
    """Async URL validation with non-blocking DNS check and optional HTTPS-only enforcement."""
    if require_https:
        if not is_valid_https_url_syntax(u):
            return False
    elif not is_valid_http_url_syntax(u):
        return False
    parsed = urlparse(u.strip())
    return await is_safe_public_host_async(parsed.hostname)


def is_tv_direct_compatible_host(u: str) -> bool:
    try:
        host = (urlparse(u).hostname or "").strip().lower()
    except Exception:
        return False
    return bool(host)


def is_valid_stream_url(u: str) -> bool:
    """Fast non-blocking HTTPS-only stream URL check (DNS resolution happens asynchronously during fetch)."""
    if not is_valid_https_url_syntax(u) or not is_tv_direct_compatible_host(u):
        return False
    low = u.lower()
    try:
        fname = (urlparse(low).path or "").rsplit("/", 1)[-1].strip()
        if fname and fname in _DECOY_FILENAMES:
            return False
    except Exception:
        pass
    if any(bad in low for bad in BLOCK_STREAM_TOKENS):
        return False
    return (".m3u8" in low) or (".mp4" in low)


def is_cors_allowed_for_player(headers) -> bool:
    """Checks if Access-Control-Allow-Origin permits cross-origin playback on HLS.js."""
    acao = (headers.get("Access-Control-Allow-Origin") or "").strip().lower()
    if not acao:
        return False
    return acao == "*" or (_PLAYER_ORIGIN_HOST and _PLAYER_ORIGIN_HOST in acao)


def stable_item_id(prefix: str, key_str: str, existing_id: str = "") -> str:
    clean_existing = (existing_id or "").strip()
    if clean_existing:
        return clean_existing
    digest = hashlib.sha1((key_str or "").encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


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


async def fetch_capped_text_with_cors(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict,
    max_bytes: int = MAX_MANIFEST_BYTES,
    require_https: bool = False,
):
    if not await is_valid_http_url_async(url, require_https=require_https):
        return 0, "", False
    try:
        async with session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status != 200:
                return resp.status, "", False
            if not await is_valid_http_url_async(str(resp.url), require_https=require_https):
                return 403, "", False
            cors_ok = is_cors_allowed_for_player(resp.headers)
            chunks = []
            total = 0
            async for chunk in resp.content.iter_chunked(16384):
                total += len(chunk)
                if total > max_bytes:
                    return 413, "", cors_ok
                chunks.append(chunk)
            raw = b"".join(chunks)
            return 200, raw.decode("utf-8", errors="replace"), cors_ok
    except (aiohttp.ClientSSLError, ssl.SSLError):
        return -1, "", False
    except Exception:
        return 0, "", False


async def inspect_stream_verdict(
    session: aiohttp.ClientSession, stream_url: str, min_seconds: int = MIN_DURATION_SEC
) -> tuple:
    """
    Validates HTTPS-only streams using the player's request profile (no Referer, Origin: https://msx.ottgeo.net)
    with Referer fallback for kinolab.cc HLS origins and Range GET check for MP4 streams.
    Returns (verdict, reason, cors_ok) where verdict is 'valid' | 'decoy' | 'unknown'.
    """
    if not is_valid_stream_url(stream_url):
        return "decoy", "invalid_or_non_https_url", False
    if not await is_valid_http_url_async(stream_url, require_https=True):
        return "unknown", "dns_unresolved", False
    low = stream_url.lower()
    if ".mp4" in low and ".m3u8" not in low:
        range_headers = dict(PLAYER_STREAM_HEADERS)
        range_headers["Range"] = "bytes=0-1023"
        try:
            async with session.get(
                stream_url, headers=range_headers, allow_redirects=True
            ) as resp:
                if resp.status in (200, 206):
                    final_u = str(resp.url)
                    if not await is_valid_http_url_async(final_u, require_https=True) or not is_tv_direct_compatible_host(final_u):
                        return "decoy", "redirect_non_https_or_blocked", False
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
                    if total_bytes > 0 and total_bytes < 5 * 1024 * 1024:
                        tail_name = (urlparse(final_u).path or "").rsplit("/", 1)[-1][:40]
                        low_tail = tail_name.strip().lower()
                        if low_tail.endswith(".mp4") and len(low_tail) >= 5:
                            _DECOY_FILENAMES.add(low_tail)
                        return "decoy", f"mp4_too_small:{total_bytes}:{tail_name}", False
                    cors_ok = is_cors_allowed_for_player(resp.headers)
                    cors_tag = "cors_ok" if cors_ok else "no_cors"
                    return "valid", f"mp4_ok:{cors_tag}", cors_ok
                if resp.status in (401, 403):
                    fb_headers = dict(PLAYER_REFERER_FALLBACK_HEADERS)
                    fb_headers["Range"] = "bytes=0-1023"
                    async with session.get(
                        stream_url, headers=fb_headers, allow_redirects=True
                    ) as fb_resp:
                        if fb_resp.status in (200, 206):
                            fb_final = str(fb_resp.url)
                            if not await is_valid_http_url_async(fb_final, require_https=True) or not is_tv_direct_compatible_host(fb_final):
                                return "decoy", "redirect_non_https_or_blocked", False
                            return "valid", "mp4_ref_ok:no_cors", False
                if resp.status in (401, 403, 404, 410):
                    return "decoy", f"http_{resp.status}", False
                return "unknown", f"http_{resp.status}", False
        except (aiohttp.ClientSSLError, ssl.SSLError):
            return "decoy", "ssl_error", False
        except Exception:
            return "unknown", "net_error", False

    status, body, cors_ok = await fetch_capped_text_with_cors(
        session, stream_url, PLAYER_STREAM_HEADERS, MAX_MANIFEST_BYTES, require_https=True
    )
    if status in (401, 403) and not body:
        fb_status, fb_body, _ = await fetch_capped_text_with_cors(
            session, stream_url, PLAYER_REFERER_FALLBACK_HEADERS, MAX_MANIFEST_BYTES, require_https=True
        )
        if fb_status == 200 and "#EXTM3U" in fb_body:
            if "peach" in fb_body.lower() or "big_buck_bunny" in fb_body.lower():
                return "decoy", "sample_decoy", False
            if "#EXT-X-STREAM-INF" in fb_body:
                fb_variants = [
                    ln.strip()
                    for ln in fb_body.splitlines()
                    if ln.strip() and not ln.strip().startswith("#")
                ]
                if fb_variants:
                    fb_sub_url = urljoin(stream_url, fb_variants[0])
                    fb_sub_status, fb_sub_body, _ = await fetch_capped_text_with_cors(
                        session, fb_sub_url, PLAYER_REFERER_FALLBACK_HEADERS, MAX_MANIFEST_BYTES, require_https=True
                    )
                    if fb_sub_status in (-1, 401, 403, 404, 410):
                        return "decoy", f"kinolab_ref_variant_http_{fb_sub_status}", False
                    if fb_sub_status != 200:
                        return "unknown", f"kinolab_ref_variant_http_{fb_sub_status}", False
                    if "#EXTM3U" in fb_sub_body:
                        dur = parse_m3u8_duration_seconds(fb_sub_body)
                        if dur >= min_seconds:
                            return "valid", f"kinolab_ref_variant_ok:{int(dur)}s:no_cors", False
                        return "decoy", f"short_dur:{int(dur)}s", False
                return "decoy", "empty_ref_variants:no_cors", False
            dur = parse_m3u8_duration_seconds(fb_body)
            if dur >= min_seconds:
                return "valid", f"kinolab_ref_media_ok:{int(dur)}s:no_cors", False
            return "decoy", f"short_dur:{int(dur)}s", False
    if status in (-1, 401, 403, 404, 410):
        return "decoy", f"manifest_ssl_or_http_{status}", False
    if status != 200:
        return "unknown", f"manifest_http_{status}", False
    if "#EXTM3U" not in body:
        return "decoy", "not_m3u8", False
    if "peach" in body.lower() or "big_buck_bunny" in body.lower():
        return "decoy", "sample_decoy", False

    cors_tag = "cors_ok" if cors_ok else "no_cors"

    if "#EXT-X-STREAM-INF" in body:
        variants = [
            ln.strip()
            for ln in body.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if not variants:
            return "decoy", "empty_variants", False
        sub_url = urljoin(stream_url, variants[0])
        sub_status, sub_body, sub_cors_ok = await fetch_capped_text_with_cors(
            session, sub_url, PLAYER_STREAM_HEADERS, MAX_MANIFEST_BYTES, require_https=True
        )
        if sub_status in (-1, 401, 403, 404, 410):
            return "decoy", f"variant_ssl_or_http_{sub_status}", False
        if sub_status != 200:
            return "unknown", f"variant_http_{sub_status}", False
        if "#EXTM3U" not in sub_body:
            return "decoy", "variant_not_m3u8", False
        if "peach" in sub_body.lower() or "big_buck_bunny" in sub_body.lower():
            return "decoy", "variant_sample_decoy", False
        dur = parse_m3u8_duration_seconds(sub_body)
        final_cors = bool(cors_ok and sub_cors_ok)
        sub_cors_tag = "cors_ok" if final_cors else "no_cors"
        if dur >= min_seconds:
            return "valid", f"variant_ok:{int(dur)}s:{sub_cors_tag}", final_cors
        return "decoy", f"short_dur:{int(dur)}s", False

    dur = parse_m3u8_duration_seconds(body)
    if dur >= min_seconds:
        return "valid", f"media_ok:{int(dur)}s:{cors_tag}", bool(cors_ok)
    return "decoy", f"short_dur:{int(dur)}s", False


async def is_real_full_stream(
    session: aiohttp.ClientSession, stream_url: str, min_seconds: int = MIN_DURATION_SEC
) -> bool:
    """Returns True only when inspect_stream_verdict confirms a valid HTTPS stream."""
    verdict, _, _ = await inspect_stream_verdict(session, stream_url, min_seconds)
    return verdict == "valid"


def cap_description(text: str, limit: int = 320) -> str:
    """Normalizes whitespace and truncates long descriptions cleanly."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def normalize_url_against_base(raw_u: str, base_u: str = BASE_URL) -> str:
    """Resolves relative or protocol-relative URLs against base_u."""
    s = (raw_u or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("/"):
        return urljoin(base_u, s)
    return s


def clean_poster_url(soup: BeautifulSoup, raw_img: str) -> str:
    """Selects clean poster image URLs from <picture> or fallback attributes."""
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

    img = normalize_url_against_base(raw_img, BASE_URL)
    if not img:
        return ""
    if "image.tmdb.org/t/p/" in img:
        img = re.sub(r"/t/p/w\d+/", "/t/p/w500/", img)
    elif "img.mykadri.click" in img and "/w500/" in img:
        img = img.replace("/w500/", "/medium/")
    return img


def infer_fallback_genres(title: str, description: str, default_category: str) -> list:
    """Provides fallback genres when explicit genre links are missing on a page."""
    inferred = []
    if default_category == "anime":
        inferred.append("ანიმე")
    elif default_category == "animations":
        inferred.append("ანიმაცია")
    hay = f"{title or ''} {description or ''}".lower()
    rules = [
        ("ანიმაცია", r"\b(animation|animated|cartoon|pixar|disney)\b|ანიმაც|მულტ"),
        ("სათავგადასავლო", r"\b(adventure|quest|expedition)\b|თავგადასავ"),
        ("დრამა", r"\b(drama|family)\b|დრამა|ცხოვრება"),
        ("კომედია", r"\b(comedy|funny|humor)\b|კომედია"),
        ("მძაფრსიუჟეტიანი", r"\b(action|battle|war|fight)\b|მძაფრსიუჟეტ"),
        ("ფანტასტიკა", r"\b(sci-?fi|fantasy|magic|space)\b|ფანტასტიკ"),
        ("საშინელებათა", r"\b(horror|ghost|demon|zombie)\b|საშინელ"),
        ("თრილერი", r"\b(thriller|mystery|crime|detective)\b|თრილერ"),
    ]
    for label, pat in rules:
        if re.search(pat, hay, re.IGNORECASE) and label not in inferred:
            inferred.append(label)
    return inferred[:2]


def _parse_rating_float(raw_val) -> str:
    """Validates and formats an IMDb rating string ('1.0'..'9.9' or '10.0')."""
    if raw_val is None:
        return ""
    s = str(raw_val).strip().replace(",", ".")
    m = re.search(r"(?<![0-9.])(10(?:\.0)?|[1-9](?:\.\d{1,2})?)(?![0-9.])", s)
    if not m:
        return ""
    try:
        val = float(m.group(1))
    except ValueError:
        return ""
    if 0.5 <= val <= 10.0:
        return f"{val:.1f}"
    return ""


def _extract_imdb_rating(soup: BeautifulSoup, html: str) -> str:
    """
    Multi-layer IMDb rating extractor for kinolab.cc:
    1. JSON-LD aggregateRating.ratingValue
    2. Explicit data-imdb / data-rating attributes & imdb.com/title links
    3. Expanded IMDb / rating CSS selectors (preferring IMDb-specific elements)
    4. Raw HTML & visible text IMDb regex fallback (handles IMDb: 7.4, IMDb <span>7,4</span>, etc.)
    """
    # Layer 1: JSON-LD aggregateRating
    for ld in soup.select('script[type="application/ld+json"]'):
        raw_ld = (ld.string or ld.get_text() or "").strip()
        if not raw_ld or "rating" not in raw_ld.lower():
            continue
        try:
            obj = json.loads(raw_ld)
        except Exception:
            continue
        nodes = obj if isinstance(obj, list) else [obj]
        if isinstance(obj, dict) and isinstance(obj.get("@graph"), list):
            nodes.extend(obj["@graph"])
        for node in nodes:
            if not isinstance(node, dict):
                continue
            agg = node.get("aggregateRating")
            if isinstance(agg, dict):
                r = _parse_rating_float(agg.get("ratingValue"))
                if r:
                    return r

    # Layer 2: Explicit data-imdb attributes & imdb.com links
    for el in soup.select("[data-imdb], [data-imdb-rating], [data-rating]"):
        for attr in ("data-imdb", "data-imdb-rating", "data-rating"):
            r = _parse_rating_float(el.get(attr))
            if r:
                return r

    for a in soup.select('a[href*="imdb.com/title/"]'):
        r = _parse_rating_float(a.get_text(" ", strip=True))
        if r:
            return r
        if a.parent:
            p_txt = a.parent.get_text(" ", strip=True)
            m_p = re.search(r"(?i)imdb[^\d]{0,18}(\d(?:[.,]\d)?)", p_txt)
            if m_p:
                r = _parse_rating_float(m_p.group(1))
                if r:
                    return r

    # Layer 3: Expanded IMDb & rating CSS selectors (IMDb-specific first)
    imdb_selectors = (
        ".imdb-rating",
        ".imdb_rating",
        ".imdb-rate",
        ".rate-imdb",
        ".kp-imdb",
        ".f-imdb",
        ".rating-imdb",
        *EXTRA_RATING_SELECTORS,
        ".imdb",
        "[class*='imdb']",
        '[itemprop="ratingValue"]',
        ".pmovie__rating",
        ".movie-rate",
        ".short-rate",
        ".rating-val",
        ".rate-value",
        ".f-rate",
    )
    for sel in imdb_selectors:
        for el in soup.select(sel)[:6]:
            txt = el.get_text(" ", strip=True)
            if not txt or len(txt) > 60:
                continue
            # Prefer decimal score like 7.4 first so vote counts don't hijack
            m_dec = re.search(r"(?<![0-9.])([1-9][.,]\d)(?![0-9.])", txt)
            if m_dec:
                r = _parse_rating_float(m_dec.group(1))
                if r:
                    return r
            r = _parse_rating_float(txt)
            if r and ("imdb" in sel or "ratingValue" in sel):
                return r

    # Layer 4: Raw HTML & visible text IMDb regex fallback
    if html:
        for pat in (
            r'(?i)"imdb(?:_rating|Rating)?"\s*:\s*"?([1-9](?:[.,]\d)?)"?',
            r'(?i)imdb[\s:<>/a-z0-9="\'_-]{0,90}?(?<![0-9.])([1-9][.,]\d)(?![0-9.])',
            r'(?i)\bimdb\b[^\d]{0,20}([1-9](?:[.,]\d)?)\b',
        ):
            m = re.search(pat, html)
            if m:
                r = _parse_rating_float(m.group(1))
                if r:
                    return r

    return ""


def parse_metadata(html: str, page_url: str, default_category: str = "movies") -> dict:
    """Extracts title, rating, year, real kinolab.cc genres, actors, director, description, poster, and type."""
    soup = BeautifulSoup(html, "html.parser")

    h1 = soup.select_one("h1")
    title_ka = h1.get_text(strip=True) if h1 else ""
    if not title_ka:
        og_t = soup.select_one('meta[property="og:title"]')
        title_ka = (og_t.get("content") or "").strip() if og_t else ""
    if TITLE_STRIP_REGEX:
        title_ka = re.sub(TITLE_STRIP_REGEX, "", title_ka, flags=re.IGNORECASE).strip()

    title_en = ""
    en_el = soup.select_one(
        ".orig-title, .eng-title, .movie-orig, .f-orig, [itemprop='alternativeHeadline']"
    )
    if en_el:
        title_en = en_el.get_text(strip=True)

    rating = _extract_imdb_rating(soup, html)

    year = ""
    year_candidates = []
    for meta_el in soup.select(
        '[itemprop="datePublished"], [itemprop="copyrightYear"], .release-year, .movie-year, .year, .info-year, .f-year'
    ):
        year_candidates.append(meta_el.get_text(" ", strip=True))
    for link_el in soup.select('a[href*="/xfsearch/year/"], a[href*="/year/"], a[href*="/tseli/"]'):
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

    main_box = (
        soup.select_one(
            "article, .full-story, .movie-full, .f-main, .dle-content, main, #dle-content"
        )
        or soup
    )

    genres = []
    skip_genre_labels = {"ფილმები", "სერიალები", "თურქული სერიალები", "მთავარი", "ყველა", "სიახლეები"}
    for a in main_box.select(
        'a[href*="/xfsearch/genre/"], a[href*="/genre/"], a[href*="/janri/"], '
        '.genres a, .f-genre a, .movie-genre a, a[href*="/films/"]'
    ):
        if a.find_parent(class_=re.compile(r"nav|menu|header|footer|sidebar|related|similar|short-story|movie-card", re.I)):
            continue
        href_g = (a.get("href") or "").strip().lower()
        if "/films/" in href_g:
            g_segs = [s for s in urlparse(href_g).path.strip("/").split("/") if s]
            if len(g_segs) != 2 or g_segs[1] == "page":
                continue
        g = a.get_text(strip=True).strip(" ,•|/")
        if g and g.lower() not in skip_genre_labels and g not in genres and 2 <= len(g) < 32:
            genres.append(g)

    actors = []
    for a in main_box.select(
        'a[href*="/xfsearch/actors/"], a[href*="/xfsearch/actor/"], a[href*="/actors/"], '
        'a[href*="/actor/"], a[href*="/msaxiobebi/"], [itemprop="actor"] [itemprop="name"], '
        '[itemprop="actor"], .actors a, .cast a, .f-actors a'
    ):
        act = a.get_text(" ", strip=True)
        if act and act not in actors and 1 < len(act) < 60:
            actors.append(act)

    director_list = []
    for d in main_box.select(
        'a[href*="/xfsearch/director/"], a[href*="/director/"], a[href*="/rejisori/"], '
        '[itemprop="director"] [itemprop="name"], [itemprop="director"], .director a, .f-director a'
    ):
        dir_name = d.get_text(" ", strip=True)
        if dir_name and dir_name not in director_list and 1 < len(dir_name) < 60:
            director_list.append(dir_name)

    for ld_script in soup.select('script[type="application/ld+json"]'):
        try:
            ld_raw = json.loads(ld_script.string or ld_script.get_text() or "{}")
            ld_nodes = ld_raw if isinstance(ld_raw, list) else [ld_raw]
            for node in ld_nodes:
                if not isinstance(node, dict):
                    continue
                for act_obj in (node.get("actor") or []):
                    name_val = act_obj.get("name") if isinstance(act_obj, dict) else str(act_obj or "")
                    name_val = name_val.strip()
                    if name_val and name_val not in actors and 1 < len(name_val) < 60:
                        actors.append(name_val)
                dir_raw = node.get("director") or []
                dir_items = dir_raw if isinstance(dir_raw, list) else [dir_raw]
                for dir_obj in dir_items:
                    d_val = dir_obj.get("name") if isinstance(dir_obj, dict) else str(dir_obj or "")
                    d_val = d_val.strip()
                    if d_val and d_val not in director_list and 1 < len(d_val) < 60:
                        director_list.append(d_val)
                ld_genres = node.get("genre") or []
                if isinstance(ld_genres, str):
                    ld_genres = [ld_genres]
                if isinstance(ld_genres, list):
                    for lg in ld_genres:
                        lg_clean = str(lg or "").strip()
                        if lg_clean and lg_clean not in genres and 2 <= len(lg_clean) < 32:
                            genres.append(lg_clean)
        except Exception:
            pass

    next_label_pat = r"(?=\s+(?:რეჟისორი|მსახიობები|როლებში|ჟანრები|ჟანრი|ქვეყანა|წელი|ხანგრძლივობა|ხარისხი|გახმოვანება|IMDB|director|actors|cast|genre|country|year)\s*[:\-]|$)"
    for info_row in main_box.select("li, p, div.f-info, div.movie-info, span"):
        row_txt = info_row.get_text(" ", strip=True)
        if not row_txt or len(row_txt) > 360:
            continue
        if not genres:
            m_gen = re.search(
                r"(?:ჟანრები|ჟანრი|genre|genres)\s*[:\-]\s*(.+?)" + next_label_pat,
                row_txt,
                re.IGNORECASE,
            )
            if m_gen:
                for part in re.split(r"[,;/•|]", m_gen.group(1)):
                    cand_g = re.sub(r"\s+", " ", part).strip(" .")
                    if cand_g and cand_g.lower() not in skip_genre_labels and cand_g not in genres and 2 <= len(cand_g) < 32:
                        genres.append(cand_g)
        if not actors:
            m_act = re.search(
                r"(?:მსახიობები|როლებში|actors|cast)\s*[:\-]\s*(.+?)" + next_label_pat,
                row_txt,
                re.IGNORECASE,
            )
            if m_act:
                for part in re.split(r"[,;/•|]", m_act.group(1)):
                    cand_act = re.sub(r"\s+", " ", part).strip(" .")
                    if cand_act and cand_act not in actors and 1 < len(cand_act) < 60:
                        actors.append(cand_act)
        if not director_list:
            m_dir = re.search(
                r"(?:რეჟისორი|director)\s*[:\-]\s*(.+?)" + next_label_pat,
                row_txt,
                re.IGNORECASE,
            )
            if m_dir:
                for part in re.split(r"[,;/•|]", m_dir.group(1)):
                    cand_dir = re.sub(r"\s+", " ", part).strip(" .")
                    if cand_dir and cand_dir not in director_list and 1 < len(cand_dir) < 60:
                        director_list.append(cand_dir)

    actors = actors[:15]
    director = ", ".join(director_list[:4])

    desc = ""
    desc_el = soup.select_one(
        '[itemprop="description"], .full-text, .story-text, .movie-desc, .f-desc, .desc'
    )
    if desc_el:
        desc = desc_el.get_text(" ", strip=True)
    if not desc:
        og_d = soup.select_one('meta[property="og:description"], meta[name="description"]')
        desc = (og_d.get("content") or "").strip() if og_d else ""

    if not genres:
        genres = infer_fallback_genres(title_ka or title_en, desc, default_category)
    if default_category == "animations" and not any("ანიმაც" in g.lower() for g in genres):
        genres.insert(0, "ანიმაცია")

    raw_img = ""
    og_img = soup.select_one('meta[property="og:image"]')
    if og_img:
        raw_img = (og_img.get("content") or "").strip()
    if not raw_img:
        p_img = soup.select_one(".poster img, .movie-poster img, .f-poster img, img[data-src]")
        if p_img:
            raw_img = (p_img.get("data-src") or p_img.get("src") or "").strip()
    poster = clean_poster_url(soup, raw_img)

    # Strip related/similar cards before scanning for quality & episode markers
    main_clone = BeautifulSoup(str(main_box), "html.parser")
    for rel_el in main_clone.select(".related, .similar, .recommended, .short-story, .movie-card, aside"):
        rel_el.decompose()
    main_text = main_clone.get_text(" ", strip=True)

    if re.search(r"\b(2160p?|4k|uhd)\b", main_text, re.IGNORECASE):
        quality = "4K"
    elif re.search(r"\b(1080p?|fhd)\b", main_text, re.IGNORECASE):
        quality = "FHD"
    else:
        quality = "HD"

    has_multi_episode_playlist = False
    pl_m = re.search(r"playlist\s*:\s*(\{.*?\})\s*\};", html, re.DOTALL)
    if pl_m:
        try:
            pl_obj = json.loads(pl_m.group(1))
            if isinstance(pl_obj, dict):
                total_pl_eps = sum(len(v) for v in pl_obj.values() if isinstance(v, list))
                if len(pl_obj) > 1 or total_pl_eps > 1:
                    has_multi_episode_playlist = True
        except Exception:
            pass

    has_episode_markers = has_multi_episode_playlist or bool(
        re.search(r"სეზონი\s*\d+|სერია\s*\d+|\bseason\s*\d+|\bepisode\s*\d+", main_text, re.IGNORECASE)
    )
    is_series = (
        default_category == "series"
        or "serial" in page_url.lower()
        or "sezoni" in page_url.lower()
        or has_episode_markers
    )

    # Strict Georgian-content detection (title, dubbing meta field, or player tabs)
    has_geo_dub = bool(
        re.search(r"ქართულად|ქართული|qartulad|kartulad", f"{title_ka} {page_url}", re.IGNORECASE)
        or re.search(r"გახმოვანება\s*[:\-]?\s*[^\n]{0,40}\b(?:geo|ქარ)", main_text, re.IGNORECASE)
        or re.search(r">\s*ქართულად\s*<|>\s*ქართული\s*<|>\s*geo\s*<", html, re.IGNORECASE)
    )

    return {
        "type": "series" if is_series else "movie",
        "title_ka": title_ka,
        "title_en": title_en,
        "year": year,
        "rating": rating,
        "genre": ", ".join(genres),
        "actors": actors,
        "director": director,
        "description": cap_description(desc, 320),
        "poster": poster,
        "quality": quality,
        "has_geo_dub": has_geo_dub,
    }


async def discover_kinolab_categories(session: aiohttp.ClientSession, context=None):
    """Discovers live category URLs (movies, animations, anime, series) from kinolab.cc homepage."""
    movies_url = MOVIES_CAT_URL
    animations_url = ANIMATIONS_CAT_URL
    anime_url = ANIME_CAT_URL
    series_map = dict(SERIES_CATEGORIES)

    status, html, _ = await fetch_capped_text_with_cors(
        session, f"{BASE_URL}/", HEADERS, MAX_MANIFEST_BYTES
    )
    print(f"DIAG | home status={status} len={len(html)}", flush=True)
    if (status != 200 or len(html) < 1500) and context is not None:
        pg = await context.new_page()
        try:
            resp = await pg.goto(f"{BASE_URL}/", wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(2.0)
            html = await pg.content()
            status = resp.status if resp else 200
            print(f"DIAG | home_pw status={status} len={len(html)}", flush=True)
        except Exception as e:
            print(f"DIAG | home_pw_err={e}", flush=True)
        finally:
            await pg.close()

    if status != 200 or not html:
        return movies_url, animations_url, anime_url, series_map

    soup = BeautifulSoup(html, "html.parser")
    base_host = (urlparse(BASE_URL).hostname or "").lower()
    discovered_series = {}

    for a in soup.select("a[href]"):
        raw_href = (a.get("href") or "").strip()
        if not raw_href or raw_href.startswith("#") or raw_href.startswith("javascript:"):
            continue
        full_href = urljoin(f"{BASE_URL}/", raw_href)
        parsed = urlparse(full_href)
        if (parsed.hostname or "").lower() != base_host:
            continue
        path = parsed.path or "/"
        path_segments = [seg for seg in path.strip("/").split("/") if seg]
        if (
            not (1 <= len(path_segments) <= 2)
            or re.search(r"\.html$", path)
            or path_segments[0].lower() in ("page", "user", "xfsearch", "engine")
        ):
            continue
        clean_cat = f"{parsed.scheme}://{parsed.netloc}/{'/'.join(path_segments)}/"
        low_path = path.lower()
        label = a.get_text(" ", strip=True)
        low_lbl = label.lower()
        combined = f"{low_lbl} {low_path}"
        has_series_word = ("serial" in combined) or ("სერიალ" in combined)
        has_turk_word = ("turq" in combined) or ("turk" in combined) or ("თურქ" in combined)

        if (
            "animats" in low_path
            or "animac" in low_path
            or "animation" in low_path
            or "ანიმაც" in low_lbl
        ):
            animations_url = clean_cat
        elif len(path_segments) == 1 and ("anime" in low_path or "ანიმე" in low_lbl):
            anime_url = clean_cat
        elif len(path_segments) == 1 and has_turk_word and has_series_word:
            discovered_series["თურქული სერიალები"] = clean_cat
        elif len(path_segments) == 1 and has_series_word and not has_turk_word:
            discovered_series["სერიალები"] = clean_cat
        elif len(path_segments) == 1 and ("film" in low_path or "movie" in low_path or "ფილმ" in low_lbl):
            movies_url = clean_cat

    if discovered_series:
        series_map = discovered_series
    return movies_url, animations_url, anime_url, series_map


def _is_kinolab_post_href(href: str) -> bool:
    """Returns True if href points to a kinolab.cc movie, series, animation, or anime post."""
    if not href:
        return False
    try:
        parsed = urlparse(href)
    except Exception:
        return False
    base_host = (urlparse(BASE_URL).hostname or "").lower()
    if (parsed.hostname or "").lower() != base_host:
        return False
    path = parsed.path or ""
    if not path or path == "/" or any(part in path for part in EXCLUDE_PATH_PARTS):
        return False
    for pat in POST_HREF_PATTERNS:
        try:
            if pat and re.search(pat, path, re.IGNORECASE):
                return True
        except re.error:
            pass
    return False


async def get_paged_links_with_progress(
    session: aiohttp.ClientSession, cat_url: str, start_page: int, max_pages: int, context=None
):
    """Collects post URLs across paginated category pages in parallel batches with 404 short-circuit and early stop."""
    results = []
    seen = set()
    base_clean = cat_url.rstrip("/")
    use_pw_cats = bool(_PAG_CFG.get("use_playwright_for_categories", False)) and context is not None
    batch_size = max(1, min(BROWSER_CONCURRENCY, 2)) if use_pw_cats else max(1, min(HTTP_CONCURRENCY, 6))

    async def _fetch_single_cat_page(p_num: int):
        p_url = f"{base_clean}/" if p_num == 1 else PAGINATION_TEMPLATE.format(base=base_clean, page=p_num)
        if use_pw_cats:
            pg = await context.new_page()
            try:
                resp = await pg.goto(p_url, wait_until="domcontentloaded", timeout=25000)
                try:
                    await pg.wait_for_load_state("networkidle", timeout=6000)
                except Exception:
                    await asyncio.sleep(2.0)
                body = await pg.content()
                st = resp.status if resp else 200
                return p_num, p_url, st, body
            except Exception as e:
                print(f"DIAG | cat_page_pw_err url={p_url} err={e}", flush=True)
                return p_num, p_url, 0, ""
            finally:
                await pg.close()
        st, body, _ = await fetch_capped_text_with_cors(
            session, p_url, HEADERS, MAX_MANIFEST_BYTES
        )
        return p_num, p_url, st, body

    offset = 0
    while offset < max_pages:
        batch_end = min(max_pages, offset + batch_size)
        page_nums = [start_page + off for off in range(offset, batch_end)]
        fetched = await asyncio.gather(
            *(_fetch_single_cat_page(pn) for pn in page_nums),
            return_exceptions=True,
        )
        stop_paging = False
        for item in fetched:
            if isinstance(item, BaseException):
                stop_paging = True
                break
            page_num, page_url, status, html = item
            print(f"DIAG | cat_page url={page_url} status={status} len={len(html)}", flush=True)
            # Never launch Chromium Playwright on explicit 404/410 end-of-pagination pages
            if status in (404, 410):
                stop_paging = True
                break
            if (status != 200 or len(html) < 1500) and context is not None:
                pg = await context.new_page()
                try:
                    resp = await pg.goto(page_url, wait_until="domcontentloaded", timeout=25000)
                    await asyncio.sleep(2.0)
                    html = await pg.content()
                    status = resp.status if resp else 200
                    print(f"DIAG | cat_page_pw url={page_url} status={status} len={len(html)}", flush=True)
                except Exception as e:
                    print(f"DIAG | cat_page_pw_err url={page_url} err={e}", flush=True)
                finally:
                    await pg.close()
            if status != 200 or not html:
                stop_paging = True
                break
            soup = BeautifulSoup(html, "html.parser")
            page_found = 0
            sample_hrefs = []
            for a in soup.select("a[href]"):
                raw_href = (a.get("href") or "").strip()
                if not raw_href or raw_href.startswith("#"):
                    continue
                href = urljoin(f"{BASE_URL}/", raw_href)
                if len(sample_hrefs) < 6 and BASE_URL in href:
                    sample_hrefs.append(href)
                if _is_kinolab_post_href(href) and href not in seen:
                    seen.add(href)
                    results.append((page_num, href))
                    page_found += 1
            print(
                f"DIAG | cat_parsed url={page_url} found={page_found} sample={sample_hrefs[:4]}",
                flush=True,
            )
            # Stop pagination when a page yields fewer than min_items_per_page new links (default 1)
            min_page_items = max(1, int(_PAG_CFG.get("min_items_per_page") or 1))
            if page_found < min_page_items:
                stop_paging = True
                break
        if stop_paging:
            break
        offset = batch_end
    return results


def movie_key(item: dict) -> str:
    """Builds a normalized deduplication key for movie items."""
    t = (item.get("title_ka") or item.get("title_en") or "").strip().lower()
    y = str(item.get("year") or "").strip()
    return f"{t}|{y}"


def series_key(item: dict) -> str:
    """Builds a normalized deduplication key for series items."""
    return (item.get("title_ka") or item.get("title_en") or "").strip().lower()


def _atomic_write_bytes(target_path: str, raw_bytes: bytes):
    """Writes binary content atomically via a temporary file and os.replace."""
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(raw_bytes)
    os.replace(tmp_path, target_path)


def _atomic_write_text(target_path: str, text: str):
    """Writes UTF-8 text atomically via a temporary file and os.replace."""
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, target_path)


def _sort_seasons_dict(seasons_dict: dict) -> dict:
    """Sorts season keys numerically ('1', '2', ..., '10') and episodes by episode number."""
    out = {}
    if not isinstance(seasons_dict, dict):
        return out
    sorted_keys = sorted(
        seasons_dict.keys(),
        key=lambda k: int(k) if str(k).isdigit() else 999999,
    )
    for sk in sorted_keys:
        eps = seasons_dict.get(sk)
        if not isinstance(eps, list) or not eps:
            continue
        sorted_eps = sorted(
            [e for e in eps if isinstance(e, dict)],
            key=lambda e: int(e.get("episode") or 0),
        )
        if sorted_eps:
            out[str(sk)] = sorted_eps
    return out


def _series_episode_count(ser: dict) -> int:
    """Counts total episodes across all seasons of a series item."""
    seasons = (ser or {}).get("seasons")
    if not isinstance(seasons, dict):
        return 0
    return sum(len(v) for v in seasons.values() if isinstance(v, list))


def load_existing_data(docs_dir: str = DOCS_DIR):
    """Loads existing shards, series catalog, and run state from docs_dir."""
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
                    m["id"] = stable_item_id("mov", k, m.get("id") or "")
                    movies_by_key[k] = m
        except Exception as exc:
            print(f"WARN | load_existing_data failed reading {sp}: {exc}", flush=True)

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
                            entry["id"] = stable_item_id("ser", sk, entry.get("id") or "")
                            series_by_key[sk] = entry
                    elif entry.get("type") == "movie":
                        mk = movie_key(entry)
                        if mk and mk != "|" and mk not in movies_by_key:
                            if not entry.get("category"):
                                entry["category"] = "movies"
                            entry["id"] = stable_item_id("mov", mk, entry.get("id") or "")
                            movies_by_key[mk] = entry
            elif isinstance(cat_data, dict):
                for s in cat_data.get("series", []):
                    if isinstance(s, dict):
                        sk = series_key(s)
                        if sk:
                            s["id"] = stable_item_id("ser", sk, s.get("id") or "")
                            series_by_key[sk] = s
                for m in cat_data.get("movies", []):
                    if isinstance(m, dict):
                        mk = movie_key(m)
                        if mk and mk != "|" and mk not in movies_by_key:
                            if not m.get("category"):
                                m["category"] = "movies"
                            m["id"] = stable_item_id("mov", mk, m.get("id") or "")
                            movies_by_key[mk] = m
        except Exception as exc:
            print(f"WARN | load_existing_data failed reading {catalog_path}: {exc}", flush=True)

    state_path = os.path.join(docs_dir, STATE_FILE)
    state = {
        "source_base": BASE_URL,
        "next_page_movies": 1,
        "next_page_animations": 1,
        "next_page_anime": 1,
        "next_page_series": 1,
        "page_cursors": {},
        "purge_cursor": 0,
        "series_purge_cursor": 0,
        "known_urls": [],
        "failed_urls": {},
        "decoy_filenames": sorted(_DECOY_FILENAMES),
        "rating_backfilled_urls": [],
        "pending_series": [],
        "series_checked_at": {},
        "last_run_at": None,
        "total_movies": len(movies_by_key),
        "total_series": len(series_by_key),
    }
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                if loaded.get("source_base") != BASE_URL:
                    loaded["next_page_movies"] = 1
                    loaded["next_page_animations"] = 1
                    loaded["next_page_anime"] = 1
                    loaded["next_page_series"] = 1
                    loaded["page_cursors"] = {}
                    loaded["failed_urls"] = {}
                    loaded["rating_backfilled_urls"] = []
                    loaded["pending_series"] = []
                    loaded["series_checked_at"] = {}
                    loaded["source_base"] = BASE_URL
                elif "next_page_movies" not in loaded and "next_page" in loaded:
                    loaded["next_page_movies"] = int(loaded.get("next_page") or 1)
                state.update(loaded)
        except Exception as exc:
            print(f"WARN | load_existing_data failed reading {state_path}: {exc}", flush=True)

    if not isinstance(state.get("page_cursors"), dict):
        state["page_cursors"] = {}
    if not isinstance(state.get("known_urls"), list):
        state["known_urls"] = []
    if not isinstance(state.get("pending_series"), list):
        state["pending_series"] = []
    if not isinstance(state.get("series_checked_at"), dict):
        state["series_checked_at"] = {}
    if not isinstance(state.get("decoy_filenames"), list):
        state["decoy_filenames"] = sorted(_DECOY_FILENAMES)
    for _df in state["decoy_filenames"]:
        if isinstance(_df, str) and _df.strip():
            _DECOY_FILENAMES.add(_df.strip().lower())

    return list(movies_by_key.values()), list(series_by_key.values()), state


async def backfill_missing_ratings(
    session: aiohttp.ClientSession,
    movies: list,
    series: list,
    state: dict,
    batch_size: int = RATING_BACKFILL_BATCH,
) -> tuple:
    """
    Fast HTTP-only (0 Playwright) backfill that populates missing IMDb ratings on existing
    movies and series using already-tracked kinolab.cc post URLs in STATE_FILE.
    Returns (updated_movies_count, updated_series_count).
    """
    if batch_size <= 0:
        return 0, 0

    movies_missing_by_key = {}
    movies_missing_by_title = {}
    for m in movies:
        if not isinstance(m, dict) or m.get("rating"):
            continue
        mk = movie_key(m)
        if mk and mk != "|":
            movies_missing_by_key[mk] = m
        t_ka = (m.get("title_ka") or "").strip().lower()
        if t_ka and t_ka not in movies_missing_by_title:
            movies_missing_by_title[t_ka] = m

    series_missing_by_key = {}
    for s in series:
        if not isinstance(s, dict) or s.get("rating"):
            continue
        sk = series_key(s)
        if sk:
            series_missing_by_key[sk] = s

    if not movies_missing_by_key and not series_missing_by_key:
        return 0, 0

    done_urls = [
        u.strip()
        for u in (state.get("rating_backfilled_urls") or [])
        if isinstance(u, str) and u.strip()
    ]
    done_set = set(done_urls)

    candidate_urls = []
    seen_c = set()
    for u in list(state.get("known_urls") or []) + list((state.get("series_checked_at") or {}).keys()):
        if not isinstance(u, str):
            continue
        cu = u.strip()
        if cu and cu not in done_set and cu not in seen_c and _is_kinolab_post_href(cu):
            seen_c.add(cu)
            candidate_urls.append(cu)

    if not candidate_urls:
        return 0, 0

    batch = candidate_urls[:batch_size]
    sem = asyncio.Semaphore(HTTP_CONCURRENCY)

    async def _fetch_one_rating(post_url: str):
        async with sem:
            st, html, _ = await fetch_capped_text_with_cors(
                session, post_url, HEADERS, MAX_MANIFEST_BYTES
            )
        if st != 200 or len(html) < 1200:
            return post_url, None
        meta = parse_metadata(html, post_url)
        return post_url, meta

    results = await asyncio.gather(
        *(_fetch_one_rating(u) for u in batch),
        return_exceptions=True,
    )

    upd_m = 0
    upd_s = 0
    sample_miss_logged = False
    for res in results:
        if isinstance(res, BaseException):
            continue
        p_url, meta = res
        if p_url not in done_set:
            done_set.add(p_url)
            done_urls.append(p_url)
        if not isinstance(meta, dict):
            continue
        rat = (meta.get("rating") or "").strip()
        if not rat:
            if not sample_miss_logged:
                print(
                    f"DIAG | rating_sample_miss url={p_url} title='{meta.get('title_ka', '')}'",
                    flush=True,
                )
                sample_miss_logged = True
            continue
        mk = movie_key(meta)
        t_ka = (meta.get("title_ka") or "").strip().lower()
        sk = series_key(meta)
        matched = False
        if mk in movies_missing_by_key:
            movies_missing_by_key[mk]["rating"] = rat
            del movies_missing_by_key[mk]
            upd_m += 1
            matched = True
        elif t_ka in movies_missing_by_title and not movies_missing_by_title[t_ka].get("rating"):
            movies_missing_by_title[t_ka]["rating"] = rat
            upd_m += 1
            matched = True
        if not matched and sk in series_missing_by_key:
            series_missing_by_key[sk]["rating"] = rat
            del series_missing_by_key[sk]
            upd_s += 1

    state["rating_backfilled_urls"] = done_urls[-25000:]
    remaining = max(0, len(candidate_urls) - len(batch))
    print(
        f"DIAG | rating_backfill checked={len(batch)} updated_movies={upd_m} "
        f"updated_series={upd_s} remaining_urls={remaining}",
        flush=True,
    )
    return upd_m, upd_s


async def purge_legacy_decoy_movies(
    session: aiohttp.ClientSession, movies: list, state: dict, batch_size: int = PURGE_CHECK_BATCH
):
    """Checks a cursor-bounded batch of movies, updates cors flag, and removes decoy/non-HTTPS streams."""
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
            verdict, _, cors_ok = await inspect_stream_verdict(session, u, MIN_DURATION_SEC)
            return idx, verdict, cors_ok

    results = await asyncio.gather(*(verify_idx(i) for i in indices_to_check))
    bad_indices = set()
    for idx, verdict, cors_ok in results:
        if verdict == "decoy":
            bad_indices.add(idx)
        elif verdict == "valid":
            movies[idx]["cors"] = bool(cors_ok)

    if bad_indices:
        cleaned = [m for i, m in enumerate(movies) if i not in bad_indices]
    else:
        cleaned = movies

    removed_count = len(bad_indices)
    next_cursor = end_idx - removed_count
    state["purge_cursor"] = next_cursor if next_cursor < len(cleaned) else 0
    return cleaned, removed_count


async def purge_and_merge_series(
    session: aiohttp.ClientSession, series_list: list, state: dict, batch_size: int = SERIES_PURGE_BATCH
):
    """Checks a cursor-bounded batch of series episodes, updates cors flags, and drops decoy/non-HTTPS episodes."""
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
        all_eps_cors = []
        for s_key, eps in seasons.items():
            if not isinstance(eps, list):
                continue

            async def check_ep(ep_obj):
                if not isinstance(ep_obj, dict):
                    return None, False, False
                u = (ep_obj.get("stream_url") or "").strip()
                async with sem:
                    verdict, _, cors_ok = await inspect_stream_verdict(session, u, MIN_DURATION_SEC)
                return ep_obj, (verdict == "decoy"), cors_ok

            ep_results = await asyncio.gather(*(check_ep(e) for e in eps))
            kept_eps = []
            for ep_obj, is_decoy, cors_ok in ep_results:
                if ep_obj is None:
                    continue
                if is_decoy:
                    purged_eps += 1
                else:
                    ep_copy = dict(ep_obj)
                    ep_copy["cors"] = bool(cors_ok)
                    all_eps_cors.append(bool(cors_ok))
                    kept_eps.append(ep_copy)
            if kept_eps:
                new_seasons[str(s_key)] = kept_eps

        if new_seasons:
            ser_copy["seasons"] = _sort_seasons_dict(new_seasons)
            ser_copy["cors"] = bool(all_eps_cors and all(all_eps_cors))
            cleaned_series.append(ser_copy)
        else:
            removed_series_count += 1

    next_cursor = end_idx - removed_series_count
    state["series_purge_cursor"] = next_cursor if next_cursor < len(cleaned_series) else 0
    return cleaned_series, purged_eps


def merge_series_item(existing_ser: dict, incoming_ser: dict) -> dict:
    """Merges incoming episodes and metadata into an existing series entry."""
    merged = dict(existing_ser)
    merged["id"] = stable_item_id(
        "ser",
        series_key(existing_ser) or series_key(incoming_ser),
        existing_ser.get("id") or incoming_ser.get("id") or "",
    )
    existing_seasons = dict(existing_ser.get("seasons") or {})
    incoming_seasons = incoming_ser.get("seasons") or {}
    for s_key, inc_eps in incoming_seasons.items():
        s_str = str(s_key)
        cur_eps = list(existing_seasons.get(s_str) or [])
        by_ep_num = {int(e.get("episode") or 0): e for e in cur_eps if isinstance(e, dict)}
        for ep in (inc_eps or []):
            if not isinstance(ep, dict):
                continue
            ep_num = int(ep.get("episode") or 0)
            ep_url = (ep.get("stream_url") or "").strip()
            if ep_num > 0 and is_valid_stream_url(ep_url):
                if ep_num not in by_ep_num or not is_valid_stream_url(by_ep_num[ep_num].get("stream_url") or ""):
                    by_ep_num[ep_num] = ep
        combined_eps = [by_ep_num[k] for k in sorted(by_ep_num.keys()) if k > 0]
        if combined_eps:
            existing_seasons[s_str] = combined_eps
    merged["seasons"] = _sort_seasons_dict(existing_seasons)
    if incoming_ser.get("poster"):
        merged["poster"] = incoming_ser["poster"]
    if incoming_ser.get("description"):
        merged["description"] = incoming_ser["description"]
    if incoming_ser.get("rating"):
        merged["rating"] = incoming_ser["rating"]
    if incoming_ser.get("genre"):
        merged["genre"] = incoming_ser["genre"]
    if incoming_ser.get("actors"):
        merged["actors"] = incoming_ser["actors"]
    if incoming_ser.get("director"):
        merged["director"] = incoming_ser["director"]
    if incoming_ser.get("added_at") and not merged.get("added_at"):
        merged["added_at"] = incoming_ser["added_at"]
    if incoming_ser.get("category") and (
        not merged.get("category")
        or incoming_ser.get("category") in ("anime", "animations")
    ):
        merged["category"] = incoming_ser["category"]
    if "cors" in incoming_ser:
        merged["cors"] = bool(incoming_ser["cors"])
    return merged


def clean_episode_title(raw_title: str, ep_num: int) -> str:
    """Strips UI status badges like 'ახლა უყურებ' from scraped episode labels."""
    txt = re.sub(r"\s+", " ", (raw_title or "").strip())
    txt = re.sub(r"(?:ახლა\s*უყურებ|now\s*watching|playing)", "", txt, flags=re.IGNORECASE).strip(" -•|:\t\n")
    m_ser = re.search(r"(სერია\s*\d+|\d+\s*სერია|ეპიზოდი\s*\d+|\d+\s*ეპიზოდი|episode\s*\d+|ep\.?\s*\d+)", txt, re.IGNORECASE)
    if m_ser:
        return re.sub(r"\s+", " ", m_ser.group(1)).strip()
    return txt if (txt and len(txt) <= 40) else f"სერია {ep_num}"


def ensure_genre_tag(genre_str: str, tag: str) -> str:
    """Ensures a required genre tag (e.g. 'ანიმაცია') is present in a comma-separated genre string."""
    parts = [g.strip() for g in (genre_str or "").split(",") if g.strip()]
    if not any(tag.lower() in p.lower() for p in parts):
        parts.insert(0, tag)
    return ", ".join(parts)


def _normalize_audio_lang(raw_label: str, url: str = "") -> tuple:
    """Normalizes an audio dubbing label or stream URL into (code, display_label, priority_bonus)."""
    clean = re.sub(r"\s+", " ", (raw_label or "").strip())
    low = clean.lower()
    if clean:
        if re.search(r"\b(geo|ge)\b|ქართ", low):
            return "GEO", "ქართული", 100
        if re.search(r"\b(eng|en)\b|ინგლ|orig", low):
            return "ENG", "ინგლისური", 80
        if re.search(r"\b(rus|ru)\b|რუს", low):
            return "RUS", "რუსული", 60
        if re.search(r"\b(tur|tr)\b|თურქ", low):
            return "TUR", "თურქული", 55
        if len(clean) <= 24:
            return clean.upper()[:8], clean, 40

    u_path = (urlparse(url or "").path or "").lower()
    u_tail = u_path.rsplit("/", 1)[-1]
    if re.search(r"(?:^|[_\-/\.])(eng|en|english|orig)(?:[_\-/\.0-9]|$)", u_path):
        return "ENG", "ინგლისური", 80
    if re.search(r"(?:^|[_\-/\.])(rus|ru|russian)(?:[_\-/\.0-9]|$)", u_path):
        return "RUS", "რუსული", 60
    if re.search(r"(?:^|[_\-/\.])(tur|tr|turk)(?:[_\-/\.0-9]|$)", u_path):
        return "TUR", "თურქული", 55
    if re.search(r"(?:^|[_\-/\.])(geo|ge|qartulad|kartulad)(?:[_\-/\.0-9]|$)", u_tail):
        return "GEO", "ქართული", 100
    return "GEO", "ქართული", 50


def parse_labeled_tracks_from_json(body_text: str) -> list:
    """Extracts labeled audio tracks [{'lang': 'GEO', 'label': 'ქართული', 'url': '...'}] from JSON."""
    scored_tracks = []
    try:
        data = json.loads(body_text)
    except Exception:
        return []

    tracks = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    for track in tracks:
        if not isinstance(track, dict):
            continue
        raw_lbl = str(track.get("label") or track.get("title") or track.get("lang") or "").strip()
        lang_code, disp_label, lang_bonus = _normalize_audio_lang(raw_lbl)

        sources = track.get("sources")
        if isinstance(sources, list):
            for src in sources:
                if not isinstance(src, dict):
                    continue
                file_u = (src.get("file") or src.get("url") or src.get("src") or "").replace("\\/", "/").strip()
                if not is_valid_stream_url(file_u):
                    continue
                q_label = str(src.get("label") or "").lower()
                q_bonus = 40 if ("1080" in q_label or "fhd" in q_label) else (30 if ("720" in q_label or "hd" in q_label) else 20)
                c_code, c_disp, c_bonus = _normalize_audio_lang(raw_lbl or q_label, file_u)
                scored_tracks.append((max(lang_bonus, c_bonus) + q_bonus, c_code, c_disp, file_u))

        direct_file = (track.get("file") or track.get("url") or track.get("src") or "").replace("\\/", "/").strip()
        if is_valid_stream_url(direct_file):
            c_code, c_disp, c_bonus = _normalize_audio_lang(raw_lbl, direct_file)
            scored_tracks.append((max(lang_bonus, c_bonus) + 10, c_code, c_disp, direct_file))

    scored_tracks.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    seen_urls = set()
    for _, l_code, d_lbl, u in scored_tracks:
        if u not in seen_urls:
            seen_urls.add(u)
            out.append({"lang": l_code, "label": d_lbl, "url": u})
    return out


def extract_labeled_tracks_from_text(text: str) -> list:
    """Extracts labeled audio tracks from strict JSON, PlayerJS [LANG]url syntax, and JS object literals."""
    if not text:
        return []
    out = parse_labeled_tracks_from_json(text)
    seen = {(t["lang"], t["url"]) for t in out}
    cleaned = text.replace("\\/", "/")

    for raw_lbl, raw_u in re.findall(
        r"[\[\{]([^\]\}]{2,24})[\]\}](https?://[^\s\"'<>\\\]\},]+(?:\.m3u8|\.mp4)[^\s\"'<>\\\]\},]*)",
        cleaned,
    ):
        clean_u = raw_u.rstrip("\\").strip()
        if not is_valid_stream_url(clean_u):
            continue
        if not re.search(r"(geo|ge|eng|en|rus|ru|tur|tr|ქარ|ინგ|რუს|თურქ|orig|ორიგ)", raw_lbl, re.IGNORECASE):
            continue
        l_code, d_lbl, _ = _normalize_audio_lang(raw_lbl, clean_u)
        if (l_code, clean_u) not in seen:
            seen.add((l_code, clean_u))
            out.append({"lang": l_code, "label": d_lbl, "url": clean_u})

    js_patterns = [
        r"""(?:title|label|lang|voice)\s*[:=]\s*["']([^"']{2,24})["'][^{}]{0,220}?(?:file|url|src)\s*[:=]\s*["'](https?://[^"']+(?:\.m3u8|\.mp4)[^"']*)["']""",
        r"""(?:file|url|src)\s*[:=]\s*["'](https?://[^"']+(?:\.m3u8|\.mp4)[^"']*)["'][^{}]{0,220}?(?:title|label|lang|voice)\s*[:=]\s*["']([^"']{2,24})["']""",
    ]
    for idx_p, pat in enumerate(js_patterns):
        for m in re.findall(pat, cleaned, re.IGNORECASE):
            raw_lbl, raw_u = (m[0], m[1]) if idx_p == 0 else (m[1], m[0])
            clean_u = raw_u.rstrip("\\").strip()
            if not is_valid_stream_url(clean_u):
                continue
            if not re.search(r"(geo|ge|eng|en|rus|ru|tur|tr|ქარ|ინგ|რუს|თურქ|orig|ორიგ)", raw_lbl, re.IGNORECASE):
                continue
            l_code, d_lbl, _ = _normalize_audio_lang(raw_lbl, clean_u)
            if (l_code, clean_u) not in seen:
                seen.add((l_code, clean_u))
                out.append({"lang": l_code, "label": d_lbl, "url": clean_u})

    return out


def extract_streams_from_text(text: str) -> list:
    """Finds candidate M3U8/MP4 stream URLs inside HTML, scripts, or JSON responses."""
    if not text:
        return []
    found = [t["url"] for t in extract_labeled_tracks_from_text(text)]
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


async def pick_best_geo_stream(
    session: aiohttp.ClientSession, streams: list, labeled_hints: list = None
) -> tuple:
    """
    Scores and validates candidate HTTPS streams for Georgian (GEO) playback only.
    Returns (best_url, cors_ok, diagnostic_reasons).
    """
    hint_lang_by_url = {}
    for tr in (labeled_hints or []):
        if isinstance(tr, dict) and tr.get("url") and tr.get("lang"):
            hint_lang_by_url[str(tr["url"]).strip()] = str(tr["lang"]).strip().upper()

    deduped = []
    seen = set()
    for u in (streams or []):
        clean_u = (u or "").strip()
        if clean_u and clean_u not in seen and is_valid_stream_url(clean_u):
            seen.add(clean_u)
            deduped.append(clean_u)

    if not deduped:
        return "", False, ["no_https_candidates"]

    def score(u: str) -> int:
        low = u.lower()
        s = 0
        if PRIORITY_CDNS and any(cdn in low for cdn in PRIORITY_CDNS):
            s += 100
        elif "cdn" in low:
            s += 40
        lang_hint = hint_lang_by_url.get(u, "")
        if lang_hint == "GEO":
            s += 80
        elif lang_hint in ("ENG", "RUS", "TUR"):
            s -= 120
        if any(tok in low for tok in ("qartulad", "kartulad", "_geo", "/geo")):
            s += 50
        if re.search(r"(?:^|[_\-/\.])(eng|rus|ru|english|russian)(?:[_\-/\.0-9]|$)", urlparse(low).path):
            s -= 80
        if "master.m3u8" in low or "playlist.m3u8" in low or "index.m3u8" in low:
            s += 30
        elif ".m3u8" in low:
            s += 20
        elif ".mp4" in low:
            s += 10
        return s

    ordered = sorted(
        enumerate(deduped),
        key=lambda pair: (score(pair[1]), -pair[0]),
        reverse=True,
    )
    reasons = []
    for _, cand in ordered[:8]:
        verdict, reason, cors_ok = await inspect_stream_verdict(session, cand, MIN_DURATION_SEC)
        reasons.append(f"{reason}")
        if verdict == "valid":
            return cand, bool(cors_ok), reasons
    return "", False, reasons[:4]


async def _ensure_geo_tab_active(page, debug_notes: list) -> bool:
    """
    Checks player language tabs and clicks ONLY the Georgian ('ქართულად' / 'GEO') tab
    if present and not already active. Never clicks ENG, RU, trailer, or TV tabs.
    Returns True if a Georgian tab exists on the page (or no language switcher exists).
    """
    try:
        res = await page.evaluate(r"""() => {
            const root =
                document.querySelector('.f-player, .movie-player, .player-box, .player-wrap, #player, .tabs-box, .player-tabs') ||
                document.querySelector('article, .full-story, main, #dle-content') ||
                document.body ||
                document;
            const candidates = Array.from(
                root.querySelectorAll(
                    '.player-tabs button, .player-tabs li, .player-tabs a, .tabs-box button, .tabs-box li, .tabs-box a, ' +
                    '[data-player], [data-lang], [data-voice], .voice-item, .dub-item, .lang-item, button, li'
                )
            );
            const geoRe = /^(?:ქართულად|ქართული|ქარ|geo|ge)(?:[\s\-:|\(\[].{0,20})?$/i;
            const otherLangRe = /^(?:eng|en|rus|ru|tur|tr|ინგლისური|რუსული|თურქული|ორიგინალი|original)$/i;
            let geoEl = null;
            let hasAnyLangTab = false;
            for (const el of candidates) {
                if (el.closest('nav, header, footer, .sidebar, .related, .movie-card, .short-story')) continue;
                if (el.querySelector('button, li, a')) continue;
                const txt = (el.textContent || '').replace(/\s+/g, ' ').trim();
                if (!txt || txt.length > 32) continue;
                if (geoRe.test(txt)) {
                    hasAnyLangTab = true;
                    geoEl = el;
                    break;
                }
                if (otherLangRe.test(txt)) {
                    hasAnyLangTab = true;
                }
            }
            if (geoEl) {
                const cls = (geoEl.className || '').toString().toLowerCase();
                const isActive = cls.includes('active') || cls.includes('current') || cls.includes('selected') || geoEl.getAttribute('aria-selected') === 'true';
                if (!isActive) {
                    geoEl.click();
                    return { foundGeo: true, clicked: true, hasAnyLangTab: true };
                }
                return { foundGeo: true, clicked: false, hasAnyLangTab: true };
            }
            return { foundGeo: false, clicked: false, hasAnyLangTab };
        }""")
        if res and res.get("clicked"):
            debug_notes.append("clicked:geo_tab")
            await asyncio.sleep(0.6)
        if res and res.get("hasAnyLangTab") and not res.get("foundGeo"):
            return False
        return True
    except Exception:
        return True


def parse_structured_playlist_dict(raw_obj, _depth: int = 0) -> dict:
    """
    Normalizes a playlist JSON structure into {season_num_str: [ep_dict, ...]}.
    Supports dict-of-seasons, API wrapper objects (data/seasons/episodes/playlist),
    PlayerJS folder-array seasons, and flat episode lists (including season-tagged items).
    """
    if _depth > 3:
        return {}
    seasons_map = {}
    if isinstance(raw_obj, dict):
        for k, v in raw_obj.items():
            if not isinstance(v, list) or not v:
                continue
            if not all(isinstance(x, dict) for x in v):
                continue
            m_num = re.search(r"\d+", str(k))
            if not m_num:
                continue
            s_key = str(int(m_num.group(0)))
            seasons_map[s_key] = v
        if seasons_map:
            return seasons_map
        for wrap_key in ("playlist", "seasons", "episodes", "data", "items", "result"):
            sub = raw_obj.get(wrap_key)
            if isinstance(sub, (dict, list)) and sub:
                nested = parse_structured_playlist_dict(sub, _depth + 1)
                if nested:
                    return nested
        return seasons_map

    if isinstance(raw_obj, list) and raw_obj and all(isinstance(x, dict) for x in raw_obj):
        for child_key in ("folder", "episodes", "items"):
            folder_nodes = [x for x in raw_obj if isinstance(x.get(child_key), list) and x.get(child_key)]
            if folder_nodes:
                for idx, node in enumerate(folder_nodes):
                    raw_t = str(
                        node.get("season")
                        or node.get("season_number")
                        or node.get("number")
                        or node.get("title")
                        or node.get("name")
                        or f"{idx + 1}"
                    )
                    m_num = re.search(r"\d+", raw_t)
                    s_key = str(int(m_num.group(0))) if m_num else str(idx + 1)
                    ep_dicts = [e for e in node[child_key] if isinstance(e, dict)]
                    if ep_dicts:
                        seasons_map[s_key] = ep_dicts
                if seasons_map:
                    return seasons_map
        # Group flat episode lists that carry a season / season_number field
        if any(any(sk in x for sk in ("season", "season_number", "season_num")) for x in raw_obj):
            grouped = {}
            for ep in raw_obj:
                if not any(k in ep for k in ("file", "url", "src", "sources", "stream", "streams", "title", "episode", "episode_number")):
                    continue
                raw_s = ep.get("season") or ep.get("season_number") or ep.get("season_num") or "1"
                m_s = re.search(r"\d+", str(raw_s))
                s_key = str(int(m_s.group(0))) if m_s else "1"
                grouped.setdefault(s_key, []).append(ep)
            if grouped:
                return grouped
        if len(raw_obj) >= 2 and any(
            any(k in x for k in ("file", "url", "src", "sources", "stream", "streams", "title")) for x in raw_obj
        ):
            seasons_map["1"] = raw_obj
    return seasons_map


def extract_playlist_from_html(html: str) -> dict:
    """Attempts to extract a structured season/episode playlist JSON directly from page HTML/JS."""
    if not html:
        return {}
    patterns = (
        r"playlist\s*:\s*(\{.*?\})\s*\};",
        r"playlist\s*[:=]\s*(\[\s*\{.*?\}\s*\])\s*[;,\}]",
        r"file\s*:\s*(\[\s*\{.*?\}\s*\])\s*[;,\}]",
    )
    for pat in patterns:
        m = re.search(pat, html, re.DOTALL)
        if not m:
            continue
        try:
            parsed = parse_structured_playlist_dict(json.loads(m.group(1)))
            if parsed:
                return parsed
        except Exception:
            continue
    return {}


def _extract_direct_urls_from_ep_obj(ep_obj: dict) -> tuple:
    """Extracts direct candidate stream URLs and labeled language hints from an episode dict."""
    if not isinstance(ep_obj, dict):
        return [], []
    raw_json = json.dumps(ep_obj, ensure_ascii=False)
    hints = extract_labeled_tracks_from_text(raw_json)
    urls = [h["url"] for h in hints]
    for u in extract_streams_from_text(raw_json):
        if u not in urls:
            urls.append(u)
    return urls, hints


async def _wait_for_new_stream(
    captured_streams: list,
    prev_len: int,
    exclude_url: str = "",
    max_ticks: int = 10,
    tick_sec: float = 0.3,
) -> list:
    """
    Waits for newly captured stream URLs, breaking immediately on a new .m3u8 so a
    4.78 MB coming-soon/promo .mp4 never short-circuits before the real HLS stream arrives.
    """
    for _ in range(max_ticks):
        new_slice = [u for u in captured_streams[prev_len:] if u != exclude_url]
        if any(".m3u8" in u.lower() for u in new_slice):
            return new_slice
        await asyncio.sleep(tick_sec)
    return [u for u in captured_streams[prev_len:] if u != exclude_url]


async def _validate_direct_playlist_parallel(
    session: aiohttp.ClientSession,
    playlist_map: dict,
    max_episodes_per_season: int,
    existing_seasons: dict = None,
) -> tuple:
    """
    Validates a structured playlist whose episode objects already carry direct stream URLs
    using parallel aiohttp workers (0 browser clicks). Reuses already-verified episode URLs
    from existing_seasons with 0 HTTP overhead during incremental updates.
    Returns (seasons_out, series_cors_flags, expected_seasons, expected_total_eps).
    """
    sorted_season_keys = sorted(playlist_map.keys(), key=lambda x: int(x) if x.isdigit() else 9999)
    expected_seasons = len(sorted_season_keys)
    expected_total_eps = sum(
        len(playlist_map[sk]) if max_episodes_per_season <= 0 else min(len(playlist_map[sk]), max_episodes_per_season)
        for sk in sorted_season_keys
    )

    has_direct_urls = False
    for sk in sorted_season_keys:
        for ep in playlist_map[sk][:2]:
            u_list, _ = _extract_direct_urls_from_ep_obj(ep)
            if u_list:
                has_direct_urls = True
                break
        if has_direct_urls:
            break

    if not has_direct_urls:
        return {}, [], expected_seasons, expected_total_eps

    existing_ep_lookup = {}
    if isinstance(existing_seasons, dict):
        for ex_sk, ex_eps in existing_seasons.items():
            if not isinstance(ex_eps, list):
                continue
            for ex_ep in ex_eps:
                if not isinstance(ex_ep, dict):
                    continue
                ex_u = (ex_ep.get("stream_url") or "").strip()
                if ex_u and is_valid_stream_url(ex_u):
                    try:
                        ex_num = int(ex_ep.get("episode") or 0)
                    except (TypeError, ValueError):
                        ex_num = 0
                    if ex_num > 0:
                        existing_ep_lookup[(str(ex_sk), ex_num)] = {
                            "stream_url": ex_u,
                            "cors": bool(ex_ep.get("cors")),
                        }

    seasons_out = {}
    series_cors_flags = []
    sem = asyncio.Semaphore(HTTP_CONCURRENCY)
    for sk in sorted_season_keys:
        raw_eps = playlist_map[sk]
        if max_episodes_per_season > 0:
            raw_eps = raw_eps[:max_episodes_per_season]

        async def validate_direct_ep(ep_idx: int, ep_obj: dict, season_key: str = str(sk)):
            ep_num = ep_idx + 1
            raw_t = str(ep_obj.get("title") or ep_obj.get("name") or f"სერია {ep_num}")
            ep_title = clean_episode_title(raw_t, ep_num)
            u_cands, h_cands = _extract_direct_urls_from_ep_obj(ep_obj)
            if not u_cands:
                return None
            cached_ep = existing_ep_lookup.get((season_key, ep_num))
            if cached_ep and cached_ep["stream_url"] in u_cands:
                return {
                    "episode": ep_num,
                    "title": ep_title,
                    "stream_url": cached_ep["stream_url"],
                    "cors": cached_ep["cors"],
                }
            async with sem:
                best_u, cors_ok, _ = await pick_best_geo_stream(session, u_cands, h_cands)
            if not best_u:
                return None
            return {
                "episode": ep_num,
                "title": ep_title,
                "stream_url": best_u,
                "cors": bool(cors_ok),
            }

        results = await asyncio.gather(*(validate_direct_ep(i, ep) for i, ep in enumerate(raw_eps)))
        ep_list = [r for r in results if r is not None]
        if ep_list:
            for ep_r in ep_list:
                series_cors_flags.append(bool(ep_r["cors"]))
            seasons_out[str(sk)] = ep_list

    return _sort_seasons_dict(seasons_out), series_cors_flags, expected_seasons, expected_total_eps


async def _open_series_playlist_panel(page):
    """Clicks the 'ეპიზოდები' / playlist toggle button if collapsed."""
    try:
        toggled = await page.evaluate(r"""() => {
            const btns = Array.from(document.querySelectorAll('button, a, div, span'));
            const epToggle = btns.find(el => {
                if (el.closest('nav, header, footer, .sidebar, .related')) return false;
                const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
                return t.length <= 28 && /^(?:ეპიზოდები|სერიები|სეზონები|episodes|playlist)/i.test(t);
            });
            if (epToggle) {
                epToggle.click();
                return true;
            }
            return false;
        }""")
        if toggled:
            await asyncio.sleep(0.5)
    except Exception:
        pass


async def _discover_dom_seasons(page) -> list:
    """
    Discovers all available season numbers from player DOM selects, explicit season tabs,
    and paginated numeric bars ('< [1] [2] [3] >').
    """
    found = set()
    try:
        for step in range(15):
            nums = await page.evaluate(r"""() => {
                const root =
                    document.querySelector('.f-player, .movie-player, .player-box, .player-wrap, #player, .seasons-box, .jw-playlist') ||
                    document.querySelector('article, .full-story, main, #dle-content') ||
                    document;
                const out = new Set();
                // 1. <select> dropdowns
                const selEls = Array.from(root.querySelectorAll('select[name*="season" i], select[class*="season" i], select[id*="season" i]'));
                for (const sel of selEls) {
                    for (const opt of Array.from(sel.options || [])) {
                        const m = (opt.textContent || opt.value || '').match(/\d+/);
                        if (m) {
                            const n = parseInt(m[0], 10);
                            if (n >= 1 && n <= 50) out.add(n);
                        }
                    }
                }
                // 2. Explicit [data-season] / .season-* buttons
                const nodes = Array.from(
                    root.querySelectorAll('[data-season], .season-item, .season-btn, .season-tab, .seasons button, .seasons li, .seasons a, .seasons-list button, .seasons-list li, button, li')
                );
                for (const el of nodes) {
                    if (el.closest('nav, header.site-header, footer, .sidebar, .related, .movie-card, .short-story, .pagination')) continue;
                    const ds = el.getAttribute('data-season');
                    if (ds && /^\d+$/.test(ds.trim())) {
                        const n = parseInt(ds.trim(), 10);
                        if (n >= 1 && n <= 50) out.add(n);
                        continue;
                    }
                    if (el.querySelector('button, li, a')) continue;
                    const txt = (el.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!txt || txt.length > 28) continue;
                    const m = txt.match(/^(?:სეზონი|season)\s*(\d+)$/i) || txt.match(/^(\d+)\s*(?:სეზონი|season)$/i);
                    if (m) {
                        const n = parseInt(m[1], 10);
                        if (n >= 1 && n <= 50) out.add(n);
                    }
                }
                if (out.size > 0) return Array.from(out).sort((a, b) => a - b);

                // 3. Paginated numeric buttons inside a container mentioning 'სეზონი' / 'season' ('< [1] [2] [3] >')
                const boxes = Array.from(root.querySelectorAll('div, ul, section, header'));
                for (const box of boxes) {
                    if (box.closest('.pagination, footer, .sidebar, .related, .movie-card, .short-story')) continue;
                    const boxTxt = (box.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!boxTxt || boxTxt.length > 220 || !/სეზონ|season/i.test(boxTxt)) continue;
                    const btns = Array.from(box.querySelectorAll('button, li, a, span'));
                    for (const b of btns) {
                        if (b.querySelector('button, li, a')) continue;
                        const t = (b.textContent || '').replace(/\s+/g, ' ').trim();
                        const m = t.match(/^(?:სეზონი\s*)?(\d{1,2})$/i);
                        if (m) {
                            const n = parseInt(m[1], 10);
                            if (n >= 1 && n <= 50) out.add(n);
                        }
                    }
                    if (out.size > 0) return Array.from(out).sort((a, b) => a - b);
                }
                return [];
            }""")
            prev_size = len(found)
            for n in (nums or []):
                if isinstance(n, int) and 1 <= n <= 50:
                    found.add(n)
            if not found:
                break
            clicked_next = await page.evaluate(r"""() => {
                const root =
                    document.querySelector('.f-player, .movie-player, .player-box, .player-wrap, #player, .seasons-box, .jw-playlist') ||
                    document.querySelector('article, .full-story, main, #dle-content') ||
                    document;
                const boxes = Array.from(root.querySelectorAll('div, ul, section, header'));
                for (const box of boxes) {
                    if (box.closest('.pagination, footer, .sidebar, .related')) continue;
                    const boxTxt = (box.textContent || '').replace(/\s+/g, ' ').trim();
                    if (!boxTxt || boxTxt.length > 220 || !/სეზონ|season/i.test(boxTxt)) continue;
                    const arrows = Array.from(box.querySelectorAll('button, span, a, div'));
                    for (const a of arrows) {
                        const t = (a.textContent || '').trim();
                        const cls = (a.className || '').toString().toLowerCase();
                        if (
                            (t === '>' || t === '›' || t === '»' || cls.includes('next') || cls.includes('right')) &&
                            !a.disabled &&
                            !cls.includes('disabled')
                        ) {
                            a.click();
                            return true;
                        }
                    }
                }
                return false;
            }""")
            if not clicked_next:
                break
            await asyncio.sleep(0.3)
            if step > 0 and len(found) == prev_size:
                break
    except Exception:
        pass
    return sorted(found) if found else [1]


async def _click_dom_season(page, season_num: int) -> bool:
    """Clicks or selects a specific season number in the player DOM (supporting '<'/'>' arrow paging)."""
    try:
        for _ in range(16):
            res = await page.evaluate(
                r"""(targetNum) => {
                    const root =
                        document.querySelector('.f-player, .movie-player, .player-box, .player-wrap, #player, .seasons-box, .jw-playlist') ||
                        document.querySelector('article, .full-story, main, #dle-content') ||
                        document;
                    // 1. <select> dropdowns
                    const selEls = Array.from(root.querySelectorAll('select[name*="season" i], select[class*="season" i], select[id*="season" i]'));
                    for (const sel of selEls) {
                        const opt = Array.from(sel.options || []).find(o => {
                            const m = (o.textContent || o.value || '').match(/\d+/);
                            return m && parseInt(m[0], 10) === targetNum;
                        });
                        if (opt) {
                            sel.value = opt.value;
                            sel.dispatchEvent(new Event('change', { bubbles: true }));
                            return { found: true, paged: false };
                        }
                    }
                    const isTarget = (el) => {
                        if (el.closest('nav, header.site-header, footer, .sidebar, .related, .movie-card, .short-story, .pagination')) return false;
                        const ds = el.getAttribute('data-season');
                        if (ds && parseInt(ds.trim(), 10) === targetNum) return true;
                        if (el.querySelector('button, li, a')) return false;
                        const txt = (el.textContent || '').replace(/\s+/g, ' ').trim();
                        const m = txt.match(/^(?:სეზონი|season)\s*(\d+)$/i) || txt.match(/^(\d+)\s*(?:სეზონი|season)$/i) || txt.match(/^(\d{1,2})$/);
                        return m && parseInt(m[1], 10) === targetNum;
                    };
                    // 2. Explicit season buttons
                    let el = Array.from(
                        root.querySelectorAll('[data-season], .season-item, .season-btn, .season-tab, .seasons button, .seasons li, .seasons a, .seasons-list button, .seasons-list li')
                    ).find(isTarget);
                    // 3. Container with 'სეზონი' / 'season'
                    let seasonBox = null;
                    if (!el) {
                        const boxes = Array.from(root.querySelectorAll('div, ul, section, header'));
                        for (const box of boxes) {
                            if (box.closest('.pagination, footer, .sidebar, .related')) continue;
                            const boxTxt = (box.textContent || '').replace(/\s+/g, ' ').trim();
                            if (!boxTxt || boxTxt.length > 220 || !/სეზონ|season/i.test(boxTxt)) continue;
                            seasonBox = box;
                            el = Array.from(box.querySelectorAll('button, li, a, span')).find(isTarget);
                            if (el) break;
                        }
                    }
                    if (el) {
                        el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                        el.click();
                        return { found: true, paged: false };
                    }
                    if (seasonBox) {
                        const visNums = Array.from(seasonBox.querySelectorAll('button, li, a, span'))
                            .map(n => ((n.textContent || '').trim().match(/^(\d{1,2})$/) || [])[1])
                            .filter(Boolean)
                            .map(x => parseInt(x, 10));
                        const minVis = visNums.length ? Math.min(...visNums) : 1;
                        const goLeft = targetNum < minVis;
                        const arrows = Array.from(seasonBox.querySelectorAll('button, span, a, div'));
                        for (const a of arrows) {
                            const t = (a.textContent || '').trim();
                            const cls = (a.className || '').toString().toLowerCase();
                            if (a.disabled || cls.includes('disabled')) continue;
                            if (goLeft && (t === '<' || t === '‹' || t === '«' || cls.includes('prev') || cls.includes('left'))) {
                                a.click();
                                return { found: false, paged: true };
                            }
                            if (!goLeft && (t === '>' || t === '›' || t === '»' || cls.includes('next') || cls.includes('right'))) {
                                a.click();
                                return { found: false, paged: true };
                            }
                        }
                    }
                    return { found: false, paged: false };
                }""",
                season_num,
            )
            if res and res.get("found"):
                await asyncio.sleep(0.55)
                return True
            if res and res.get("paged"):
                await asyncio.sleep(0.25)
                continue
            break
    except Exception:
        pass
    return False


async def _read_visible_dom_episodes(page) -> list:
    """Reads unique visible episode labels inside the player/playlist container (with full-page fallback)."""
    try:
        labels = await page.evaluate(r"""() => {
            const scopedRoot =
                document.querySelector('.jw-playlist, .episodes-list, .episode-list, .player-episodes, .seasons-box, .f-player, .movie-player, #player, [class*="episode" i], [class*="season" i]') ||
                document;
            const primaryNodes = Array.from(
                scopedRoot.querySelectorAll('[data-episode], .episode-item, .ep-item, .playlist-item, .jw-playlist-item')
            );
            const nodes = primaryNodes.length > 0
                ? primaryNodes
                : Array.from(scopedRoot.querySelectorAll('button, li, a, [role="button"], div, span'));
            const epRe = /(?:(?:სერია|ეპიზოდი|ეპ\.?|episode|ep\.?)\s*\d+|\b\d+\s*(?:სერია|ეპიზოდი|episode))/i;
            const out = [];
            const seen = new Set();
            for (const n of nodes) {
                if (n.closest('nav, header, footer, .sidebar, .related, .movie-card, .short-story')) continue;
                if (primaryNodes.length === 0 && (n.tagName === 'DIV' || n.tagName === 'SPAN') && n.querySelector('button, li, a, div')) continue;
                const t = (n.textContent || '').replace(/\s+/g, ' ').trim();
                if (!t || t.length > 64) continue;
                if (!epRe.test(t)) continue;
                if (!seen.has(t)) {
                    seen.add(t);
                    out.push(t);
                }
            }
            return out;
        }""")
        return list(labels or [])
    except Exception:
        return []


async def _click_dom_episode(page, target_label: str) -> bool:
    """Clicks a specific episode item inside the player/playlist container."""
    try:
        return bool(
            await page.evaluate(
                r"""(targetLbl) => {
                    const scopedRoot =
                        document.querySelector('.jw-playlist, .episodes-list, .episode-list, .player-episodes, .seasons-box, .f-player, .movie-player, #player, [class*="episode" i], [class*="season" i]') ||
                        document;
                    const epNodes = Array.from(
                        scopedRoot.querySelectorAll('[data-episode], .episode-item, .ep-item, .playlist-item, .jw-playlist-item, li, button, a, [role="button"], div, span')
                    ).filter(n => !n.closest('nav, header, footer, .sidebar, .related, .movie-card, .short-story'));
                    let target = epNodes.find(n => (n.textContent || '').replace(/\s+/g, ' ').trim() === targetLbl);
                    if (!target) {
                        target = epNodes.find(n => (n.textContent || '').replace(/\s+/g, ' ').trim().includes(targetLbl));
                    }
                    if (target) {
                        const clickable = target.closest('button, a, li, [role="button"], [data-episode]') || target;
                        clickable.scrollIntoView({ block: 'center', inline: 'nearest' });
                        clickable.click();
                        return true;
                    }
                    return false;
                }""",
                target_label,
            )
        )
    except Exception:
        return False


async def _scrape_all_series_seasons_and_episodes(
    page,
    session: aiohttp.ClientSession,
    html: str,
    captured_streams: list,
    labeled_track_hints: list,
    intercepted_playlists: list,
    max_episodes_per_season: int,
    existing_seasons: dict = None,
) -> tuple:
    """
    Collects ALL seasons and ALL episodes for a series or anime.
    Uses fast parallel validation for direct JSON playlists, .m3u8-preferred waiting on clicks,
    and a consecutive-miss Circuit Breaker so broken series fail fast in seconds instead of minutes.
    Returns (seasons_out, series_cors_flags, expected_seasons, expected_total_eps).
    """
    seasons_out = {}
    series_cors_flags = []
    expected_seasons = 0
    expected_total_eps = 0

    playlist_map = {}
    for pl_cand in intercepted_playlists:
        parsed_pl = parse_structured_playlist_dict(pl_cand)
        if parsed_pl:
            total_c = sum(len(v) for v in parsed_pl.values())
            total_cur = sum(len(v) for v in playlist_map.values())
            if total_c > total_cur:
                playlist_map = parsed_pl

    if not playlist_map:
        playlist_map = extract_playlist_from_html(html)

    if playlist_map:
        direct_seasons, direct_cors, expected_seasons, expected_total_eps = await _validate_direct_playlist_parallel(
            session, playlist_map, max_episodes_per_season, existing_seasons=existing_seasons
        )
        if direct_seasons:
            return direct_seasons, direct_cors, expected_seasons, expected_total_eps

        sorted_season_keys = sorted(playlist_map.keys(), key=lambda x: int(x) if x.isdigit() else 9999)
        await _open_series_playlist_panel(page)
        abort_series = False
        for s_idx, sk in enumerate(sorted_season_keys):
            if abort_series:
                break
            s_num_int = int(sk) if sk.isdigit() else (s_idx + 1)
            season_prev_len = len(captured_streams)
            if s_idx > 0 or len(sorted_season_keys) > 1:
                await _click_dom_season(page, s_num_int)

            raw_eps = playlist_map[sk]
            if max_episodes_per_season > 0:
                raw_eps = raw_eps[:max_episodes_per_season]
            ep_list = []
            last_ep_url = ""
            consecutive_misses = 0
            for idx, ep in enumerate(raw_eps):
                raw_ep_title = str(ep.get("title") or ep.get("name") or f"სერია {idx + 1}")
                ep_title = clean_episode_title(raw_ep_title, idx + 1)
                if s_idx == 0 and idx == 0:
                    first_u, first_cors, _ = await pick_best_geo_stream(
                        session, captured_streams, labeled_track_hints
                    )
                    if first_u:
                        last_ep_url = first_u
                        series_cors_flags.append(bool(first_cors))
                        ep_list.append({
                            "episode": 1,
                            "title": ep_title,
                            "stream_url": first_u,
                            "cors": bool(first_cors),
                        })
                    else:
                        consecutive_misses += 1
                    continue

                if idx == 0 and len(captured_streams) > season_prev_len:
                    new_slice = [u for u in captured_streams[season_prev_len:] if u != last_ep_url]
                    if new_slice:
                        cand_u, cand_cors, _ = await pick_best_geo_stream(session, new_slice)
                        if cand_u:
                            last_ep_url = cand_u
                            consecutive_misses = 0
                            series_cors_flags.append(bool(cand_cors))
                            ep_list.append({
                                "episode": 1,
                                "title": ep_title,
                                "stream_url": cand_u,
                                "cors": bool(cand_cors),
                            })
                            continue

                prev_len = len(captured_streams)
                clicked = await _click_dom_episode(page, raw_ep_title)
                if not clicked:
                    clicked = await _click_dom_episode(page, ep_title)
                got_ep = False
                if clicked:
                    new_slice = await _wait_for_new_stream(
                        captured_streams, prev_len, exclude_url=last_ep_url, max_ticks=10, tick_sec=0.3
                    )
                    if new_slice:
                        cand_u, cand_cors, _ = await pick_best_geo_stream(session, new_slice)
                        if cand_u:
                            last_ep_url = cand_u
                            got_ep = True
                            consecutive_misses = 0
                            series_cors_flags.append(bool(cand_cors))
                            ep_list.append({
                                "episode": idx + 1,
                                "title": ep_title,
                                "stream_url": cand_u,
                                "cors": bool(cand_cors),
                            })
                if not got_ep:
                    consecutive_misses += 1
                    if consecutive_misses >= SERIES_MISS_CIRCUIT_BREAKER:
                        print(
                            f"    [CIRCUIT_BREAKER] season={sk} stopped after {consecutive_misses} consecutive misses (got {len(ep_list)}/{len(raw_eps)} eps)",
                            flush=True,
                        )
                        if s_idx == 0 and len(ep_list) <= 1:
                            abort_series = True
                        break
            if ep_list:
                seasons_out[str(sk)] = ep_list

    if not seasons_out:
        await _open_series_playlist_panel(page)
        season_nums = await _discover_dom_seasons(page)
        expected_seasons = len(season_nums)
        expected_total_eps = 0
        last_ep_url = ""
        abort_series = False

        for s_idx, s_num in enumerate(season_nums):
            if abort_series:
                break
            season_prev_len = len(captured_streams)
            if len(season_nums) > 1:
                await _click_dom_season(page, s_num)
                await asyncio.sleep(0.35)

            dom_ep_labels = await _read_visible_dom_episodes(page)
            if max_episodes_per_season > 0:
                dom_ep_labels = dom_ep_labels[:max_episodes_per_season]
            expected_total_eps += len(dom_ep_labels)

            if not dom_ep_labels:
                continue

            ep_list = []
            consecutive_misses = 0
            for idx, raw_lbl in enumerate(dom_ep_labels):
                m_ep_num = re.search(r"(\d+)", clean_episode_title(raw_lbl, idx + 1))
                ep_num = int(m_ep_num.group(1)) if m_ep_num else (idx + 1)
                clean_lbl = clean_episode_title(raw_lbl, ep_num)

                if s_idx == 0 and idx == 0:
                    first_u, first_cors, _ = await pick_best_geo_stream(
                        session, captured_streams, labeled_track_hints
                    )
                    if first_u:
                        last_ep_url = first_u
                        series_cors_flags.append(bool(first_cors))
                        ep_list.append({
                            "episode": ep_num,
                            "title": clean_lbl,
                            "stream_url": first_u,
                            "cors": bool(first_cors),
                        })
                    else:
                        consecutive_misses += 1
                    continue

                if idx == 0 and len(captured_streams) > season_prev_len:
                    new_slice = [u for u in captured_streams[season_prev_len:] if u != last_ep_url]
                    if new_slice:
                        cand_u, cand_cors, _ = await pick_best_geo_stream(session, new_slice)
                        if cand_u:
                            last_ep_url = cand_u
                            consecutive_misses = 0
                            series_cors_flags.append(bool(cand_cors))
                            ep_list.append({
                                "episode": ep_num,
                                "title": clean_lbl,
                                "stream_url": cand_u,
                                "cors": bool(cand_cors),
                            })
                            continue

                prev_len = len(captured_streams)
                clicked = await _click_dom_episode(page, raw_lbl)
                if not clicked:
                    clicked = await _click_dom_episode(page, clean_lbl)
                got_ep = False
                if clicked:
                    new_slice = await _wait_for_new_stream(
                        captured_streams, prev_len, exclude_url=last_ep_url, max_ticks=10, tick_sec=0.3
                    )
                    if new_slice:
                        cand_u, cand_cors, _ = await pick_best_geo_stream(session, new_slice)
                        if cand_u:
                            last_ep_url = cand_u
                            got_ep = True
                            consecutive_misses = 0
                            series_cors_flags.append(bool(cand_cors))
                            ep_list.append({
                                "episode": ep_num,
                                "title": clean_lbl,
                                "stream_url": cand_u,
                                "cors": bool(cand_cors),
                            })
                if not got_ep:
                    consecutive_misses += 1
                    if consecutive_misses >= SERIES_MISS_CIRCUIT_BREAKER:
                        print(
                            f"    [CIRCUIT_BREAKER] season={s_num} stopped after {consecutive_misses} consecutive misses (got {len(ep_list)}/{len(dom_ep_labels)} eps)",
                            flush=True,
                        )
                        if s_idx == 0 and len(ep_list) <= 1:
                            abort_series = True
                        break

            if ep_list:
                seasons_out[str(s_num)] = ep_list

    return _sort_seasons_dict(seasons_out), series_cors_flags, expected_seasons, expected_total_eps


def _build_movie_dict(meta: dict, stream_u: str, cors_ok: bool, item_category: str, fast_tag: str = "") -> dict:
    """Builds a normalized movie/animation/anime record with strict GEO + HTTPS + cors schema."""
    low_g = (meta["genre"] or "").lower()
    is_anim_movie = (
        item_category == "animations"
        or (item_category == "movies" and "ანიმაც" in low_g and "ანიმე" not in low_g)
    )
    final_cat = "animations" if is_anim_movie else item_category
    final_genre = (
        ensure_genre_tag(meta["genre"], "ანიმაცია")
        if final_cat == "animations"
        else meta["genre"]
    )
    mk_val = f"{(meta['title_ka'] or meta['title_en']).strip().lower()}|{str(meta['year'] or '').strip()}"
    cors_label = "CORS" if cors_ok else "NATIVE"
    tag = f"OK_FAST:{final_cat}" if fast_tag else f"OK:{final_cat}"
    print(
        f"  [{tag}] {meta['title_ka']} ({meta['year']}) [GEO|{cors_label}] -> {stream_u[:80]}",
        flush=True,
    )
    rec = {
        "id": stable_item_id("mov", mk_val),
        "type": "movie",
        "title_ka": meta["title_ka"] or meta["title_en"],
        "title_en": meta["title_en"],
        "year": meta["year"],
        "rating": meta["rating"],
        "genre": final_genre,
        "actors": meta["actors"],
        "director": meta["director"],
        "description": cap_description(meta["description"], 320),
        "poster": meta["poster"],
        "quality": meta["quality"],
        "stream_url": stream_u,
        "streams": [{"lang": "GEO", "label": "ქართული", "url": stream_u}],
        "cors": bool(cors_ok),
        "category": final_cat,
        "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if STREAM_REFERER and not cors_ok:
        rec["referer"] = STREAM_REFERER
        rec["streams"][0]["referer"] = STREAM_REFERER
    if APK_ONLY_SOURCE and not cors_ok:
        rec["apk_only"] = True
        rec["streams"][0]["apk_only"] = True
    return rec


def _build_series_dict(
    meta: dict,
    seasons_out: dict,
    series_cors_flags: list,
    exp_seasons: int,
    exp_eps: int,
    item_category: str,
    fast_tag: str = "",
) -> dict:
    """Validates completeness and builds a normalized multi-season series/anime/animation record."""
    ep_total = sum(len(v) for v in seasons_out.values() if isinstance(v, list))
    if not seasons_out or ep_total == 0 or not (meta["title_ka"] or meta["title_en"]):
        return None

    # Strict completeness gate: NEVER save truncated "1 season / 1 episode" stubs when more exist
    if (
        (exp_eps >= 2 and ep_total < 2)
        or (exp_seasons >= 2 and len(seasons_out) < 2)
        or (exp_eps >= 4 and ep_total < max(2, int(exp_eps * 0.5)))
    ):
        print(
            f"  [INCOMPLETE_SERIES:{item_category}] {meta['title_ka']} | "
            f"got {len(seasons_out)}/{exp_seasons} seasons, {ep_total}/{exp_eps} eps -> SKIPPED",
            flush=True,
        )
        return None

    sk_val = (meta["title_ka"] or meta["title_en"]).strip().lower()
    low_sg = (meta["genre"] or "").lower()
    if item_category == "anime":
        ser_cat = "anime"
    elif item_category == "animations" or ("ანიმაც" in low_sg and "ანიმე" not in low_sg):
        ser_cat = "animations"
    else:
        ser_cat = "series"
    ser_genre = (
        ensure_genre_tag(meta["genre"], "ანიმაცია")
        if ser_cat == "animations"
        else meta["genre"]
    )
    ser_cors = bool(series_cors_flags and all(series_cors_flags))
    tag = f"OK_FULL_FAST:{ser_cat}" if fast_tag else f"OK_FULL:{ser_cat}"
    print(
        f"  [{tag}] {meta['title_ka']} ({len(seasons_out)}/{max(1, exp_seasons)} seasons, "
        f"{ep_total}/{max(ep_total, exp_eps)} eps, cors={ser_cors})",
        flush=True,
    )
    return {
        "id": stable_item_id("ser", sk_val),
        "type": "series",
        "title_ka": meta["title_ka"] or meta["title_en"],
        "title_en": meta["title_en"],
        "year": meta["year"],
        "rating": meta["rating"],
        "genre": ser_genre,
        "actors": meta["actors"],
        "director": meta["director"],
        "description": cap_description(meta["description"], 320),
        "poster": meta["poster"],
        "quality": meta["quality"],
        "cors": ser_cors,
        "category": ser_cat,
        "seasons": _sort_seasons_dict(seasons_out),
        "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


async def scrape_post(
    context,
    session: aiohttp.ClientSession,
    post_url: str,
    max_episodes_per_season: int = 0,
    item_category: str = "movies",
    force_movie: bool = False,
    allow_series: bool = True,
    browser_sem: asyncio.Semaphore = None,
    existing_series_map: dict = None,
):
    """
    Hybrid HTTP-First + Playwright scraper for Georgian (GEO-only) content on kinolab.cc.
    Stage 1 (aiohttp): instantly filters promos, non-GEO, and deferred series, and resolves
    static HTML streams / direct JSON playlists with zero browser overhead.
    Stage 2 (Playwright, bounded by browser_sem): handles dynamic JS players & DOM season walking.
    """
    # --- Stage 1: Fast HTTP-First Preflight (0 Chromium overhead) ---
    http_status, http_html, _ = await fetch_capped_text_with_cors(
        session, post_url, HEADERS, MAX_MANIFEST_BYTES
    )
    if http_status == 200 and len(http_html) >= 1500:
        http_meta = parse_metadata(http_html, post_url, default_category=item_category)
        if force_movie:
            http_meta["type"] = "movie"

        low_title_http = f"{http_meta.get('title_ka') or ''} {http_meta.get('title_en') or ''} {post_url}".lower()
        if BLOCK_TITLE_TOKENS and any(tok in low_title_http for tok in BLOCK_TITLE_TOKENS):
            print(f"  [SKIP_PROMO:{item_category}] {post_url} | title='{http_meta['title_ka']}'", flush=True)
            return None

        if http_meta["type"] == "series" and not allow_series:
            print(f"  [DEFER_SERIES:{item_category}] {post_url} | title='{http_meta['title_ka']}'", flush=True)
            return {"_deferred_series": True, "url": post_url, "category": item_category, "title_ka": http_meta["title_ka"]}

        if not http_meta.get("has_geo_dub") and re.search(r"გახმოვანება", http_html, re.IGNORECASE):
            print(f"  [SKIP_NON_GEO:{item_category}] {post_url} | title='{http_meta['title_ka']}'", flush=True)
            return None

        http_labeled = extract_labeled_tracks_from_text(http_html)
        http_streams = extract_streams_from_text(http_html)

        if http_meta.get("has_geo_dub"):
            if http_meta["type"] == "movie" and any(".m3u8" in u.lower() for u in http_streams):
                if (
                    not force_movie
                    and any(tok in u.lower() for u in http_streams for tok in ("/tvshows/", "/serial/"))
                ):
                    if not allow_series:
                        print(f"  [DEFER_SERIES:{item_category}] {post_url} | title='{http_meta['title_ka']}' (tvshows html)", flush=True)
                        return {"_deferred_series": True, "url": post_url, "category": item_category, "title_ka": http_meta["title_ka"]}
                    http_meta["type"] = "series"
                else:
                    fast_u, fast_cors, _ = await pick_best_geo_stream(session, http_streams, http_labeled)
                    if fast_u and (http_meta["title_ka"] or http_meta["title_en"]):
                        return _build_movie_dict(http_meta, fast_u, fast_cors, item_category, fast_tag="fast")

            if http_meta["type"] == "series" and allow_series:
                pl_fast = extract_playlist_from_html(http_html)
                if pl_fast:
                    sk_fast = (http_meta["title_ka"] or http_meta["title_en"] or "").strip().lower()
                    ex_ser_fast = (existing_series_map or {}).get(sk_fast) if sk_fast else None
                    ex_seasons_fast = ex_ser_fast.get("seasons") if isinstance(ex_ser_fast, dict) else None
                    s_out, s_cors, exp_s, exp_e = await _validate_direct_playlist_parallel(
                        session, pl_fast, max_episodes_per_season, existing_seasons=ex_seasons_fast
                    )
                    fast_ep_total = sum(len(v) for v in s_out.values() if isinstance(v, list))
                    if s_out and (exp_e >= 2 or fast_ep_total >= 2):
                        built = _build_series_dict(http_meta, s_out, s_cors, exp_s, exp_e, item_category, fast_tag="fast")
                        if built is not None:
                            return built

    # --- Stage 2: Playwright Fallback (bounded by browser_sem) ---
    async def _run_playwright_scrape():
        page = await context.new_page()
        captured_streams = []
        labeled_track_hints = []
        intercepted_playlists = []
        seen_hint_urls = set()
        debug_notes = []

        def add_stream(u: str, lang_hint: str = ""):
            if is_valid_stream_url(u):
                if u not in captured_streams:
                    captured_streams.append(u)
                if lang_hint and u not in seen_hint_urls:
                    seen_hint_urls.add(u)
                    l_code, d_lbl, _ = _normalize_audio_lang(lang_hint, u)
                    labeled_track_hints.append({"lang": l_code, "label": d_lbl, "url": u})

        async def route_handler(route):
            try:
                url = route.request.url
                low_u = url.lower()
                low_path = (urlparse(low_u).path or "")
                low_fname = low_path.rsplit("/", 1)[-1]
                if (
                    "preroll" in low_u
                    or any(tok in low_u for tok in BLOCK_TITLE_TOKENS)
                    or "as-cashout" in low_u
                    or "pi-catfish" in low_u
                    or "statline" in low_u
                    or "doubleclick" in low_u
                    or low_fname in _DECOY_FILENAMES
                    or low_path.endswith((".ts", ".m4s", ".vtt", ".srt"))
                    or route.request.resource_type in ("image", "stylesheet", "font")
                ):
                    await route.abort()
                else:
                    await route.continue_()
            except Exception:
                pass

        await page.route("**/*", route_handler)

        def on_request(req):
            if ".m3u8" in req.url or ".mp4" in req.url:
                add_stream(req.url)

        async def on_response(res):
            r_url = res.url
            if ".m3u8" in r_url or ".mp4" in r_url:
                add_stream(r_url)
            ct = (res.headers.get("content-type") or "").lower()
            is_json_ct = "json" in ct
            if is_json_ct or any(
                ep in r_url
                for ep in ("episode.php", "jwp-fields", "/api/", "player", "playlist", "ajax", "embed", "controller.php", "season", "episode", "series", "stream", "source")
            ):
                try:
                    if (
                        any(k in ct for k in ("json", "text", "javascript", "mpegurl", "html"))
                        or "episode.php" in r_url
                        or "controller.php" in r_url
                    ):
                        body = await res.text()
                        if ("{" in body or "[" in body) and (".m3u8" in body or ".mp4" in body or "სერია" in body or "episode" in body.lower() or "season" in body.lower()):
                            try:
                                parsed_json = json.loads(body)
                                if parse_structured_playlist_dict(parsed_json):
                                    intercepted_playlists.append(parsed_json)
                                elif isinstance(parsed_json, dict) and parse_structured_playlist_dict(parsed_json.get("playlist")):
                                    intercepted_playlists.append(parsed_json["playlist"])
                            except Exception:
                                pass
                        for tr in extract_labeled_tracks_from_text(body):
                            add_stream(tr["url"], tr["lang"])
                        for s in extract_streams_from_text(body):
                            add_stream(s)
                except Exception:
                    pass

        page.on("request", on_request)
        page.on("response", on_response)

        try:
            await page.goto(post_url, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(0.45)
            html = await page.content()
            meta = parse_metadata(html, post_url, default_category=item_category)
            if force_movie:
                meta["type"] = "movie"

            if meta["type"] == "series" and not allow_series:
                print(f"  [DEFER_SERIES:{item_category}] {post_url} | title='{meta['title_ka']}'", flush=True)
                return {"_deferred_series": True, "url": post_url, "category": item_category, "title_ka": meta["title_ka"]}

            low_title_check = f"{meta.get('title_ka') or ''} {meta.get('title_en') or ''} {post_url}".lower()
            if BLOCK_TITLE_TOKENS and any(tok in low_title_check for tok in BLOCK_TITLE_TOKENS):
                print(f"  [SKIP_PROMO:{item_category}] {post_url} | title='{meta['title_ka']}'", flush=True)
                return None

            geo_tab_ok = await _ensure_geo_tab_active(page, debug_notes)
            if not geo_tab_ok or (not meta.get("has_geo_dub") and "clicked:geo_tab" not in debug_notes):
                print(f"  [SKIP_NON_GEO:{item_category}] {post_url} | title='{meta['title_ka']}'", flush=True)
                return None

            for tr in extract_labeled_tracks_from_text(html):
                add_stream(tr["url"], tr["lang"])
            for s in extract_streams_from_text(html):
                add_stream(s)

            # Wait preferentially for .m3u8 (do not break early on a coming-soon/promo .mp4)
            await _wait_for_new_stream(captured_streams, 0, max_ticks=7, tick_sec=0.25)

            if not any(".m3u8" in u.lower() for u in captured_streams):
                try:
                    clicked_info = await page.evaluate("""() => {
                        const selectors = [
                            '.jw-icon-display',
                            '.jw-display-icon-container',
                            '[id^="jf-container-"]',
                            'button.play',
                            '.play-btn',
                            'video'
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
                        await _wait_for_new_stream(captured_streams, 0, max_ticks=8, tick_sec=0.3)
                except Exception:
                    pass

            if not any(".m3u8" in u.lower() for u in captured_streams):
                for frame in page.frames:
                    if frame == page.main_frame:
                        continue
                    try:
                        f_url = frame.url or ""
                        if not f_url or f_url.startswith("about:"):
                            continue
                        for s in extract_streams_from_text(f_url):
                            add_stream(s)
                        f_html = await frame.content()
                        for tr in extract_labeled_tracks_from_text(f_html):
                            add_stream(tr["url"], tr["lang"])
                        for s in extract_streams_from_text(f_html):
                            add_stream(s)
                    except Exception:
                        pass

            if not captured_streams:
                iframe_srcs = [f.url for f in page.frames if f != page.main_frame and f.url][:2]
                print(
                    f"  [NO_STREAM:{item_category}] {post_url} | title='{meta['title_ka']}' | "
                    f"iframes={iframe_srcs} notes={debug_notes}",
                    flush=True,
                )
                return None

            # Post-load dynamic series detection (catches AJAX-loaded series; skips explicit /movie/ URLs)
            is_explicit_movie_url = bool(re.search(r"/movie/\d+", post_url, re.IGNORECASE))
            if meta["type"] == "movie" and not force_movie and not is_explicit_movie_url:
                dyn_has_series_pl = any(
                    sum(len(v) for v in parse_structured_playlist_dict(pl).values()) >= 2
                    for pl in intercepted_playlists
                )
                dyn_dom_eps = await _read_visible_dom_episodes(page)
                if (
                    dyn_has_series_pl
                    or len(dyn_dom_eps) >= 2
                    or any(tok in u.lower() for u in captured_streams for tok in ("/tvshows/", "/serial/"))
                ):
                    meta["type"] = "series"
                    if not allow_series:
                        print(f"  [DEFER_SERIES:{item_category}] {post_url} | title='{meta['title_ka']}' (dynamic series)", flush=True)
                        return {"_deferred_series": True, "url": post_url, "category": item_category, "title_ka": meta["title_ka"]}

            # Guard: if stream path is /movies/ and page has no series category, treat as movie
            if (
                meta["type"] == "series"
                and item_category != "series"
                and any("/movies/" in u.lower() for u in captured_streams)
                and not any(tok in u.lower() for u in captured_streams for tok in ("/tvshows/", "/serial/", "_s1", "_s2"))
            ):
                meta["type"] = "movie"

            if meta["type"] == "movie":
                stream_u, cors_ok, cand_reasons = await pick_best_geo_stream(
                    session, captured_streams, labeled_track_hints
                )
                if not stream_u or not (meta["title_ka"] or meta["title_en"]):
                    print(
                        f"  [REJECT:{item_category}] {meta['title_ka']} | reasons={cand_reasons}",
                        flush=True,
                    )
                    return None
                return _build_movie_dict(meta, stream_u, cors_ok, item_category)

            sk_pw = (meta["title_ka"] or meta["title_en"] or "").strip().lower()
            ex_ser_pw = (existing_series_map or {}).get(sk_pw) if sk_pw else None
            ex_seasons_pw = ex_ser_pw.get("seasons") if isinstance(ex_ser_pw, dict) else None
            seasons_out, series_cors_flags, exp_seasons, exp_eps = await _scrape_all_series_seasons_and_episodes(
                page,
                session,
                html,
                captured_streams,
                labeled_track_hints,
                intercepted_playlists,
                max_episodes_per_season,
                existing_seasons=ex_seasons_pw,
            )
            ep_total = sum(len(v) for v in seasons_out.values() if isinstance(v, list))
            if not seasons_out or ep_total == 0 or not (meta["title_ka"] or meta["title_en"]):
                print(
                    f"  [NO_SERIES_STREAMS:{item_category}] {post_url} | title='{meta['title_ka']}' "
                    f"(expected_seasons={exp_seasons}, expected_eps={exp_eps})",
                    flush=True,
                )
                return None

            return _build_series_dict(meta, seasons_out, series_cors_flags, exp_seasons, exp_eps, item_category)
        except Exception as e:
            print(f"  [ERR:{item_category}] {post_url} -> {e}", flush=True)
            return None
        finally:
            await page.close()

    if browser_sem is not None:
        async with browser_sem:
            return await _run_playwright_scrape()
    return await _run_playwright_scrape()


def write_shards_and_index(movies: list, series: list, state: dict, docs_dir: str = DOCS_DIR):
    """Atomically writes HTTPS-only GEO movie shards, movies_index.json, catalog.json, and STATE_FILE."""
    os.makedirs(docs_dir, exist_ok=True)

    valid_movies = []
    for m in movies[:MAX_MOVIES]:
        t_ka = (m.get("title_ka") or m.get("title_en") or "").strip()
        t_en = (m.get("title_en") or "").strip()
        s_u = (m.get("stream_url") or "").strip()
        low_su = s_u.lower()
        low_t = f"{t_ka} {t_en}".lower()
        if (
            not is_valid_https_url_syntax(s_u)
            or not (t_ka or t_en)
            or any(tok in low_su for tok in BLOCK_TITLE_TOKENS)
            or "ასვლა შოუ" in low_t
            or "/tvshows/" in low_su
        ):
            continue
        mk = f"{t_ka.lower()}|{str(m.get('year') or '').strip()}"
        raw_actors = m.get("actors") or m.get("cast") or []
        if isinstance(raw_actors, str):
            norm_actors = [a.strip() for a in raw_actors.split(",") if a.strip()]
        elif isinstance(raw_actors, list):
            norm_actors = [str(a).strip() for a in raw_actors if str(a).strip()]
        else:
            norm_actors = []
        raw_genre = (m.get("genre") or "").strip()
        raw_cat = (m.get("category") or "movies").strip()
        if raw_cat == "movies" and "ანიმაც" in raw_genre.lower() and "ანიმე" not in raw_genre.lower():
            raw_cat = "animations"
        if raw_cat == "animations":
            raw_genre = ensure_genre_tag(raw_genre, "ანიმაცია")
        row = {
            "id": stable_item_id("mov", mk, m.get("id") or ""),
            "type": "movie",
            "title_ka": t_ka,
            "title_en": t_en,
            "year": str(m.get("year") or "").strip(),
            "genre": raw_genre,
            "actors": norm_actors,
            "director": (m.get("director") or "").strip(),
            "description": cap_description(m.get("description") or "", 320),
            "poster": (m.get("poster") or "").strip(),
            "quality": (m.get("quality") or "HD").strip(),
            "stream_url": s_u,
            "streams": [{"lang": "GEO", "label": "ქართული", "url": s_u}],
            "cors": bool(m.get("cors", False)),
            "category": raw_cat,
        }
        if m.get("rating"):
            row["rating"] = str(m.get("rating")).strip()
        if m.get("added_at"):
            row["added_at"] = str(m.get("added_at")).strip()
        m_ref = str(m.get("referer") or "").strip()
        if m_ref:
            row["referer"] = m_ref
            row["streams"][0]["referer"] = m_ref
        if m.get("apk_only"):
            row["apk_only"] = True
            row["streams"][0]["apk_only"] = True
        valid_movies.append(row)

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
            except Exception as exc:
                print(f"WARN | failed removing obsolete shard {existing_shard}: {exc}", flush=True)

    normalized_series = []
    for s in series:
        if not isinstance(s, dict):
            continue
        sk = series_key(s)
        if not sk:
            continue
        s_copy = dict(s)
        s_copy["id"] = stable_item_id("ser", sk, s_copy.get("id") or "")
        s_genre = (s_copy.get("genre") or "").strip()
        s_cat = (s_copy.get("category") or "series").strip()
        if s_cat == "series" and "ანიმაც" in s_genre.lower() and "ანიმე" not in s_genre.lower():
            s_cat = "animations"
        if s_cat == "animations":
            s_genre = ensure_genre_tag(s_genre, "ანიმაცია")
        s_copy["category"] = s_cat
        s_copy["genre"] = s_genre
        s_raw_actors = s_copy.get("actors") or s_copy.get("cast") or []
        if isinstance(s_raw_actors, str):
            s_copy["actors"] = [a.strip() for a in s_raw_actors.split(",") if a.strip()]
        elif isinstance(s_raw_actors, list):
            s_copy["actors"] = [str(a).strip() for a in s_raw_actors if str(a).strip()]
        else:
            s_copy["actors"] = []
        s_copy["director"] = (s_copy.get("director") or "").strip()

        raw_seasons = s_copy.get("seasons") or {}
        clean_seasons = {}
        ep_cors_list = []
        if isinstance(raw_seasons, dict):
            for s_k, eps in raw_seasons.items():
                if not isinstance(eps, list):
                    continue
                valid_eps = []
                for idx_e, ep in enumerate(eps):
                    if not isinstance(ep, dict):
                        continue
                    ep_u = (ep.get("stream_url") or "").strip()
                    if not is_valid_https_url_syntax(ep_u):
                        continue
                    ep_c = bool(ep.get("cors", s_copy.get("cors", False)))
                    ep_cors_list.append(ep_c)
                    ep_num = int(ep.get("episode") or (idx_e + 1))
                    valid_eps.append({
                        "episode": ep_num,
                        "title": clean_episode_title(ep.get("title") or f"სერია {ep_num}", ep_num),
                        "stream_url": ep_u,
                        "cors": ep_c,
                    })
                if valid_eps:
                    clean_seasons[str(s_k)] = valid_eps
        if not clean_seasons:
            continue
        s_copy["seasons"] = _sort_seasons_dict(clean_seasons)
        s_copy["cors"] = bool(ep_cors_list and all(ep_cors_list))
        for g in s_genre.split(","):
            gt = g.strip()
            if gt:
                genre_set.add(gt)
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

    state["source_base"] = BASE_URL
    state["last_run_at"] = now_iso
    state["total_movies"] = len(valid_movies)
    state["total_series"] = len(normalized_series)
    _atomic_write_text(
        os.path.join(docs_dir, STATE_FILE),
        json.dumps(state, ensure_ascii=False, indent=2),
    )

    return len(valid_movies), len(chunks_meta)


def _sync_page_cursors(
    state: dict,
    movie_candidates,
    last_movie_page,
    movies_exhausted,
    anime_candidates,
    last_anime_page,
    anime_exhausted,
    update_movies: bool = True,
    update_anime: bool = True,
    movies_cursor_url: str = "",
    anim_candidates=None,
    last_anim_page: int = 1,
    anim_exhausted: bool = False,
    update_animations: bool = False,
):
    """Updates pagination cursors per category URL so genre runs never overwrite the main catalog cursor."""
    if not isinstance(state.get("page_cursors"), dict):
        state["page_cursors"] = {}

    if update_movies:
        if not movie_candidates:
            next_m = 1
        elif movies_exhausted:
            next_m = last_movie_page + 1
        else:
            next_m = last_movie_page

        if CUSTOM_MOVIES_URL and movies_cursor_url:
            state["page_cursors"][movies_cursor_url] = next_m
        else:
            state["next_page_movies"] = next_m
            if movies_cursor_url:
                state["page_cursors"][movies_cursor_url] = next_m

    if update_animations:
        if not anim_candidates:
            state["next_page_animations"] = 1
        elif anim_exhausted:
            state["next_page_animations"] = last_anim_page + 1
        else:
            state["next_page_animations"] = last_anim_page

    if update_anime:
        if not anime_candidates:
            state["next_page_anime"] = 1
        elif anime_exhausted:
            state["next_page_anime"] = last_anime_page + 1
        else:
            state["next_page_anime"] = last_anime_page

    state.pop("next_page", None)


async def main():
    """Runs catalog cleanup, hybrid parallel GEO-only scraping (with full multi-season series & auto-checkpointing), and saves outputs."""
    movies, series, state = load_existing_data(DOCS_DIR)

    start_page_movies = max(1, int(state.get("next_page_movies") or 1))
    start_page_animations = max(1, int(state.get("next_page_animations") or 1))
    start_page_anime = max(1, int(state.get("next_page_anime") or 1))
    start_page_series = max(1, int(state.get("next_page_series") or 1))
    known_urls = [
        u.strip()
        for u in (state.get("known_urls") or [])
        if isinstance(u, str) and u.strip()
    ]
    known_urls_set = set(known_urls)

    failed_urls = dict(state.get("failed_urls") or {})
    pending_series = [
        u.strip()
        for u in (state.get("pending_series") or [])
        if isinstance(u, str) and u.strip()
    ]
    pending_series_set = set(pending_series)
    series_checked_at = dict(state.get("series_checked_at") or {})

    def is_url_recently_failed(u: str) -> bool:
        ts = failed_urls.get((u or "").strip())
        if not isinstance(ts, (int, float)):
            return False
        return (time.time() - float(ts)) < (FAILED_URL_TTL_DAYS * 86400)

    def mark_url_failed(u: str):
        clean_u = (u or "").strip()
        if clean_u:
            failed_urls[clean_u] = int(time.time())

    def clear_url_failed(u: str):
        clean_u = (u or "").strip()
        if clean_u:
            failed_urls.pop(clean_u, None)

    def record_known_movie_url(u: str):
        clean_u = (u or "").strip()
        if clean_u:
            failed_urls.pop(clean_u, None)
            if clean_u not in known_urls_set:
                known_urls_set.add(clean_u)
                known_urls.append(clean_u)

    def queue_pending_series(u: str):
        clean_u = (u or "").strip()
        if clean_u and clean_u not in pending_series_set:
            pending_series_set.add(clean_u)
            pending_series.append(clean_u)

    def is_series_recently_checked(u: str) -> bool:
        last_ts = series_checked_at.get((u or "").strip())
        if not isinstance(last_ts, (int, float)):
            return False
        return (time.time() - float(last_ts)) < (SERIES_RECHECK_HOURS * 3600)

    def mark_series_checked(u: str):
        clean_u = (u or "").strip()
        if clean_u:
            series_checked_at[clean_u] = int(time.time())
            if clean_u in pending_series_set:
                pending_series_set.discard(clean_u)
                try:
                    pending_series.remove(clean_u)
                except ValueError:
                    pass

    new_movies_added = 0
    new_animations_added = 0
    new_anim_series_added = 0
    new_anime_added = 0
    new_series_added = 0
    series_upgraded = 0
    series_attempted = 0
    skipped_duplicates = 0
    no_stream_movies = 0
    no_stream_animations = 0
    no_stream_anime = 0
    purged_legacy = 0
    purged_series_eps = 0

    movies_url = MOVIES_CAT_URL
    animations_url = ANIMATIONS_CAT_URL
    anime_url = ANIME_CAT_URL
    scrape_movies = False
    scrape_animations = False
    scrape_anime = False
    movie_candidates = []
    anim_candidates = []
    anime_candidates = []
    last_movie_page_touched = start_page_movies
    movies_exhausted_all_candidates = False
    last_anim_page_touched = start_page_animations
    anim_exhausted_all_candidates = False
    last_anime_page_touched = start_page_anime
    anime_exhausted_all_candidates = False
    movies_phase_started = False
    anims_phase_started = False
    anime_phase_started = False

    timeout_cfg = aiohttp.ClientTimeout(total=12, connect=6)
    connector = aiohttp.TCPConnector(limit=max(24, HTTP_CONCURRENCY * 4), resolver=PublicDnsResolver())
    browser_sem = asyncio.Semaphore(BROWSER_CONCURRENCY)
    http_sem = asyncio.Semaphore(HTTP_CONCURRENCY)

    async with aiohttp.ClientSession(timeout=timeout_cfg, connector=connector) as session:
        movies, purged_legacy = await purge_legacy_decoy_movies(
            session, movies, state, PURGE_CHECK_BATCH
        )
        series, purged_series_eps = await purge_and_merge_series(
            session, series, state, SERIES_PURGE_BATCH
        )
        await backfill_missing_ratings(
            session, movies, series, state, RATING_BACKFILL_BATCH
        )
        seen_movies = {movie_key(m): idx for idx, m in enumerate(movies) if movie_key(m)}
        seen_series = {series_key(s): idx for idx, s in enumerate(series) if series_key(s)}
        new_movies_batch = []
        seen_new_movies = {}
        new_series_batch = []
        seen_new_series = {}

        def upsert_movie_item(item: dict) -> bool:
            """Inserts a new movie into new_movies_batch or updates an existing entry. Returns True if newly added."""
            nonlocal skipped_duplicates
            mk = movie_key(item)
            if not mk:
                return False
            if mk in seen_new_movies:
                b_idx = seen_new_movies[mk]
                old_b = new_movies_batch[b_idx]
                item["id"] = stable_item_id("mov", mk, old_b.get("id") or "")
                if not item.get("actors") and old_b.get("actors"):
                    item["actors"] = old_b["actors"]
                if not item.get("director") and old_b.get("director"):
                    item["director"] = old_b["director"]
                new_movies_batch[b_idx] = item
                skipped_duplicates += 1
                return False
            if mk in seen_movies:
                existing_idx = seen_movies[mk]
                old_item = movies[existing_idx]
                item["id"] = stable_item_id("mov", mk, old_item.get("id") or "")
                if not item.get("actors") and old_item.get("actors"):
                    item["actors"] = old_item["actors"]
                if not item.get("director") and old_item.get("director"):
                    item["director"] = old_item["director"]
                if not item.get("rating") and old_item.get("rating"):
                    item["rating"] = old_item["rating"]
                if old_item.get("added_at"):
                    item["added_at"] = old_item["added_at"]
                movies[existing_idx] = item
                skipped_duplicates += 1
                return False
            seen_new_movies[mk] = len(new_movies_batch)
            new_movies_batch.append(item)
            return True

        def upsert_series_item(item: dict) -> tuple:
            """Inserts a new series or upgrades an existing one with newly scraped seasons/episodes."""
            nonlocal skipped_duplicates
            sk = series_key(item)
            if not sk:
                return False, False
            if sk in seen_new_series:
                ns_idx = seen_new_series[sk]
                before_cnt = _series_episode_count(new_series_batch[ns_idx])
                new_series_batch[ns_idx] = merge_series_item(new_series_batch[ns_idx], item)
                after_cnt = _series_episode_count(new_series_batch[ns_idx])
                skipped_duplicates += 1
                return False, (after_cnt > before_cnt)
            if sk in seen_series:
                s_idx = seen_series[sk]
                before_cnt = _series_episode_count(series[s_idx])
                series[s_idx] = merge_series_item(series[s_idx], item)
                after_cnt = _series_episode_count(series[s_idx])
                if after_cnt > before_cnt:
                    return False, True
                skipped_duplicates += 1
                return False, False
            seen_new_series[sk] = len(new_series_batch)
            new_series_batch.append(item)
            return True, False

        def save_checkpoint(final: bool = False):
            """Persists current catalog progress & cursors safely so interrupts lose zero data."""
            all_m = new_movies_batch + movies
            all_s = new_series_batch + series
            state["known_urls"] = known_urls[-25000:]
            state["pending_series"] = pending_series[-1000:]
            state["decoy_filenames"] = sorted(_DECOY_FILENAMES)[-500:]
            cutoff = int(time.time()) - (7 * 86400)
            fail_cutoff = int(time.time()) - (FAILED_URL_TTL_DAYS * 86400)
            pruned_failed = sorted(
                ((k, int(v)) for k, v in failed_urls.items() if isinstance(v, (int, float)) and v >= fail_cutoff),
                key=lambda kv: kv[1],
            )[-5000:]
            state["failed_urls"] = dict(pruned_failed)
            state["series_checked_at"] = {
                k: v for k, v in series_checked_at.items() if isinstance(v, (int, float)) and v >= cutoff
            }
            if final:
                if new_movies_batch and int(state.get("purge_cursor") or 0) > 0:
                    shifted_cursor = int(state.get("purge_cursor") or 0) + len(new_movies_batch)
                    state["purge_cursor"] = shifted_cursor if shifted_cursor < len(all_m) else 0
                if new_series_batch and int(state.get("series_purge_cursor") or 0) > 0:
                    shifted_ser_cursor = int(state.get("series_purge_cursor") or 0) + len(new_series_batch)
                    state["series_purge_cursor"] = shifted_ser_cursor if shifted_ser_cursor < len(all_s) else 0
            _sync_page_cursors(
                state,
                movie_candidates,
                last_movie_page_touched,
                movies_exhausted_all_candidates,
                anime_candidates,
                last_anime_page_touched,
                anime_exhausted_all_candidates,
                update_movies=(scrape_movies and movies_phase_started),
                update_anime=(scrape_anime and anime_phase_started),
                movies_cursor_url=movies_url,
                anim_candidates=anim_candidates,
                last_anim_page=last_anim_page_touched,
                anim_exhausted=anim_exhausted_all_candidates,
                update_animations=(scrape_animations and anims_phase_started),
            )
            return write_shards_and_index(all_m, all_s, state, DOCS_DIR)

        def _build_existing_series_map() -> dict:
            out = {}
            for s_obj in series:
                sk_i = series_key(s_obj)
                if sk_i:
                    out[sk_i] = s_obj
            for s_obj in new_series_batch:
                sk_i = series_key(s_obj)
                if sk_i:
                    out[sk_i] = s_obj
            return out

        async def _guarded_scrape(context, link: str, item_category: str, allow_series: bool):
            ex_ser_map = _build_existing_series_map() if allow_series else None
            async with http_sem:
                return await scrape_post(
                    context,
                    session,
                    link,
                    MAX_EPISODES_PER_SEASON,
                    item_category=item_category,
                    force_movie=False,
                    allow_series=allow_series,
                    browser_sem=browser_sem,
                    existing_series_map=ex_ser_map,
                )

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(user_agent=HEADERS["User-Agent"])

            try:
                movies_url, animations_url, anime_url, series_cats = await discover_kinolab_categories(session, context)
                if CUSTOM_MOVIES_URL:
                    movies_url = CUSTOM_MOVIES_URL.rstrip("/") + "/"
                    start_page_movies = max(1, int((state.get("page_cursors") or {}).get(movies_url, 1)))
                print(
                    f"CATEGORIES | movies={movies_url} (start_p={start_page_movies}) | "
                    f"animations={animations_url} (start_p={start_page_animations}) | "
                    f"anime={anime_url} | series={list(series_cats.values())} (start_p={start_page_series}) | "
                    f"concurrency=http:{HTTP_CONCURRENCY}/pw:{BROWSER_CONCURRENCY}/ser:{SERIES_CONCURRENCY} | "
                    f"circuit_breaker={SERIES_MISS_CIRCUIT_BREAKER} | "
                    f"max_eps={'ALL' if MAX_EPISODES_PER_SEASON <= 0 else MAX_EPISODES_PER_SEASON}",
                    flush=True,
                )

                scrape_movies = MAX_NEW_MOVIES_PER_RUN > 0 and len(movies) < MAX_MOVIES
                scrape_animations = (
                    (not CUSTOM_MOVIES_URL)
                    and MAX_NEW_ANIMATIONS_PER_RUN > 0
                    and len(movies) < MAX_MOVIES
                )
                scrape_anime = MAX_NEW_ANIME_PER_RUN > 0 and len(movies) < MAX_MOVIES
                scrape_series = MAX_SERIES_PER_RUN > 0

                async def _empty_links():
                    return []

                series_cat_urls = list(series_cats.values()) if scrape_series else []
                cat_coros = [
                    get_paged_links_with_progress(session, movies_url, start_page_movies, MAX_PAGES_PER_CAT, context)
                    if scrape_movies
                    else _empty_links(),
                    get_paged_links_with_progress(
                        session, animations_url, start_page_animations, min(6, MAX_PAGES_PER_CAT), context
                    )
                    if scrape_animations
                    else _empty_links(),
                    get_paged_links_with_progress(session, anime_url, start_page_anime, MAX_PAGES_PER_CAT, context)
                    if scrape_anime
                    else _empty_links(),
                ] + [
                    get_paged_links_with_progress(session, s_cat_u, start_page_series, 2, context)
                    for s_cat_u in series_cat_urls
                ]
                cat_fetched = await asyncio.gather(*cat_coros, return_exceptions=True)
                movie_candidates = cat_fetched[0] if isinstance(cat_fetched[0], list) else []
                anim_candidates = cat_fetched[1] if isinstance(cat_fetched[1], list) else []
                anime_candidates = cat_fetched[2] if isinstance(cat_fetched[2], list) else []

                series_candidates = []
                if scrape_series:
                    for s_res in cat_fetched[3:]:
                        if isinstance(s_res, list) and s_res:
                            for _, href in s_res:
                                if href not in series_candidates:
                                    series_candidates.append(href)
                    if not series_candidates and start_page_series > 1:
                        start_page_series = 1
                        state["next_page_series"] = 1
                        retry_ser = await asyncio.gather(
                            *(get_paged_links_with_progress(session, s_cat_u, 1, 2, context) for s_cat_u in series_cat_urls),
                            return_exceptions=True,
                        )
                        for s_res in retry_ser:
                            if isinstance(s_res, list) and s_res:
                                for _, href in s_res:
                                    if href not in series_candidates:
                                        series_candidates.append(href)

                # --- Phase 1: ფილმები (fast parallel waves; series deferred to pending_series in 0.2s) ---
                if scrape_movies and movie_candidates:
                    movies_phase_started = True
                    movies_exhausted_all_candidates = True
                    since_ckpt = 0
                    idx_m = 0
                    while idx_m < len(movie_candidates):
                        if new_movies_added >= MAX_NEW_MOVIES_PER_RUN or (len(movies) + len(new_movies_batch)) >= MAX_MOVIES:
                            movies_exhausted_all_candidates = False
                            break
                        wave = []
                        while idx_m < len(movie_candidates) and len(wave) < HTTP_CONCURRENCY:
                            p_num, lnk = movie_candidates[idx_m]
                            idx_m += 1
                            last_movie_page_touched = p_num
                            if lnk in known_urls_set or is_url_recently_failed(lnk):
                                skipped_duplicates += 1
                                continue
                            wave.append((p_num, lnk))
                        if not wave:
                            continue
                        wave_results = await asyncio.gather(
                            *(_guarded_scrape(context, lnk, "movies", allow_series=False) for _, lnk in wave),
                            return_exceptions=True,
                        )
                        for (_, lnk), item in zip(wave, wave_results):
                            if isinstance(item, BaseException):
                                print(f"  [WAVE_ERR:movies] {lnk} -> {item}", flush=True)
                                no_stream_movies += 1
                                continue
                            if isinstance(item, dict) and item.get("_deferred_series"):
                                queue_pending_series(lnk)
                                continue
                            if not item:
                                no_stream_movies += 1
                                mark_url_failed(lnk)
                                continue
                            record_known_movie_url(lnk)
                            if upsert_movie_item(item):
                                new_movies_added += 1
                                since_ckpt += 1
                        if since_ckpt >= CHECKPOINT_EVERY:
                            save_checkpoint(final=False)
                            print(f"  [CHECKPOINT] movies=+{new_movies_added} saved to {DOCS_DIR}/", flush=True)
                            since_ckpt = 0
                    save_checkpoint(final=False)

                # --- Phase 2: ანიმაციები (fast parallel waves for animated movies; cap cartoon series) ---
                deferred_anim_series = []
                if scrape_animations and anim_candidates:
                    anims_phase_started = True
                    anim_exhausted_all_candidates = True
                    since_ckpt = 0
                    idx_a = 0
                    while idx_a < len(anim_candidates):
                        if new_animations_added >= MAX_NEW_ANIMATIONS_PER_RUN or (len(movies) + len(new_movies_batch)) >= MAX_MOVIES:
                            anim_exhausted_all_candidates = False
                            break
                        wave = []
                        while idx_a < len(anim_candidates) and len(wave) < HTTP_CONCURRENCY:
                            p_num, lnk = anim_candidates[idx_a]
                            idx_a += 1
                            last_anim_page_touched = p_num
                            if lnk in known_urls_set or is_url_recently_failed(lnk):
                                skipped_duplicates += 1
                                continue
                            wave.append((p_num, lnk))
                        if not wave:
                            continue
                        wave_results = await asyncio.gather(
                            *(_guarded_scrape(context, lnk, "animations", allow_series=False) for _, lnk in wave),
                            return_exceptions=True,
                        )
                        for (_, lnk), item in zip(wave, wave_results):
                            if isinstance(item, BaseException):
                                print(f"  [WAVE_ERR:animations] {lnk} -> {item}", flush=True)
                                no_stream_animations += 1
                                continue
                            if isinstance(item, dict) and item.get("_deferred_series"):
                                if lnk not in deferred_anim_series:
                                    deferred_anim_series.append(lnk)
                                continue
                            if not item:
                                no_stream_animations += 1
                                mark_url_failed(lnk)
                                continue
                            record_known_movie_url(lnk)
                            if upsert_movie_item(item):
                                new_animations_added += 1
                                since_ckpt += 1
                        if since_ckpt >= CHECKPOINT_EVERY:
                            save_checkpoint(final=False)
                            print(f"  [CHECKPOINT] animations=+{new_animations_added} saved to {DOCS_DIR}/", flush=True)
                            since_ckpt = 0

                    anim_ser_attempts = 0
                    for a_ser_link in deferred_anim_series:
                        if (
                            new_anim_series_added >= MAX_ANIMATION_SERIES_PER_RUN
                            or anim_ser_attempts >= max(2, MAX_ANIMATION_SERIES_PER_RUN * 3)
                        ):
                            break
                        if is_series_recently_checked(a_ser_link):
                            skipped_duplicates += 1
                            continue
                        anim_ser_attempts += 1
                        item = await _guarded_scrape(context, a_ser_link, "animations", allow_series=True)
                        mark_series_checked(a_ser_link)
                        if item and item.get("type") == "series":
                            item["category"] = "animations"
                            is_new_a, was_upg_a = upsert_series_item(item)
                            if is_new_a or was_upg_a:
                                new_anim_series_added += 1
                                new_animations_added += 1
                                save_checkpoint(final=False)
                    save_checkpoint(final=False)

                # --- Phase 3: ანიმეები (complete seasons & all episodes with Circuit Breaker) ---
                if scrape_anime and anime_candidates:
                    anime_phase_started = True
                    anime_exhausted_all_candidates = True
                    for page_num, link in anime_candidates:
                        if new_anime_added >= MAX_NEW_ANIME_PER_RUN or (len(movies) + len(new_movies_batch)) >= MAX_MOVIES:
                            anime_exhausted_all_candidates = False
                            break
                        last_anime_page_touched = page_num
                        if link in known_urls_set or is_series_recently_checked(link) or is_url_recently_failed(link):
                            skipped_duplicates += 1
                            continue
                        item = await _guarded_scrape(context, link, "anime", allow_series=True)
                        if not item or (isinstance(item, dict) and item.get("_deferred_series")):
                            no_stream_anime += 1
                            mark_series_checked(link)
                            continue
                        if item.get("type") == "series":
                            item["category"] = "anime"
                            mark_series_checked(link)
                            is_new_an, was_upg_an = upsert_series_item(item)
                            if is_new_an or was_upg_an:
                                new_anime_added += 1
                                save_checkpoint(final=False)
                            continue
                        record_known_movie_url(link)
                        if upsert_movie_item(item):
                            new_anime_added += 1
                    save_checkpoint(final=False)

                # --- Phase 4: სერიალები (parallel waves of SERIES_CONCURRENCY; complete seasons only) ---
                if scrape_series:
                    combined_series_links = []
                    for u in series_candidates + list(pending_series):
                        if u not in combined_series_links:
                            combined_series_links.append(u)
                    series_exhausted = True
                    idx_s = 0
                    while idx_s < len(combined_series_links):
                        rem_quota = MAX_SERIES_PER_RUN - (new_series_added + series_upgraded)
                        rem_attempts = MAX_SERIES_ATTEMPTS_PER_RUN - series_attempted
                        if rem_quota <= 0 or rem_attempts <= 0:
                            series_exhausted = False
                            break
                        wave_limit = min(SERIES_CONCURRENCY, rem_quota, rem_attempts)
                        ser_wave = []
                        while idx_s < len(combined_series_links) and len(ser_wave) < wave_limit:
                            lnk = combined_series_links[idx_s]
                            idx_s += 1
                            if is_series_recently_checked(lnk):
                                skipped_duplicates += 1
                                continue
                            ser_wave.append(lnk)
                        if not ser_wave:
                            continue
                        series_attempted += len(ser_wave)
                        ser_results = await asyncio.gather(
                            *(_guarded_scrape(context, lnk, "series", allow_series=True) for lnk in ser_wave),
                            return_exceptions=True,
                        )
                        wave_changed = False
                        for lnk, item in zip(ser_wave, ser_results):
                            mark_series_checked(lnk)
                            if isinstance(item, BaseException):
                                print(f"  [WAVE_ERR:series] {lnk} -> {item}", flush=True)
                                continue
                            if item and item.get("type") == "series":
                                clear_url_failed(lnk)
                                is_new_s, was_upg_s = upsert_series_item(item)
                                if is_new_s:
                                    new_series_added += 1
                                    wave_changed = True
                                elif was_upg_s:
                                    series_upgraded += 1
                                    wave_changed = True
                        if wave_changed:
                            save_checkpoint(final=False)
                    if series_candidates and (series_exhausted or all(is_series_recently_checked(u) for u in series_candidates)):
                        state["next_page_series"] = start_page_series + 2
                    elif not series_candidates:
                        state["next_page_series"] = 1
            except (KeyboardInterrupt, asyncio.CancelledError):
                print("\n[INTERRUPT] Graceful stop requested — saving all collected items to {DOCS_DIR}/...", flush=True)
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass

    total_movies, total_shards = save_checkpoint(final=True)
    active_m_next_p = (
        (state.get("page_cursors") or {}).get(movies_url, state.get("next_page_movies", 1))
        if CUSTOM_MOVIES_URL
        else state.get("next_page_movies", 1)
    )
    print(
        f"SUMMARY | Source={BASE_URL} (GEO+HTTPS+HYBRID_PARALLEL) | Purged decoys: -{purged_legacy} (series_eps=-{purged_series_eps}, purge_cursor={state['purge_cursor']}, ser_cursor={state['series_purge_cursor']}) | "
        f"New movies ({movies_url}): +{new_movies_added} (no_stream={no_stream_movies}, next_p={active_m_next_p}) | "
        f"New animations ({animations_url}): +{new_animations_added} (anim_series=+{new_anim_series_added}, no_stream={no_stream_animations}, next_p={state['next_page_animations']}) | "
        f"New anime ({anime_url}): +{new_anime_added} (no_stream={no_stream_anime}, next_p={state['next_page_anime']}) | "
        f"Series: +{new_series_added} new, +{series_upgraded} upgraded (attempted={series_attempted}, next_p={state.get('next_page_series', 1)}, pending_queue={len(pending_series)}) | Skipped duplicates: {skipped_duplicates} | "
        f"Total items in shards: {total_movies} | Total shards: {total_shards}",
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())