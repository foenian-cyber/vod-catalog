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
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

BASE_URL = "https://kinolab.cc"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7",
}

# Player runs with Referrer-Policy: no-referrer and Origin: https://msx.ottgeo.net
PLAYER_STREAM_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Origin": "https://msx.ottgeo.net",
}
PLAYER_REFERER_FALLBACK_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Referer": f"{BASE_URL}/",
    "Origin": BASE_URL,
}

# Primary category URLs (auto-refined from homepage navigation when available)
MOVIES_CAT_URL = f"{BASE_URL}/filmebi/"
ANIME_CAT_URL = f"{BASE_URL}/anime/"

SERIES_CATEGORIES = {
    "სერიალები": f"{BASE_URL}/serialebi/",
    "თურქული სერიალები": f"{BASE_URL}/turquli-serialebi/",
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
MAX_SERIES_ATTEMPTS_PER_RUN = int(
    os.environ.get("MAX_SERIES_ATTEMPTS_PER_RUN", str(max(12, MAX_SERIES_PER_RUN * 2)))
)
MAX_EPISODES_PER_SEASON = int(os.environ.get("MAX_EPISODES_PER_SEASON", "20"))
MIN_DURATION_SEC = int(os.environ.get("MIN_DURATION_SEC", "120"))
PURGE_CHECK_BATCH = int(os.environ.get("PURGE_CHECK_BATCH", "40"))
SERIES_PURGE_BATCH = int(os.environ.get("SERIES_PURGE_BATCH", "12"))
MAX_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MB cap to prevent memory exhaustion
PUBLIC_DNS_SERVERS = ("1.1.1.1", "8.8.8.8")
_DNS_HOST_CACHE = {}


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
    header = txid + struct.pack("!HHHH", 0x0100, 1, 0, 0, 0)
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
    if host in _DNS_HOST_CACHE:
        return list(_DNS_HOST_CACHE[host])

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
        _DNS_HOST_CACHE[host] = list(resolved)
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
    if host in _DNS_HOST_CACHE:
        return len(_DNS_HOST_CACHE[host]) > 0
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


def is_valid_http_url(u: str) -> bool:
    if not is_valid_http_url_syntax(u):
        return False
    parsed = urlparse(u.strip())
    return is_safe_public_host(parsed.hostname)


async def is_valid_http_url_async(u: str) -> bool:
    """Async URL validation with non-blocking DNS check."""
    if not is_valid_http_url_syntax(u):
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
    """Fast non-blocking stream URL check (DNS resolution happens asynchronously during fetch)."""
    if not is_valid_http_url_syntax(u) or not is_tv_direct_compatible_host(u):
        return False
    low = u.lower()
    if any(
        bad in low
        for bad in (
            "preroll",
            "asvlashow",
            "asvla",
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
        )
    ):
        return False
    return (".m3u8" in low) or (".mp4" in low)


def is_cors_allowed_for_player(headers) -> bool:
    """Checks if Access-Control-Allow-Origin permits cross-origin playback on HLS.js."""
    acao = (headers.get("Access-Control-Allow-Origin") or "").strip().lower()
    if not acao:
        return False
    return acao == "*" or "msx.ottgeo.net" in acao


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
    session: aiohttp.ClientSession, url: str, headers: dict, max_bytes: int = MAX_MANIFEST_BYTES
):
    if not await is_valid_http_url_async(url):
        return 0, "", False
    try:
        async with session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status != 200:
                return resp.status, "", False
            if not await is_valid_http_url_async(str(resp.url)):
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
    Validates streams using the player's request profile (no Referer, Origin: https://msx.ottgeo.net)
    with Referer fallback for kinolab.cc HLS origins and Range GET check for JWPlatform MP4 redirects.
    Returns (verdict, reason) where verdict is 'valid' | 'decoy' | 'unknown'.
    """
    if not is_valid_stream_url(stream_url):
        return "decoy", "invalid_url_or_host"
    if not await is_valid_http_url_async(stream_url):
        return "unknown", "dns_unresolved"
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
                    if not await is_valid_http_url_async(final_u) or not is_tv_direct_compatible_host(final_u):
                        return "decoy", "redirect_blocked"
                    # Check Content-Range total size (e.g. "bytes 0-1023/123456789") or Content-Length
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
                        return "decoy", f"mp4_too_small:{total_bytes}"
                    cors_tag = "cors_ok" if is_cors_allowed_for_player(resp.headers) else "no_cors"
                    return "valid", f"mp4_ok:{cors_tag}"
                if resp.status in (401, 403, 404, 410):
                    return "decoy", f"http_{resp.status}"
                return "unknown", f"http_{resp.status}"
        except (aiohttp.ClientSSLError, ssl.SSLError):
            return "decoy", "ssl_error"
        except Exception:
            return "unknown", "net_error"

    status, body, cors_ok = await fetch_capped_text_with_cors(
        session, stream_url, PLAYER_STREAM_HEADERS, MAX_MANIFEST_BYTES
    )
    if status in (401, 403) and not body:
        fb_status, fb_body, fb_cors = await fetch_capped_text_with_cors(
            session, stream_url, PLAYER_REFERER_FALLBACK_HEADERS, MAX_MANIFEST_BYTES
        )
        if fb_status == 200 and "#EXTM3U" in fb_body:
            if "peach" in fb_body.lower() or "big_buck_bunny" in fb_body.lower():
                return "decoy", "sample_decoy"
            fb_cors_tag = "cors_ok" if fb_cors else "no_cors"
            if "#EXT-X-STREAM-INF" in fb_body:
                fb_variants = [
                    ln.strip()
                    for ln in fb_body.splitlines()
                    if ln.strip() and not ln.strip().startswith("#")
                ]
                if fb_variants:
                    fb_sub_url = urljoin(stream_url, fb_variants[0])
                    _, fb_sub_body, fb_sub_cors = await fetch_capped_text_with_cors(
                        session, fb_sub_url, PLAYER_REFERER_FALLBACK_HEADERS, MAX_MANIFEST_BYTES
                    )
                    if "#EXTM3U" in fb_sub_body:
                        dur = parse_m3u8_duration_seconds(fb_sub_body)
                        sub_tag = "cors_ok" if (fb_cors and fb_sub_cors) else "no_cors"
                        if dur >= min_seconds:
                            return "valid", f"kinolab_ref_variant_ok:{int(dur)}s:{sub_tag}"
                        return "decoy", f"short_dur:{int(dur)}s"
                return "decoy", f"empty_ref_variants:{fb_cors_tag}"
            dur = parse_m3u8_duration_seconds(fb_body)
            if dur >= min_seconds:
                return "valid", f"kinolab_ref_media_ok:{int(dur)}s:{fb_cors_tag}"
            return "decoy", f"short_dur:{int(dur)}s"
    if status in (-1, 401, 403, 404, 410):
        return "decoy", f"manifest_ssl_or_http_{status}"
    if status != 200:
        return "unknown", f"manifest_http_{status}"
    if "#EXTM3U" not in body:
        return "decoy", "not_m3u8"
    if "peach" in body.lower() or "big_buck_bunny" in body.lower():
        return "decoy", "sample_decoy"

    cors_tag = "cors_ok" if cors_ok else "no_cors"

    if "#EXT-X-STREAM-INF" in body:
        variants = [
            ln.strip()
            for ln in body.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        if not variants:
            return "decoy", "empty_variants"
        sub_url = urljoin(stream_url, variants[0])
        sub_status, sub_body, sub_cors_ok = await fetch_capped_text_with_cors(
            session, sub_url, PLAYER_STREAM_HEADERS, MAX_MANIFEST_BYTES
        )
        if sub_status in (-1, 401, 403, 404, 410):
            return "decoy", f"variant_ssl_or_http_{sub_status}"
        if sub_status != 200:
            return "unknown", f"variant_http_{sub_status}"
        if "#EXTM3U" not in sub_body:
            return "decoy", "variant_not_m3u8"
        if "peach" in sub_body.lower() or "big_buck_bunny" in sub_body.lower():
            return "decoy", "variant_sample_decoy"
        dur = parse_m3u8_duration_seconds(sub_body)
        sub_cors_tag = "cors_ok" if (cors_ok and sub_cors_ok) else "no_cors"
        if dur >= min_seconds:
            return "valid", f"variant_ok:{int(dur)}s:{sub_cors_tag}"
        return "decoy", f"short_dur:{int(dur)}s"

    dur = parse_m3u8_duration_seconds(body)
    if dur >= min_seconds:
        return "valid", f"media_ok:{int(dur)}s:{cors_tag}"
    return "decoy", f"short_dur:{int(dur)}s"


async def is_real_full_stream(
    session: aiohttp.ClientSession, stream_url: str, min_seconds: int = MIN_DURATION_SEC
) -> bool:
    """Returns True only when inspect_stream_verdict confirms a valid stream."""
    verdict, _ = await inspect_stream_verdict(session, stream_url, min_seconds)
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
    hay = f"{title or ''} {description or ''}".lower()
    rules = [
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


def parse_metadata(html: str, page_url: str, default_category: str = "movies") -> dict:
    """Extracts title, rating, year from metadata blocks, genres, description, poster, and type."""
    soup = BeautifulSoup(html, "html.parser")

    h1 = soup.select_one("h1")
    title_ka = h1.get_text(strip=True) if h1 else ""
    if not title_ka:
        og_t = soup.select_one('meta[property="og:title"]')
        title_ka = (og_t.get("content") or "").strip() if og_t else ""
    title_ka = re.sub(r"\s*[-|–]\s*kinolab\.cc.*$", "", title_ka, flags=re.IGNORECASE).strip()

    title_en = ""
    en_el = soup.select_one(
        ".orig-title, .eng-title, .movie-orig, .f-orig, [itemprop='alternativeHeadline']"
    )
    if en_el:
        title_en = en_el.get_text(strip=True)

    rating = ""
    rating_el = soup.select_one(
        '[itemprop="ratingValue"], .imdb-rating, .imdb, .rating-val, .rate-value, .f-rate'
    )
    if rating_el:
        rm = re.search(r"\b(\d+(?:\.\d+)?)\b", rating_el.get_text(" ", strip=True))
        if rm:
            r_val = float(rm.group(1))
            if 0.0 < r_val <= 10.0:
                rating = f"{r_val:.1f}"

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

    genres = []
    for a in soup.select(
        'a[href*="/xfsearch/genre/"], a[href*="/genre/"], a[href*="/janri/"], .genres a, .f-genre a'
    ):
        g = a.get_text(strip=True)
        if g and g not in genres and len(g) < 32:
            genres.append(g)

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

    raw_img = ""
    og_img = soup.select_one('meta[property="og:image"]')
    if og_img:
        raw_img = (og_img.get("content") or "").strip()
    if not raw_img:
        p_img = soup.select_one(".poster img, .movie-poster img, .f-poster img, img[data-src]")
        if p_img:
            raw_img = (p_img.get("data-src") or p_img.get("src") or "").strip()
    poster = clean_poster_url(soup, raw_img)

    # Scope quality and episode markers strictly to the main post container (avoid sidebars/comments)
    main_box = (
        soup.select_one(
            "article, .full-story, .movie-full, .f-main, .dle-content, main, #dle-content"
        )
        or soup
    )
    main_text = main_box.get_text(" ", strip=True)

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
        or has_episode_markers
    )

    return {
        "type": "series" if is_series else "movie",
        "title_ka": title_ka,
        "title_en": title_en,
        "year": year,
        "rating": rating,
        "genre": ", ".join(genres),
        "description": cap_description(desc, 320),
        "poster": poster,
        "quality": quality,
    }


async def discover_kinolab_categories(session: aiohttp.ClientSession, context=None):
    """Discovers live category URLs from kinolab.cc homepage with Playwright fallback."""
    movies_url = MOVIES_CAT_URL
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
        return movies_url, anime_url, series_map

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
            len(path_segments) != 1
            or re.search(r"\.html$", path)
            or path_segments[0].lower() in ("page", "user", "xfsearch", "engine")
        ):
            continue
        clean_cat = f"{parsed.scheme}://{parsed.netloc}/{path_segments[0]}/"
        low_path = path.lower()
        label = a.get_text(" ", strip=True)
        low_lbl = label.lower()
        combined = f"{low_lbl} {low_path}"
        has_series_word = ("serial" in combined) or ("სერიალ" in combined)
        has_turk_word = ("turq" in combined) or ("turk" in combined) or ("თურქ" in combined)

        if ("anime" in low_path or "ანიმე" in low_lbl) and anime_url == ANIME_CAT_URL:
            anime_url = clean_cat
        elif has_turk_word and has_series_word:
            discovered_series["თურქული სერიალები"] = clean_cat
        elif has_series_word and not has_turk_word:
            discovered_series["სერიალები"] = clean_cat
        elif ("film" in low_path or "movie" in low_path or "ფილმ" in low_lbl) and movies_url == MOVIES_CAT_URL:
            movies_url = clean_cat

    if discovered_series:
        series_map = discovered_series
    return movies_url, anime_url, series_map


def _is_kinolab_post_href(href: str) -> bool:
    """Matches kinolab.cc movie/series detail URLs (supports both DLE .html and clean slug paths)."""
    if not href:
        return False
    parsed = urlparse(href)
    base_host = (urlparse(BASE_URL).hostname or "").lower()
    if (parsed.hostname or "").lower() != base_host:
        return False
    path = parsed.path or ""
    if not path or path == "/" or "/page/" in path or "/xfsearch/" in path or "/user/" in path:
        return False
    if re.search(r"/\d+-[^/]+(?:\.html|/?)$", path):
        return True
    if re.search(r"^/(?:movie|film|serial|anime)/[^/]+(?:\.html|/?)$", path, re.IGNORECASE):
        return True
    return False


async def get_paged_links_with_progress(
    session: aiohttp.ClientSession, cat_url: str, start_page: int, max_pages: int, context=None
):
    """Collects post URLs across paginated category pages with status logging and Playwright fallback."""
    results = []
    seen = set()
    base_clean = cat_url.rstrip("/")
    for offset in range(max_pages):
        page_num = start_page + offset
        page_url = f"{base_clean}/" if page_num == 1 else f"{base_clean}/page/{page_num}/"
        status, html, _ = await fetch_capped_text_with_cors(
            session, page_url, HEADERS, MAX_MANIFEST_BYTES
        )
        print(f"DIAG | cat_page url={page_url} status={status} len={len(html)}", flush=True)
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
        if page_found == 0:
            break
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


def load_existing_data(docs_dir: str = "docs"):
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
        except Exception:
            pass

    state_path = os.path.join(docs_dir, "movies_state.json")
    state = {
        "source_base": BASE_URL,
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
                if loaded.get("source_base") != BASE_URL:
                    # Reset pagination cursors cleanly when switching to kinolab.cc
                    loaded["next_page_movies"] = 1
                    loaded["next_page_anime"] = 1
                    loaded["source_base"] = BASE_URL
                elif "next_page_movies" not in loaded and "next_page" in loaded:
                    loaded["next_page_movies"] = int(loaded.get("next_page") or 1)
                state.update(loaded)
        except Exception:
            pass

    if not isinstance(state.get("known_urls"), list):
        state["known_urls"] = []

    return list(movies_by_key.values()), list(series_by_key.values()), state


async def purge_legacy_decoy_movies(
    session: aiohttp.ClientSession, movies: list, state: dict, batch_size: int = PURGE_CHECK_BATCH
):
    """Checks a cursor-bounded batch of movies and removes streams confirmed as 'decoy'."""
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
            verdict, _ = await inspect_stream_verdict(session, u, MIN_DURATION_SEC)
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


async def purge_and_merge_series(
    session: aiohttp.ClientSession, series_list: list, state: dict, batch_size: int = SERIES_PURGE_BATCH
):
    """Checks a cursor-bounded batch of series episodes and drops decoy episodes."""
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
                    verdict, _ = await inspect_stream_verdict(session, u, MIN_DURATION_SEC)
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
    merged["seasons"] = existing_seasons
    if incoming_ser.get("poster"):
        merged["poster"] = incoming_ser["poster"]
    if incoming_ser.get("description"):
        merged["description"] = incoming_ser["description"]
    if incoming_ser.get("rating"):
        merged["rating"] = incoming_ser["rating"]
    if incoming_ser.get("category") and not merged.get("category"):
        merged["category"] = incoming_ser["category"]
    return merged


def parse_episode_php_json(body_text: str) -> list:
    """Extracts and prioritizes playable stream URLs from player JSON payloads."""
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
    """Finds candidate M3U8/MP4 stream URLs inside HTML, scripts, or JSON responses."""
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


async def pick_best_movie_stream(session: aiohttp.ClientSession, streams: list) -> tuple:
    """Scores and validates candidate streams, returning (best_url, diagnostic_reasons)."""
    if not streams:
        return "", ["empty_streams"]

    def score(u: str) -> int:
        low = u.lower()
        s = 0
        if "content.jwplatform.com/videos/" in low:
            s += 90
        elif "sorgfilmebi" in low or "kaifilmebi" in low or "kinolab" in low or "cdn" in low:
            s += 65
        if "playlist.m3u8" in low or "master.m3u8" in low or "output.m3u8" in low:
            s += 30
        elif ".m3u8" in low:
            s += 20
        elif ".mp4" in low:
            s += 15
        if "video.m3u8" in low:
            s -= 5
        return s

    filtered_streams = [u for u in dict.fromkeys(streams) if is_tv_direct_compatible_host(u)]
    ordered = sorted(
        enumerate(filtered_streams),
        key=lambda idx_u: (score(idx_u[1]), -idx_u[0]),
        reverse=True,
    )
    reasons = []
    for _, cand in ordered:
        verdict, reason = await inspect_stream_verdict(session, cand, MIN_DURATION_SEC)
        reasons.append(f"{cand.split('/')[2] if '://' in cand else cand}:{verdict}({reason})")
        if verdict == "valid":
            return cand, reasons
    return "", reasons


async def scrape_post(
    context,
    session: aiohttp.ClientSession,
    post_url: str,
    max_episodes_per_season: int = 20,
    item_category: str = "movies",
    force_movie: bool = False,
):
    """Scrapes a single movie, anime, or series post page on kinolab.cc and validates streams."""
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
            or "asvlashow" in url
            or "as-cashout" in url
            or "pi-catfish" in url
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
        if any(
            ep in r_url
            for ep in ("episode.php", "jwp-fields", "/api/", "player", "playlist", "ajax", "embed")
        ):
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
        await page.goto(post_url, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(1.2)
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
                        '.tabs-box button',
                        '.tabs-box li',
                        '[data-player]',
                        '[data-src]',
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
            iframe_srcs = [f.url for f in page.frames if f != page.main_frame and f.url][:2]
            print(
                f"  [NO_STREAM:{item_category}] {post_url} | title='{meta['title_ka']}' | "
                f"iframes={iframe_srcs} notes={debug_notes}",
                flush=True,
            )
            return None

        if meta["type"] == "movie":
            stream_u, cand_reasons = await pick_best_movie_stream(session, captured_streams)
            if not stream_u or not (meta["title_ka"] or meta["title_en"]):
                print(
                    f"  [REJECT:{item_category}] {meta['title_ka']} | reasons={cand_reasons}",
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
                "rating": meta["rating"],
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
                            first_u, _ = await pick_best_movie_stream(session, captured_streams)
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
                                cand_u, _ = await pick_best_movie_stream(session, new_slice)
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
            # Try opening the kinolab.cc "ეპიზოდები" drawer/menu and waiting for async DOM render
            try:
                toggled = await page.evaluate(r"""() => {
                    const btns = Array.from(document.querySelectorAll('button, a, div, span'));
                    const epToggle = btns.find(el => el.textContent && el.textContent.trim().includes('ეპიზოდები'));
                    if (epToggle) {
                        epToggle.click();
                        return true;
                    }
                    return false;
                }""")
                if toggled:
                    await asyncio.sleep(0.6)

                ep_labels = await page.evaluate(r"""() => {
                    const scopedRoot =
                        document.querySelector('.jw-playlist, .episodes-list, .episode-list, .player-episodes, .seasons-box, .f-player, #player') ||
                        document;
                    const primaryNodes = Array.from(
                        scopedRoot.querySelectorAll('[data-episode], .episode-item, .ep-item, .playlist-item, .jw-playlist-item')
                    );
                    const nodes = primaryNodes.length > 0
                        ? primaryNodes
                        : (scopedRoot !== document ? Array.from(scopedRoot.querySelectorAll('li, button')) : []);
                    return nodes
                        .map(n => (n.textContent || '').trim())
                        .filter(t => t && t.length <= 48 && (/სერია|episode|\b\d+\b/i.test(t)))
                        .slice(0, 40);
                }""")
                seen_ep_labels = []
                for lbl in (ep_labels or []):
                    if lbl not in seen_ep_labels:
                        seen_ep_labels.append(lbl)
                ep_list = []
                for idx, ep_lbl in enumerate(seen_ep_labels[:max_episodes_per_season]):
                    if idx == 0:
                        first_u, _ = await pick_best_movie_stream(session, captured_streams)
                        if first_u:
                            ep_list.append({
                                "episode": 1,
                                "title": ep_lbl,
                                "stream_url": first_u,
                            })
                        continue
                    prev_len = len(captured_streams)
                    clicked = await page.evaluate(f"""() => {{
                        const scopedRoot =
                            document.querySelector('.jw-playlist, .episodes-list, .episode-list, .player-episodes, .seasons-box, .f-player, #player') ||
                            document;
                        const epNodes = Array.from(
                            scopedRoot.querySelectorAll('[data-episode], .episode-item, .ep-item, .playlist-item, .jw-playlist-item, li, button')
                        );
                        const target = epNodes.find(n => (n.textContent || '').trim() === {json.dumps(ep_lbl)});
                        if (target) {{ target.click(); return true; }}
                        return false;
                    }}""")
                    if clicked:
                        for _ in range(10):
                            if len(captured_streams) > prev_len:
                                break
                            await asyncio.sleep(0.35)
                        if len(captured_streams) > prev_len:
                            new_slice = captured_streams[prev_len:]
                            cand_u, _ = await pick_best_movie_stream(session, new_slice)
                            if cand_u:
                                ep_list.append({
                                    "episode": idx + 1,
                                    "title": ep_lbl,
                                    "stream_url": cand_u,
                                })
                if ep_list:
                    seasons_out["1"] = ep_list
            except Exception:
                pass

        if not seasons_out:
            valid_first, _ = await pick_best_movie_stream(session, captured_streams)
            if valid_first:
                seasons_out["1"] = [{"episode": 1, "title": "სერია 1", "stream_url": valid_first}]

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
            "rating": meta["rating"],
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
    """Atomically writes movie shards, movies_index.json, catalog.json, and movies_state.json."""
    os.makedirs(docs_dir, exist_ok=True)

    valid_movies = []
    for m in movies[:MAX_MOVIES]:
        t_ka = (m.get("title_ka") or m.get("title_en") or "").strip()
        t_en = (m.get("title_en") or "").strip()
        s_u = (m.get("stream_url") or "").strip()
        # Syntax-only URL check here so transient runner DNS outages never wipe existing valid movies
        if not is_valid_http_url_syntax(s_u) or not (t_ka or t_en):
            continue
        mk = f"{t_ka.lower()}|{str(m.get('year') or '').strip()}"
        row = {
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
        }
        if m.get("rating"):
            row["rating"] = str(m.get("rating")).strip()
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

    state["source_base"] = BASE_URL
    state["last_run_at"] = now_iso
    state["total_movies"] = len(valid_movies)
    state["total_series"] = len(normalized_series)
    _atomic_write_text(
        os.path.join(docs_dir, "movies_state.json"),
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
):
    """Updates pagination cursors based on whether candidates were exhausted or capped."""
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
    """Runs catalog cleanup, incremental scraping from kinolab.cc, and saves outputs."""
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
    series_attempted = 0
    skipped_duplicates = 0
    no_stream_movies = 0
    no_stream_anime = 0
    purged_legacy = 0
    purged_series_eps = 0

    timeout_cfg = aiohttp.ClientTimeout(total=12, connect=6)
    connector = aiohttp.TCPConnector(limit=16, resolver=PublicDnsResolver())

    async with aiohttp.ClientSession(timeout=timeout_cfg, connector=connector) as session:
        movies, purged_legacy = await purge_legacy_decoy_movies(
            session, movies, state, PURGE_CHECK_BATCH
        )
        series, purged_series_eps = await purge_and_merge_series(
            session, series, state, SERIES_PURGE_BATCH
        )
        seen_movies = {movie_key(m): idx for idx, m in enumerate(movies) if movie_key(m)}
        seen_series = {series_key(s): idx for idx, s in enumerate(series) if series_key(s)}

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(user_agent=HEADERS["User-Agent"])

            movies_url, anime_url, series_cats = await discover_kinolab_categories(session, context)
            print(
                f"CATEGORIES | movies={movies_url} | anime={anime_url} | series={list(series_cats.values())}",
                flush=True,
            )

            movie_candidates = await get_paged_links_with_progress(
                session, movies_url, start_page_movies, MAX_PAGES_PER_CAT, context
            )
            anime_candidates = await get_paged_links_with_progress(
                session, anime_url, start_page_anime, MAX_PAGES_PER_CAT, context
            )

            series_candidates = []
            for _, cat_url in series_cats.items():
                s_links = await get_paged_links_with_progress(session, cat_url, 1, 2, context)
                series_candidates.extend([href for _, href in s_links])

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
                if link in known_urls_set:
                    skipped_duplicates += 1
                    continue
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
        f"SUMMARY | Source={BASE_URL} | Purged legacy decoys: -{purged_legacy} (series_eps=-{purged_series_eps}, purge_cursor={state['purge_cursor']}, ser_cursor={state['series_purge_cursor']}) | "
        f"New movies (ფილმები): +{new_movies_added} (no_stream={no_stream_movies}, next_p={state['next_page_movies']}) | "
        f"New anime (ანიმეები): +{new_anime_added} (no_stream={no_stream_anime}, next_p={state['next_page_anime']}) | "
        f"New series: +{new_series_added} (attempted={series_attempted}) | Skipped duplicates: {skipped_duplicates} | "
        f"Total items in shards: {total_movies} | Total shards: {total_shards}",
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())