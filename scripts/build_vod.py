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

def get_post_links(cat_url, max_pages=1):
    urls = []
    for page in range(1, max_pages + 1):
        url = cat_url if page == 1 else f"{cat_url}page/{page}/"
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            break
        soup = BeautifulSoup(r.text, "html.parser")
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
                node_type = node.get("@type")
                if node_type in ("Movie", "TVSeries"):
                    meta["type"] = "series" if node_type == "TVSeries" else "movie"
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

def extract_playlist_structure(html):
    """ამოიღებს სეზონებისა და სერიების სტრუქტურას სერიალის გვერდიდან"""
    match = re.search(r'playlist\s*:\s*(\{.*?\})\s*\};', html, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except Exception:
        return None

async def scrape_post(context, post_url, max_episodes_per_season=None):
    page = await context.new_page()
    captured_urls = []

    await page.route(
        "**/*",
        lambda route: route.abort()
        if route.request.resource_type in ("image", "stylesheet", "font")
        else route.continue_()
    )

    def on_request(req):
        if "master.m3u8" in req.url and req.url not in captured_urls:
            captured_urls.append(req.url)

    page.on("request", on_request)

    try:
        await page.goto(post_url, wait_until="domcontentloaded", timeout=25000)
        html = await page.content()
        meta = parse_metadata(html, post_url)

        # ველოდებით პირველი ნაკადის (ფილმის ან სერია 1-ის) ჩატვირთვას
        for _ in range(16):
            if captured_urls:
                break
            await asyncio.sleep(0.5)

        if not captured_urls:
            return None

        # თუ ფილმია:
        if meta["type"] == "movie":
            meta["stream_url"] = captured_urls[0]
            return meta

        # თუ სერიალია: ვამუშავებთ სეზონებს და სერიებს
        playlist_data = extract_playlist_structure(html)
        seasons_out = {}

        if playlist_data:
            for season_num, episodes in playlist_data.items():
                ep_list = []
                limit = episodes[:max_episodes_per_season] if max_episodes_per_season else episodes

                for idx, ep in enumerate(limit):
                    ep_title = ep.get("title", f"სერია {idx + 1}")
                    if idx == 0 and season_num == list(playlist_data.keys())[0]:
                        ep_list.append({"episode": idx + 1, "title": ep_title, "stream_url": captured_urls[0]})
                        continue

                    prev_count = len(captured_urls)
                    # პლეერში სერიის გადართვა DOM ღილაკზე დაჭერით
                    clicked = await page.evaluate(f"""() => {{
                        const btns = Array.from(document.querySelectorAll('[data-season="{season_num}"][data-episode="{idx}"], .episode-item, .playlist-item'));
                        const target = btns.find(b => b.textContent.trim() === "{ep_title}") || btns[{idx}];
                        if (target) {{ target.click(); return true; }}
                        return false;
                    }}""")

                    if clicked:
                        for _ in range(10):
                            if len(captured_urls) > prev_count:
                                break
                            await asyncio.sleep(0.4)
                        if len(captured_urls) > prev_count:
                            ep_list.append({"episode": idx + 1, "title": ep_title, "stream_url": captured_urls[-1]})

                if ep_list:
                    seasons_out[season_num] = ep_list

        meta["seasons"] = seasons_out
        return meta

    except Exception as e:
        print(f"Error scraping {post_url}: {e}")
        return None
    finally:
        await page.close()

async def main():
    catalog = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=HEADERS["User-Agent"],
            extra_http_headers={"Referer": f"{BASE_URL}/"}
        )

        for cat_name, cat_url in CATEGORIES.items():
            print(f"Scanning: {cat_name}")
            links = get_post_links(cat_url, max_pages=1)
            for link in links[:12]:
                item = await scrape_post(context, link)
                if item:
                    item["category"] = cat_name
                    catalog.append(item)
                    print(f"  [+] {item['title_ka']} ({item['type']})")

        await browser.close()

    os.makedirs("docs", exist_ok=True)

    # 1. M3U ფლეილისტის გენერაცია (ფილმები + სერიალების ყველა სერია)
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

    # 2. JSON კატალოგის გენერაცია (MSX / Web პორტალისთვის)
    with open("docs/catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)

if __name__ == "__main__":
    asyncio.run(main())
