import os
import re
import sys
import time

import requests
from playwright.sync_api import sync_playwright

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")  # optional: only needed for auto-publish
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
    """Post via webhook. Returns the message dict on success, None on failure.

    Uses ?wait=true so Discord returns the posted message (needed to publish it).
    """
    for attempt in range(1, 4):
        try:
            response = requests.post(
                WEBHOOK_URL, json=payload, params={"wait": "true"}, timeout=15
            )
        except requests.RequestException as e:
            print(f"Discord request error (attempt {attempt}): {e}")
            time.sleep(5)
            continue

        if response.status_code in (200, 204):
            try:
                return response.json()
            except ValueError:
                return {}

        if response.status_code == 429:
            try:
                wait = float(response.json().get("retry_after", 5))
            except ValueError:
                wait = 5
            print(f"Rate limited by Discord, waiting {wait}s...")
            time.sleep(min(wait, 30))
            continue

        print(f"FAILED: Status {response.status_code}: {response.text}")
        return None

    return None


def publish_message(message):
    """Auto-click 'Publish' on an Announcement channel message (optional).

    Never fails the run: the codes are already posted, and exiting with an error
    here would make the workflow retry and post them a second time.
    """
    if not BOT_TOKEN:
        print("DISCORD_BOT_TOKEN not set, skipping auto-publish.")
        return

    channel_id = message.get("channel_id")
    message_id = message.get("id")
    if not channel_id or not message_id:
        print("Discord did not return the message ID, skipping auto-publish.")
        return

    url = f"https://discord.com/api/v10/channels/{channel_id}/messages/{message_id}/crosspost"
    headers = {"Authorization": f"Bot {BOT_TOKEN}"}

    for attempt in range(1, 4):
        try:
            response = requests.post(url, headers=headers, timeout=15)
        except requests.RequestException as e:
            print(f"Auto-publish request error (attempt {attempt}): {e}")
            time.sleep(5)
            continue

        if response.status_code == 200:
            print("SUCCESS: Message published to followers!")
            return

        if response.status_code == 429:
            try:
                wait = float(response.json().get("retry_after", 5))
            except ValueError:
                wait = 5
            print(f"Rate limited while publishing, waiting {wait}s...")
            time.sleep(min(wait, 30))
            continue

        print(f"Auto-publish failed: Status {response.status_code}: {response.text}")
        return

    print("Auto-publish gave up after 3 attempts.")


def main():
    if not WEBHOOK_URL:
        print("CRITICAL ERROR: DISCORD_WEBHOOK_URL secret is missing!")
        sys.exit(1)

    codes_data = scrape_official_daily_passwords()
    if not codes_data:
        print("Scraper failed to pull daily passwords from official site!")
        sys.exit(1)

    # Layout, top to bottom:
    #   1. message text: the title (outside any box)
    #   2. one embed per map: big bold name + code in a box, with its own bar color
    #      (Discord can't color big text, so the colored bar carries the color)
    #   3. a second small message: the source line (outside any box)
    # Discord allows up to 10 embeds per message (we use 6).
    map_colors = {
        "Zero Dam": 0xF1C40F,      # yellow
        "Layali Grove": 0x2ECC71,  # green
        "Brakkesh": 0xE74C3C,      # red
        "Space City": 0x1ABC9C,    # cyan
        "Tide Prison": 0xE91E8C,   # pink
        "AZ3": 0x3498DB,           # blue
    }
    width = max(len(item["name"]) for item in codes_data)
    embeds = []
    for item in codes_data:
        name = item["name"].ljust(width)
        embeds.append(
            {
                "color": map_colors.get(item["name"], 0x95A5A6),
                "description": f"# 📍 `{name}  {item['code']}`",
            }
        )

    # <...> around the link stops Discord adding a link preview
    title = f"**[🔑 Delta Force - Daily Passwords](<{PAGE_URL}>)**"
    footer_text = "-# Official data scraped directly from playdeltaforce.com"

    payload = {
        "username": "Daily Code Doors Bot",
        "content": title,
        "embeds": embeds,
    }

    message = post_to_discord(payload)
    if message is None:
        sys.exit(1)

    print("SUCCESS: Official passwords posted to Discord!")

    # The source line goes in its own message so it sits below the boxes. If it
    # fails we only warn: exiting with an error would make the workflow retry
    # and post the codes a second time.
    time.sleep(1)
    footer_message = post_to_discord(
        {"username": "Daily Code Doors Bot", "content": footer_text}
    )
    if footer_message is None:
        print("WARNING: could not post the source line (codes were posted).")

    publish_message(message)
    if footer_message is not None:
        publish_message(footer_message)


if __name__ == "__main__":
    main()

if __name__ == "__main__":
    main()
