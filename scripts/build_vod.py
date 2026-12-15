import asyncio
import json
import os
import re
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

BASE_URL = "https://mykadri.ai"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

CATEGORIES = {
    "ფილმები": f"{BASE_URL}/filmebiqartulad/",
    "სერიალები": f"{BASE_URL}/serialebi_qartulad/",
    "ანიმეები": f"{BASE_URL}/anime/",
    "თურქული სერიალები": f"{BASE_URL}/turquli-serialebi-qartulad/"
}

def get_post_links(cat_url):
    r = requests.get(cat_url, headers=HEADERS, timeout=15)
    soup = BeautifulSoup(r.text, "html.parser")
    urls = []
    for a in soup.select("article.poster-card a.card-media-link"):
        href = a.get("href")
        if href and href not in urls:
            urls.append(href)
    return urls

def parse_metadata(html, post_url):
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
        "source_url": post_url
    }
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            for node in data.get("@graph", []):
                if node.get("@type") in ("Movie", "TVSeries"):
                    meta["type"] = "series" if node.get("@type") == "TVSeries" else "movie"
                    meta["title_ka"] = node.get("name", "")
                    meta["title_en"] = node.get("alternateName", "")
                    meta["description"] = (node.get("description") or "").strip()
                    meta["year"] = str(node.get("dateCreated", ""))[:4]
                    meta["genre"] = node.get("genre", "")
                    img = node.get("image", "")
                    meta["poster"] = img.replace("/w342/", "/w500/").replace("/medium/", "/w500/")
        except Exception:
            pass

    q_el = soup.select_one("span.fullstory-quality")
    if q_el:
        meta["quality"] = q_el.get_text(strip=True)
    return meta

async def scrape_post(context, post_url, max_episodes=15):
    page = await context.new_page()
    captured_m3u8 = []

    # ვბლოკავთ რეკლამებს (preroll) და ზედმეტ სურათებს
    async def route_handler(route):
        url = route.request.url
        if "preroll" in url or "statline" in url or route.request.resource_type in ("image", "stylesheet", "font"):
            await route.abort()
        else:
            await route.continue_()

    await page.route("**/*", route_handler)

    # პირდაპირ episode.php-ის პასუხიდან ვიჭერთ master.m3u8 ბმულს
    async def on_response(res):
        if "episode.php" in res.url:
            try:
                body = await res.text()
                matches = re.findall(r'https?://[^\s"\'\\]+master\.m3u8[^\s"\'\\]*', body)
                for m in matches:
                    clean_url = m.replace("\\/", "/")
                    if clean_url not in captured_m3u8:
                        captured_m3u8.append(clean_url)
            except Exception:
                pass

    page.on("response", on_response)

    try:
        await page.goto(post_url, wait_until="domcontentloaded", timeout=25000)
        html = await page.content()
        meta = parse_metadata(html, post_url)

        for _ in range(16):
            if captured_m3u8:
                break
            await asyncio.sleep(0.4)

        if not captured_m3u8:
            print(f"  [-] No stream: {meta['title_ka']}")
            return None

        if meta["type"] == "movie":
            meta["stream_url"] = captured_m3u8[0]
            print(f"  [+] Movie: {meta['title_ka']} -> OK")
            return meta

        # სერიალების შემთხვევაში სერიების გადართვა
        playlist_match = re.search(r'playlist\s*:\s*(\{.*?\})\s*\};', html, re.DOTALL)
        seasons_out = {}

        if playlist_match:
            try:
                playlist_data = json.loads(playlist_match.group(1))
                for season_num, episodes in playlist_data.items():
                    ep_list = []
                    for idx, ep in enumerate(episodes[:max_episodes]):
                        ep_title = ep.get("title", f"სერია {idx + 1}")
                        if idx == 0 and season_num == list(playlist_data.keys())[0]:
                            ep_list.append({"episode": idx + 1, "title": ep_title, "stream_url": captured_m3u8[0]})
                            continue

                        prev_len = len(captured_m3u8)
                        clicked = await page.evaluate(f"""() => {{
                            const items = Array.from(document.querySelectorAll('.jw-playlist-item, [data-episode], li, button'));
                            const el = items.find(i => i.textContent.trim() === "{ep_title}");
                            if (el) {{ el.click(); return true; }}
                            return false;
                        }}""")

                        if clicked:
                            for _ in range(10):
                                if len(captured_m3u8) > prev_len:
                                    break
                                await asyncio.sleep(0.3)
                            if len(captured_m3u8) > prev_len:
                                ep_list.append({"episode": idx + 1, "title": ep_title, "stream_url": captured_m3u8[-1]})

                    if ep_list:
                        seasons_out[season_num] = ep_list
            except Exception:
                pass

        if not seasons_out:
            seasons_out["1"] = [{"episode": 1, "title": "სერია 1", "stream_url": captured_m3u8[0]}]

        meta["seasons"] = seasons_out
        print(f"  [+] Series: {meta['title_ka']} ({sum(len(v) for v in seasons_out.values())} eps) -> OK")
        return meta

    except Exception as e:
        print(f"  [!] Error {post_url}: {e}")
        return None
    finally:
        await page.close()

async def main():
    catalog = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(user_agent=HEADERS["User-Agent"])

        for cat_name, cat_url in CATEGORIES.items():
            print(f"Scanning {cat_name}...")
            links = get_post_links(cat_url)
            for link in links[:12]:
                item = await scrape_post(context, link, max_episodes=15)
                if item:
                    item["category"] = cat_name
                    catalog.append(item)

        await browser.close()

    os.makedirs("docs", exist_ok=True)

    # 1. M3U ფლეილისტის ჩაწერა
    m3u_lines = ["#EXTM3U"]
    for item in catalog:
        if item["type"] == "movie" and item.get("stream_url"):
            label = f"{item['title_ka']} ({item['year']})" if item["year"] else item["title_ka"]
            m3u_lines.append(f'#EXTINF:-1 tvg-logo="{item["poster"]}" group-title="{item["category"]}",{label}')
            m3u_lines.append(item["stream_url"])
        elif item["type"] == "series":
            for s_num, eps in item.get("seasons", {}).items():
                for ep in eps:
                    label = f"{item['title_ka']} - S{int(s_num):02d}E{ep['episode']:02d} ({ep['title']})"
                    m3u_lines.append(f'#EXTINF:-1 tvg-logo="{item["poster"]}" group-title="{item["category"]}: {item["title_ka"]}",{label}')
                    m3u_lines.append(ep["stream_url"])

    with open("docs/vod.m3u", "w", encoding="utf-8") as f:
        f.write("\n".join(m3u_lines))

    # 2. JSON კატალოგის ჩაწერა
    with open("docs/catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)

    print(f"DONE! Total items saved: {len(catalog)}")

if __name__ == "__main__":
    asyncio.run(main())
