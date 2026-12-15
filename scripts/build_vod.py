import asyncio
import json
import os
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

BASE_URL = "https://mykadri.ai"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7"
}

CATEGORIES = {
    "ფილმები": f"{BASE_URL}/filmebiqartulad/",
    "სერიალები": f"{BASE_URL}/serialebi_qartulad/",
}

def get_post_links(cat_url):
    r = requests.get(cat_url, headers=HEADERS, timeout=15)
    print(f"Category {cat_url} -> Status: {r.status_code}, HTML len: {len(r.text)}")
    soup = BeautifulSoup(r.text, "html.parser")
    urls = []
    for a in soup.select("article.poster-card a.card-media-link"):
        href = a.get("href")
        if href and href not in urls:
            urls.append(href)
    print(f"Found {len(urls)} links")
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
    return meta

async def scrape_post(context, post_url):
    page = await context.new_page()
    captured_urls = []

    def on_request(req):
        if ".m3u8" in req.url and req.url not in captured_urls:
            print(f"    [STREAM FOUND] {req.url[:80]}...")
            captured_urls.append(req.url)

    page.on("request", on_request)

    try:
        resp = await page.goto(post_url, wait_until="networkidle", timeout=30000)
        print(f"  Opened {post_url} -> Status: {resp.status if resp else 'None'}")
        html = await page.content()
        meta = parse_metadata(html, post_url)

        # ვცდილობთ პლეერზე დაჭერას, თუ ავტომატურად არ ჩაირთო
        await page.evaluate("""() => {
            const playBtn = document.querySelector('.jw-icon-display, .jw-display-icon-container, [id^="jf-container"]');
            if (playBtn) playBtn.click();
        }""")

        for _ in range(15):
            if captured_urls:
                break
            await asyncio.sleep(0.5)

        if not captured_urls:
            print(f"    [!] No stream captured for: {meta['title_ka'] or 'Unknown'}")
            return None

        meta["stream_url"] = captured_urls[0]
        return meta
    except Exception as e:
        print(f"    [ERROR] {e}")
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
        context = await browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1920, "height": 1080}
        )

        for cat_name, cat_url in CATEGORIES.items():
            links = get_post_links(cat_url)
            for link in links[:5]:  # ტესტისთვის ჯერ 5-5 ბმული
                item = await scrape_post(context, link)
                if item:
                    item["category"] = cat_name
                    catalog.append(item)

        await browser.close()

    os.makedirs("docs", exist_ok=True)
    m3u_lines = ["#EXTM3U"]
    for item in catalog:
        label = f"{item['title_ka']} ({item['year']})" if item["year"] else item["title_ka"]
        m3u_lines.append(f'#EXTINF:-1 tvg-logo="{item["poster"]}" group-title="{item["category"]}",{label}')
        m3u_lines.append(item["stream_url"])

    with open("docs/vod.m3u", "w", encoding="utf-8") as f:
        f.write("\n".join(m3u_lines))

    with open("docs/catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)

    print(f"TOTAL SAVED: {len(catalog)}")

if __name__ == "__main__":
    asyncio.run(main())
