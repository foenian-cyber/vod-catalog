#!/usr/bin/env python3
"""
OTTGEO VOD Source Probe & Profile Generator (stdlib only).

Checks candidate VOD sites and HLS streams before adding them to profiles/:
  1. Site mode (--site <url>): HTTP status, Cloudflare/CAPTCHA detection,
     category/pagination/post-link hints, iframe/player hosts, optional
     disabled profile template generation (--write-profile).
  2. Stream mode (--stream <m3u8_url>): tests BOTH .m3u8 playlist and first
     .ts/.m4s segment from Origin https://msx.ottgeo.net with no Referer and
     Range: bytes=0-1023, checks CORS headers, TS sync byte (0x47), and
     detects expiring-token query/path patterns.

Never attempts to bypass CAPTCHA or anti-bot challenges.
"""

import argparse
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ORIGIN = os.environ.get("PLAYER_ORIGIN", "https://msx.ottgeo.net").strip().rstrip("/")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_M3U8_BYTES = 512 * 1024
MAX_SEG_BYTES = 2048
REQ_TIMEOUT = 15

EXPIRING_PARAM_RE = re.compile(
    r"^(?:exp|expire|expires|expiration|validuntil|valid_until|deadline|"
    r"token|sig|signature|md5|hmac|hash|auth|auth_key|key|e|t|s|hdnts)$",
    re.I,
)
CHALLENGE_TOKENS = (
    "cf-turnstile",
    "just a moment",
    "challenge-platform",
    "attention required",
    "verify you are human",
    "hcaptcha",
    "g-recaptcha",
)
CATEGORY_HINT_RE = re.compile(
    r"/(?:films?|movies?|serials?|serialebi|multfilmy|animatsia|animations?|anime(?:ebi)?|turquli-serialebi)/?$",
    re.I,
)
POST_HINT_RE = re.compile(r"/\d+-[^/?#]+\.html$|/(?:movie|film|serial|anime)/[^/?#]+\.html?$", re.I)
IFRAME_SRC_RE = re.compile(r'<iframe[^>]+src=["\']([^"\']+)["\']', re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
HREF_RE = re.compile(r'href=["\']([^"\'#]+)["\']', re.I)
STREAM_URL_RE = re.compile(r'https?://[^\s"\'<>\\]+\.m3u8(?:\?[^\s"\'<>\\]*)?', re.I)


def validate_public_http_url(url: str) -> urllib.parse.ParseResult:
    """Rejects non-HTTP(S) schemes and localhost/private/link-local/reserved hosts (SSRF guard)."""
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Missing hostname in URL")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError(f"Blocked internal host: {host}")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError(f"Blocked non-public IP: {host}")
    except ValueError as exc:
        if "Blocked non-public IP" in str(exc):
            raise
        # Hostname — resolve and verify all returned IPs are public
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror as gerr:
            raise ValueError(f"DNS lookup failed for {host}: {gerr}") from gerr
        for info in infos:
            addr = info[4][0]
            ip = ipaddress.ip_address(addr)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise ValueError(f"Blocked host {host} resolving to non-public IP {addr}")
    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url: str, headers: dict, max_bytes: int, timeout: int = REQ_TIMEOUT):
    validate_public_http_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(max_bytes)
            return resp.status, dict(resp.headers.items()), resp.geturl(), body
    except urllib.error.HTTPError as err:
        body = err.read(max_bytes) if err.fp else b""
        return err.code, dict(err.headers.items()) if err.headers else {}, err.geturl() or url, body


def _header_ci(headers: dict, name: str) -> str:
    low = name.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return str(v)
    return ""


def _cors_allows(headers: dict, origin: str) -> bool:
    acao = _header_ci(headers, "Access-Control-Allow-Origin").strip().lower()
    return acao == "*" or acao == origin.lower()


def detect_expiring_patterns(url: str) -> list:
    """Heuristically flags signed/expiring URL parameters and Unix timestamps."""
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    findings = []
    now = int(time.time())
    for k, vals in qs.items():
        if EXPIRING_PARAM_RE.match(k):
            findings.append(f"param:{k}")
        for v in vals:
            if v.isdigit() and len(v) == 10:
                ts = int(v)
                if now - 86400 * 7 <= ts <= now + 86400 * 30:
                    findings.append(f"unix_ts:{k}={ts}")
    for m in re.finditer(r"/(1[7-9]\d{8})/", parsed.path):
        ts = int(m.group(1))
        if now - 86400 * 7 <= ts <= now + 86400 * 30:
            findings.append(f"path_ts:{ts}")
    return list(dict.fromkeys(findings))


def _first_media_uri(m3u8_text: str, base_url: str):
    """Returns (kind, absolute_url) where kind is 'variant' or 'segment'."""
    lines = [ln.strip() for ln in m3u8_text.splitlines() if ln.strip()]
    is_master = any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines)
    if is_master:
        for i, ln in enumerate(lines):
            if ln.startswith("#EXT-X-STREAM-INF"):
                for j in range(i + 1, len(lines)):
                    if not lines[j].startswith("#"):
                        return "variant", urllib.parse.urljoin(base_url, lines[j])
    for ln in lines:
        if not ln.startswith("#"):
            return "segment", urllib.parse.urljoin(base_url, ln)
    return None, None


def probe_stream(m3u8_url: str, origin: str = DEFAULT_ORIGIN, referer: str = "") -> dict:
    """Tests both .m3u8 playlist and first segment with no-referrer + Range: bytes=0-1023.
    If `referer` is supplied and the no-referrer segment fails, retries the segment with
    that Referer to detect Referer-locked (Android APK only) streams."""
    referer = (referer or "").strip()
    if referer:
        validate_public_http_url(referer)
    result = {
        "url": m3u8_url,
        "origin": origin,
        "referer_tested": referer,
        "expiring_hints": detect_expiring_patterns(m3u8_url),
        "m3u8": {},
        "segment": {},
        "segment_with_referer": {},
        "verdict": "BLOCKED",
        "notes": [],
    }
    base_headers = {
        "User-Agent": DEFAULT_UA,
        "Origin": origin,
        "Accept": "*/*",
        # Omitting Referer simulates referrerPolicy: 'no-referrer'
    }
    status, headers, final_url, body = _open_url(m3u8_url, base_headers, MAX_M3U8_BYTES)
    text = body.decode("utf-8", errors="replace")
    m3u8_cors = _cors_allows(headers, origin)
    is_hls = "#EXTM3U" in text[:1024]
    result["m3u8"] = {
        "status": status,
        "final_url": final_url,
        "content_type": _header_ci(headers, "Content-Type"),
        "acao": _header_ci(headers, "Access-Control-Allow-Origin"),
        "cors_ok": m3u8_cors,
        "is_hls": is_hls,
        "scheme": urllib.parse.urlparse(final_url).scheme,
    }
    if status != 200 or not is_hls:
        if referer:
            rp = urllib.parse.urlparse(referer)
            r_base = {
                "User-Agent": DEFAULT_UA,
                "Referer": referer,
                "Origin": f"{rp.scheme}://{rp.netloc}",
                "Accept": "*/*",
            }
            rm_status, rm_headers, rm_final, rm_body = _open_url(m3u8_url, r_base, MAX_M3U8_BYTES)
            rm_text = rm_body.decode("utf-8", errors="replace")
            if rm_status == 200 and "#EXTM3U" in rm_text[:1024]:
                r_kind, r_next = _first_media_uri(rm_text, rm_final)
                if r_kind == "variant" and r_next:
                    result["expiring_hints"] = list(dict.fromkeys(result["expiring_hints"] + detect_expiring_patterns(r_next)))
                    rv_status, rv_headers, rv_final, rv_body = _open_url(r_next, r_base, MAX_M3U8_BYTES)
                    rv_text = rv_body.decode("utf-8", errors="replace")
                    if rv_status == 200 and "#EXTM3U" in rv_text[:1024]:
                        r_kind, r_next = _first_media_uri(rv_text, rv_final)
                    else:
                        r_kind, r_next = None, None
                if r_kind == "segment" and r_next:
                    result["expiring_hints"] = list(dict.fromkeys(result["expiring_hints"] + detect_expiring_patterns(r_next)))
                    rs_headers = dict(r_base)
                    rs_headers["Range"] = "bytes=0-1023"
                    rs_status, rs_hdrs, rs_final, rs_body = _open_url(r_next, rs_headers, MAX_SEG_BYTES)
                    rs_is_ts = len(rs_body) > 0 and rs_body[0] == 0x47
                    rs_is_fmp4 = b"ftyp" in rs_body[:32] or b"moof" in rs_body[:32]
                    result["segment_with_referer"] = {
                        "status": rs_status,
                        "acao": _header_ci(rs_hdrs, "Access-Control-Allow-Origin"),
                        "bytes_read": len(rs_body),
                        "is_ts_sync_0x47": rs_is_ts,
                        "is_fmp4": rs_is_fmp4,
                    }
                    if rs_status in (200, 206) and (rs_is_ts or rs_is_fmp4):
                        if result["expiring_hints"]:
                            result["verdict"] = "EXPIRING_TOKEN"
                            result["notes"].append("Playlist & segment work with Referer, but URL has expiring tokens")
                        else:
                            result["verdict"] = "ANDROID_APK_WITH_REFERER"
                            result["notes"].append(f"Playlist blocked without Referer (HTTP {status}), works with Referer: {referer}")
                            result["notes"].append("Browser/MSX must hide (apk_only: true); Android APK ExoPlayer can send Referer header")
                        return result
        result["notes"].append(f"Playlist failed (status={status}, is_hls={is_hls})")
        return result

    kind, next_url = _first_media_uri(text, final_url)
    if kind == "variant" and next_url:
        result["expiring_hints"] = list(dict.fromkeys(result["expiring_hints"] + detect_expiring_patterns(next_url)))
        v_status, v_headers, v_final, v_body = _open_url(next_url, base_headers, MAX_M3U8_BYTES)
        v_text = v_body.decode("utf-8", errors="replace")
        if v_status != 200 or "#EXTM3U" not in v_text[:1024]:
            result["notes"].append(f"Variant playlist failed (status={v_status})")
            return result
        m3u8_cors = m3u8_cors and _cors_allows(v_headers, origin)
        result["m3u8"]["variant_status"] = v_status
        result["m3u8"]["variant_cors_ok"] = _cors_allows(v_headers, origin)
        kind, next_url = _first_media_uri(v_text, v_final)

    if kind != "segment" or not next_url:
        result["notes"].append("No media segment found in playlist")
        return result

    result["expiring_hints"] = list(dict.fromkeys(result["expiring_hints"] + detect_expiring_patterns(next_url)))
    seg_headers = dict(base_headers)
    seg_headers["Range"] = "bytes=0-1023"
    s_status, s_headers, s_final, s_body = _open_url(next_url, seg_headers, MAX_SEG_BYTES)
    seg_cors = _cors_allows(s_headers, origin)
    is_ts = len(s_body) > 0 and s_body[0] == 0x47
    is_fmp4 = b"ftyp" in s_body[:32] or b"moof" in s_body[:32]
    seg_scheme = urllib.parse.urlparse(s_final).scheme
    result["segment"] = {
        "url": next_url,
        "status": s_status,
        "content_type": _header_ci(s_headers, "Content-Type"),
        "acao": _header_ci(s_headers, "Access-Control-Allow-Origin"),
        "cors_ok": seg_cors,
        "bytes_read": len(s_body),
        "is_ts_sync_0x47": is_ts,
        "is_fmp4": is_fmp4,
        "scheme": seg_scheme,
    }
    if s_status not in (200, 206) or not (is_ts or is_fmp4):
        if referer:
            r_headers = {
                "User-Agent": DEFAULT_UA,
                "Referer": referer,
                "Origin": urllib.parse.urlparse(referer).scheme + "://" + urllib.parse.urlparse(referer).netloc,
                "Range": "bytes=0-1023",
                "Accept": "*/*",
            }
            rs_status, rs_headers, rs_final, rs_body = _open_url(next_url, r_headers, MAX_SEG_BYTES)
            rs_is_ts = len(rs_body) > 0 and rs_body[0] == 0x47
            rs_is_fmp4 = b"ftyp" in rs_body[:32] or b"moof" in rs_body[:32]
            result["segment_with_referer"] = {
                "status": rs_status,
                "acao": _header_ci(rs_headers, "Access-Control-Allow-Origin"),
                "bytes_read": len(rs_body),
                "is_ts_sync_0x47": rs_is_ts,
                "is_fmp4": rs_is_fmp4,
            }
            if rs_status in (200, 206) and (rs_is_ts or rs_is_fmp4):
                if result["expiring_hints"]:
                    result["verdict"] = "EXPIRING_TOKEN"
                    result["notes"].append("Works with Referer but contains expiring/signed URL tokens")
                else:
                    result["verdict"] = "ANDROID_APK_WITH_REFERER"
                    result["notes"].append(f"Blocked without Referer (HTTP {s_status}), works with Referer: {referer}")
                    result["notes"].append("Browser/MSX must hide (apk_only: true); Android APK ExoPlayer can send Referer header")
                return result
        result["notes"].append(f"Segment failed (status={s_status}, is_ts={is_ts}, is_fmp4={is_fmp4})")
        result["verdict"] = "BLOCKED"
        return result

    if result["expiring_hints"]:
        result["verdict"] = "EXPIRING_TOKEN"
        result["notes"].append("Expiring/signed URL pattern detected — do not store statically in docs/")
    elif not (m3u8_cors and seg_cors):
        result["verdict"] = "ANDROID_APK_ONLY"
        result["notes"].append("Missing CORS header — browser HLS.js will fail, native ExoPlayer may still play")
    elif result["m3u8"]["scheme"] == "http" or seg_scheme == "http":
        result["verdict"] = "PASS_MIXED_CONTENT_APK"
        result["notes"].append("HTTP-only stream — requires Android WebView MIXED_CONTENT_ALWAYS_ALLOW")
    else:
        result["verdict"] = "PASS"
        result["notes"].append("HTTPS + CORS + TS/fMP4 verified with no-referrer")
    return result


def probe_site(site_url: str) -> dict:
    """Probes a candidate site homepage without attempting to bypass anti-bot gates."""
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ka-GE,ka;q=0.9,ru-RU,ru;q=0.8,en-US;q=0.7,en;q=0.6",
    }
    status, resp_headers, final_url, body = _open_url(site_url, headers, MAX_HTML_BYTES)
    html = body.decode("utf-8", errors="replace")
    low = html.lower()
    m_title = TITLE_RE.search(html)
    title = re.sub(r"\s+", " ", m_title.group(1)).strip()[:120] if m_title else ""
    cf_mitigated = _header_ci(resp_headers, "cf-mitigated")
    matched_tokens = [tok for tok in CHALLENGE_TOKENS if tok in low]
    gated = bool(cf_mitigated) or (status in (403, 503) and bool(matched_tokens))

    parsed_base = urllib.parse.urlparse(final_url)
    base_origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
    categories = []
    posts = []
    if not gated and status == 200:
        for href in HREF_RE.findall(html):
            abs_url = urllib.parse.urljoin(base_origin, href)
            p = urllib.parse.urlparse(abs_url)
            if p.netloc.lower() != parsed_base.netloc.lower():
                continue
            if CATEGORY_HINT_RE.search(p.path) and abs_url not in categories:
                categories.append(abs_url)
            elif POST_HINT_RE.search(p.path) and abs_url not in posts:
                posts.append(abs_url)

    iframes = list(dict.fromkeys(IFRAME_SRC_RE.findall(html)))[:10]
    m3u8_found = list(dict.fromkeys(STREAM_URL_RE.findall(html)))[:10]

    return {
        "url": site_url,
        "final_url": final_url,
        "status": status,
        "server": _header_ci(resp_headers, "Server"),
        "cf_ray": _header_ci(resp_headers, "CF-Ray"),
        "cf_mitigated": cf_mitigated,
        "title": title,
        "gated_by_challenge": gated,
        "challenge_tokens": matched_tokens,
        "is_dle_hint": "dle_root" in low or "/page/" in low,
        "sample_categories": categories[:10],
        "sample_posts": posts[:10],
        "iframe_srcs": iframes,
        "inline_m3u8": m3u8_found,
    }


def write_disabled_profile(site_info: dict, profile_name: str, priority: int, profiles_dir: str) -> str:
    """Writes a safe disabled profile JSON template (enabled: false)."""
    safe_name = re.sub(r"[^a-z0-9_-]", "", profile_name.lower())
    if not safe_name:
        raise ValueError("Invalid profile name (use ASCII letters, digits, -, _)")
    parsed = urllib.parse.urlparse(site_info["final_url"])
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    out_path = os.path.join(profiles_dir, f"{priority:02d}_{safe_name}.json")
    if os.path.exists(out_path):
        raise FileExistsError(f"Profile already exists: {out_path}")

    cats = site_info.get("sample_categories") or []
    movies_url = next((c for c in cats if re.search(r"film|movie", c, re.I)), f"{base_url}/films/")
    template = {
        "name": safe_name,
        "enabled": False,
        "priority": priority,
        "base_url": base_url,
        "docs_dir": f"raw_sources/{safe_name}",
        "state_file": f"{safe_name}_state.json",
        "player_origin": DEFAULT_ORIGIN,
        "accept_language": "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7",
        "categories": {
            "movies_url": movies_url,
            "series": {},
        },
        "pagination": {
            "template": "{base}/page/{page}/",
            "min_items_per_page": 20,
            "use_playwright_for_categories": False,
            "exclude_path_parts": ["/page/", "/xfsearch/", "/user/"],
        },
        "post_href_patterns": [
            "/\\d+-[^/]+(?:\\.html|/?)$",
            "^/(?:movie|film|serial|anime)/[^/]+(?:\\.html|/?)$",
        ],
        "priority_cdns": [],
        "block_stream_tokens": ["preroll", "/ads/", "doubleclick", "big_buck_bunny"],
    }
    os.makedirs(profiles_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(template, f, ensure_ascii=False, indent=2)
    return out_path


def main():
    parser = argparse.ArgumentParser(description="OTTGEO VOD Source Probe & Profile Generator")
    parser.add_argument("--site", help="Candidate site URL to probe")
    parser.add_argument("--stream", help="HLS .m3u8 URL to probe (tests playlist + first segment)")
    parser.add_argument("--referer", default="", help="Optional Referer URL to test if no-referrer segment returns 403")
    parser.add_argument("--origin", default=DEFAULT_ORIGIN, help=f"Origin header (default: {DEFAULT_ORIGIN})")
    parser.add_argument("--write-profile", help="Optional ASCII profile name to create (enabled: false)")
    parser.add_argument("--priority", type=int, default=2, help="Profile priority number (default: 2)")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args()

    if not args.site and not args.stream:
        parser.error("Provide --site <url> and/or --stream <m3u8_url>")

    report = {}
    if args.site:
        report["site"] = probe_site(args.site)
        if args.write_profile:
            if report["site"]["gated_by_challenge"]:
                print("[ABORT] Site is gated by anti-bot challenge — profile template not created.", file=sys.stderr)
                sys.exit(2)
            root_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
            path = write_disabled_profile(
                report["site"], args.write_profile, args.priority, os.path.join(root_dir, "profiles")
            )
            report["profile_created"] = path

    if args.stream:
        report["stream"] = probe_stream(args.stream, origin=args.origin, referer=args.referer)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    if "site" in report:
        s = report["site"]
        print(f"=== SITE: {s['final_url']} ===")
        print(f"  Status: {s['status']} | Server: {s['server']} | Title: {s['title']}")
        if s["gated_by_challenge"]:
            print(f"  [BLOCKED] Anti-bot challenge detected (cf-mitigated={s['cf_mitigated']}, tokens={s['challenge_tokens']})")
        else:
            print(f"  DLE hint: {s['is_dle_hint']} | Categories: {len(s['sample_categories'])} | Posts: {len(s['sample_posts'])}")
            if s["sample_categories"]:
                print(f"  Sample categories: {s['sample_categories'][:5]}")
            if s["sample_posts"]:
                print(f"  Sample posts: {s['sample_posts'][:5]}")
            if s["iframe_srcs"]:
                print(f"  Iframes: {s['iframe_srcs'][:5]}")
            if s["inline_m3u8"]:
                print(f"  Inline m3u8: {s['inline_m3u8'][:5]}")
    if "profile_created" in report:
        print(f"  [CREATED] Disabled template: {report['profile_created']}")
    if "stream" in report:
        st = report["stream"]
        print(f"=== STREAM: {st['url']} ===")
        print(f"  Verdict: {st['verdict']}")
        print(f"  m3u8: status={st['m3u8'].get('status')} cors_ok={st['m3u8'].get('cors_ok')} acao={st['m3u8'].get('acao')!r}")
        if st["segment"]:
            sg = st["segment"]
            print(f"  segment: status={sg.get('status')} cors_ok={sg.get('cors_ok')} ts_sync={sg.get('is_ts_sync_0x47')} fmp4={sg.get('is_fmp4')} bytes={sg.get('bytes_read')}")
        if st.get("segment_with_referer"):
            rs = st["segment_with_referer"]
            print(f"  segment (with Referer): status={rs.get('status')} acao={rs.get('acao')!r} ts_sync={rs.get('is_ts_sync_0x47')} fmp4={rs.get('is_fmp4')} bytes={rs.get('bytes_read')}")
        if st["expiring_hints"]:
            print(f"  Expiring hints: {st['expiring_hints']}")
        for note in st["notes"]:
            print(f"  - {note}")


if __name__ == "__main__":
    main()
