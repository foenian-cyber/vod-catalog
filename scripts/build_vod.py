import asyncio
import json
import os
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

BASE_URL = "https://mykadri.ai"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

async def debug_one_movie():
    test_url = "https://mykadri.ai/12132-kaci-tomrit-qartulad.html"
    captured_m3u8 = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 720}
        )
        page = await context.new_page()

        def on_request(req):
            if req.resource_type in ("xhr", "fetch", "media") or "m3u8" in req.url or "kadri" in req.url:
                if not any(ext in req.url for ext in (".css", ".js", ".webp", ".jpg", ".png", ".svg", "google")):
                    print(f"  [REQ {req.resource_type}] {req.method} {req.url}")
                if "m3u8" in req.url:
                    captured_m3u8.append(req.url)

        page.on("request", on_request)

        print(f"Loading: {test_url}")
        await page.goto(test_url, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3)

        # ვამოწმებთ პლეერის კონტეინერს და ვაჭერთ ცენტრში
        box = await page.evaluate("""() => {
            const el = document.querySelector('[id^="jf-container-"]');
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {x: r.x + r.width / 2, y: r.y + r.height / 2, html: el.innerHTML.slice(0, 300)};
        }""")
        print("Player box:", box)

        if box and box["x"] > 0:
            await page.mouse.click(box["x"], box["y"])
            print("Clicked center of player!")

        await asyncio.sleep(6)
        await browser.close()

    os.makedirs("docs", exist_ok=True)
    with open("docs/catalog.json", "w", encoding="utf-8") as f:
        json.dump(captured_m3u8, f, indent=2)

if __name__ == "__main__":
    asyncio.run(debug_one_movie())
