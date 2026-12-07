import os
import re
import sys
import time

import requests
from playwright.sync_api import sync_playwright

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
PAGE_URL = "https://www.playdeltaforce.com/events/hq/en/"
MAPS = ["Zero Dam", "Layali Grove", "Brakkesh", "Space City", "Tide Prison", "AZ3"]

# Fail (instead of posting a half-empty message) if fewer maps are found.
# Lower this if the site legitimately shows fewer than 6 maps some days.
MIN_MAPS = len(MAPS)

DEBUG_DIR = "debug"
CODE_RE = re.compile(r"\b(\d{4})\b")


def parse_passwords(body_text):
    """Find '<map name>' followed (same line or next 4 lines) by a 4-digit code."""
    lines = [line.strip() for line in body_text.split("\n") if line.strip()]
    found = {}

    for i, line in enumerate(lines):
        # Skip long lines (paragraphs, descriptions) that merely mention a map
        if len(line) > 40:
            continue
        for map_name in MAPS:
            if map_name in found or map_name.lower() not in line.lower():
                continue
            # Check the same line first, then the next 4 lines
            for offset in range(0, 5):
                if i + offset >= len(lines):
                    break
                candidate = lines[i + offset]
                if offset > 0 and len(candidate) > 10:
                    continue
                match = CODE_RE.search(candidate)
                if match:
                    found[map_name] = match.group(1)
                    break

    # Keep the original map order
    return [{"name": m, "code": found[m]} for m in MAPS if m in found]


def save_debug(page, body_text):
    """Save a screenshot and page text so failures can be inspected later."""
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        page.screenshot(path=f"{DEBUG_DIR}/page.png", full_page=True)
        with open(f"{DEBUG_DIR}/page.txt", "w", encoding="utf-8") as f:
            f.write(body_text or "")
        print(f"Saved debug files to ./{DEBUG_DIR}/")
    except Exception as e:
        print(f"Could not save debug files: {e}")


def scrape_official_daily_passwords():
    print("Launching browser to scrape playdeltaforce.com...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-setuid-sandbox"],
            )
            try:
                context = browser.new_context(
                    viewport={"width": 1920, "height": 1080},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                )
                page = context.new_page()

                # 'networkidle' can hang forever on pages with trackers/polling,
                # so load the DOM and then poll for the content we actually need.
                page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=45000)

                results = []
                body_text = ""
                deadline = time.time() + 40  # give JS up to 40s to render codes
                while time.time() < deadline:
                    body_text = page.inner_text("body")
                    results = parse_passwords(body_text)
                    if len(results) >= MIN_MAPS:
                        break
                    page.wait_for_timeout(2000)

                if len(results) < MIN_MAPS:
                    found = {r["name"] for r in results}
                    missing = [m for m in MAPS if m not in found]
                    print(f"Found {len(results)}/{len(MAPS)} maps. Missing: {missing}")
                    save_debug(page, body_text)
                    return None

                print(f"SUCCESSFULLY SCRAPED OFFICIAL PASSWORDS: {results}")
                return results
            finally:
                browser.close()

    except Exception as e:
        print(f"Scraping official site failed: {e}")
        return None


def post_to_discord(payload):
    """Post with a timeout, retrying on network errors and Discord rate limits."""
    for attempt in range(1, 4):
        try:
            response = requests.post(WEBHOOK_URL, json=payload, timeout=15)
        except requests.RequestException as e:
            print(f"Discord request error (attempt {attempt}): {e}")
            time.sleep(5)
            continue

        if response.status_code in (200, 204):
            return True

        if response.status_code == 429:
            try:
                wait = float(response.json().get("retry_after", 5))
            except ValueError:
                wait = 5
            print(f"Rate limited by Discord, waiting {wait}s...")
            time.sleep(min(wait, 30))
            continue

        print(f"FAILED: Status {response.status_code}: {response.text}")
        return False

    return False


def main():
    if not WEBHOOK_URL:
        print("CRITICAL ERROR: DISCORD_WEBHOOK_URL secret is missing!")
        sys.exit(1)

    codes_data = scrape_official_daily_passwords()
    if not codes_data:
        print("Scraper failed to pull daily passwords from official site!")
        sys.exit(1)

    # One colored box per map, with the name and code together. Discord only
    # supports colored text inside ```ansi code blocks, so each map gets its own.
    # ANSI colors: 31 red, 32 green, 33 yellow, 34 blue, 35 pink, 36 cyan, 37 white
    esc = "\u001b"
    map_colors = {
        "Zero Dam": "33",       # yellow
        "Layali Grove": "32",   # green
        "Brakkesh": "31",       # red
        "Space City": "36",     # cyan
        "Tide Prison": "35",    # pink
        "AZ3": "34",            # blue
    }
    width = max(len(item["name"]) for item in codes_data)
    formatted_description = ""
    for item in codes_data:
        color = map_colors.get(item["name"], "37")
        name = item["name"].ljust(width)
        formatted_description += (
            f"```ansi\n"
            f"{esc}[{color}m{name}{esc}[0m  {esc}[1;{color}m{item['code']}{esc}[0m\n"
            f"```\n"
        )

    payload = {
        "username": "Daily Code Doors Bot",
        "embeds": [
            {
                "title": "🔑 Delta Force - Daily Passwords",
                "url": PAGE_URL,
                "color": 3066993,
                "description": formatted_description,
                "footer": {"text": "Official data scraped directly from playdeltaforce.com"},
            }
        ],
    }

    if post_to_discord(payload):
        print("SUCCESS: Official passwords posted to Discord!")
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
