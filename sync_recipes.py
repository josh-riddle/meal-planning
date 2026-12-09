import os
import re
import json
import time
import hashlib
import traceback
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
import gkeepapi
from google import genai
from google.genai import types

# ---------------------------------------------------------------------------
# Environment & Constants
# ---------------------------------------------------------------------------
GOOGLE_EMAIL = os.environ.get("GOOGLE_EMAIL", "").strip()
GKEEP_MASTER_TOKEN = os.environ.get("GKEEP_MASTER_TOKEN", "").strip()
KEEP_DEVICE_ID = os.environ.get("KEEP_DEVICE_ID", "a4f89c2e71b305d9").strip()
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "").strip()
GCP_SA_KEY = os.environ.get("GCP_SA_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
TRIGGER_SOURCE = os.environ.get("TRIGGER_SOURCE", "schedule").strip().lower()
REPO_URL = "https://josh-riddle.github.io/meal-planning/"

KEEP_STATE_PATH = ".keep_state_cache.json"
MEAL_IDEAS_TITLE = "Meal Ideas"
SHOPPING_LIST_TITLE = "Shopping List"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------------------------------------------------------------------
# Discord Helpers
# ---------------------------------------------------------------------------
def send_discord_message(content: str):
    if not DISCORD_WEBHOOK_URL:
        return
    try:
        requests.post(
            DISCORD_WEBHOOK_URL,
            json={"content": content},
            timeout=10,
        )
    except Exception as exc:
        print(f"[WARN] Discord webhook failed: {exc}")


# ---------------------------------------------------------------------------
# Google Sheets Client & Settings Helpers
# ---------------------------------------------------------------------------
def get_gspread_client():
    creds_info = json.loads(GCP_SA_KEY)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_info, scopes=scopes)
    return gspread.authorize(creds)


def ensure_sheets_and_headers(spreadsheet):
    # 1. Recipes sheet
    try:
        recipes_ws = spreadsheet.worksheet("Recipes")
    except gspread.WorksheetNotFound:
        recipes_ws = spreadsheet.add_worksheet(title="Recipes", rows=500, cols=15)

    expected_headers = [
        "ID",
        "Title",
        "URL",
        "Image_URL",
        "Category",
        "Status",
        "Ingredients_JSON",
        "Added_At",
        "Last_Cooked",
        "Cook_Count",
        "Notes",
        "Keep_Synced_At",
    ]
    existing_headers = recipes_ws.row_values(1)
    if not existing_headers:
        recipes_ws.append_row(expected_headers)
    else:
        for idx, col_name in enumerate(expected_headers, start=1):
            if idx > len(existing_headers) or existing_headers[idx - 1] != col_name:
                recipes_ws.update_cell(1, idx, col_name)

    # 2. Settings sheet
    try:
        settings_ws = spreadsheet.worksheet("Settings")
    except gspread.WorksheetNotFound:
        settings_ws = spreadsheet.add_worksheet(title="Settings", rows=50, cols=5)
        settings_ws.append_row(["Key", "Value"])

    return recipes_ws, settings_ws


def read_settings(settings_ws) -> dict:
    rows = settings_ws.get_all_values()
    settings = {}
    for row in rows[1:]:
        if len(row) >= 2 and row[0].strip():
            settings[row[0].strip()] = row[1].strip()
    return settings


def write_setting(settings_ws, key: str, value: str):
    rows = settings_ws.get_all_values()
    for idx, row in enumerate(rows[1:], start=2):
        if len(row) >= 1 and row[0].strip() == key:
            settings_ws.update_cell(idx, 2, str(value))
            return
    settings_ws.append_row([key, str(value)])


# ---------------------------------------------------------------------------
# Recipe Scraping & Gemini Parsing
# ---------------------------------------------------------------------------
def extract_json_ld_recipe(soup: BeautifulSoup) -> dict:
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue

        candidates = []
        if isinstance(data, dict):
            if "@graph" in data and isinstance(data["@graph"], list):
                candidates.extend(data["@graph"])
            else:
                candidates.append(data)
        elif isinstance(data, list):
            candidates.extend(data)

        for item in candidates:
            if not isinstance(item, dict):
                continue
            item_type = item.get("@type", "")
            types_list = item_type if isinstance(item_type, list) else [item_type]
            if any(str(t).lower() == "recipe" for t in types_list):
                image_val = item.get("image", "")
                if isinstance(image_val, list) and image_val:
                    image_val = image_val[0]
                if isinstance(image_val, dict):
                    image_val = image_val.get("url", "")
                return {
                    "title": str(item.get("name", "")).strip(),
                    "image_url": str(image_val).strip(),
                    "ingredients": [
                        str(i).strip()
                        for i in item.get("recipeIngredient", [])
                        if str(i).strip()
                    ],
                }
    return {}


def scrape_recipe_page(url: str) -> dict:
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    ld_data = extract_json_ld_recipe(soup)
    title = ld_data.get("title") or ""
    image_url = ld_data.get("image_url") or ""
    raw_ingredients = ld_data.get("ingredients") or []

    if not title:
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = og_title["content"].strip()
        elif soup.title and soup.title.string:
            title = soup.title.string.strip()
        else:
            title = urlparse(url).netloc

    if not image_url:
        og_img = soup.find("meta", property="og:image")
        if og_img and og_img.get("content"):
            image_url = og_img["content"].strip()

    page_text_excerpt = ""
    if not raw_ingredients:
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
        page_text_excerpt = "\n".join(lines[:250])

    return {
        "title": title,
        "image_url": image_url,
        "raw_ingredients": raw_ingredients,
        "page_text_excerpt": page_text_excerpt,
    }


def gemini_parse_single_recipe(client: genai.Client, url: str, scraped: dict) -> dict:
    prompt = f"""
Extract clean recipe metadata and structured ingredients from the scraped data below.
Return ONLY valid JSON matching this schema:
{{
  "title": "Clean recipe title",
  "category": "One of: Dinner, Lunch, Breakfast, Side, Dessert, Snack, Drink",
  "ingredients": ["1 lb chicken breast", "2 cloves garlic, minced"]
}}

URL: {url}
Scraped Title: {scraped['title']}
Structured Ingredients Found: {json.dumps(scraped['raw_ingredients'])}
Fallback Page Text:
{scraped['page_text_excerpt'][:6000]}
"""
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    parsed = json.loads(response.text)
    return {
        "title": parsed.get("title") or scraped["title"],
        "category": parsed.get("category") or "Dinner",
        "ingredients": [str(x).strip() for x in parsed.get("ingredients", []) if str(x).strip()],
        "image_url": scraped["image_url"],
    }


def gemini_consolidate_shopping_list(client: genai.Client, all_ingredients: list[str]) -> list[str]:
    if not all_ingredients:
        return []

    prompt = f"""
You are a smart grocery assistant preparing a shopping list for the Wooded Acres H-E-B store in Waco, TX.

Tasks:
1. Combine duplicate or compatible ingredients and sum their quantities accurately (e.g., "1 lb ground beef" + "1.5 lbs ground beef" -> "2.5 lbs ground beef").
2. Keep prep notes concise and practical (e.g., "2 cloves garlic" instead of overly verbose instructions).
3. Exclude plain tap water unless specifically bottled/sparkling.
4. Sort the final list in logical Wooded Acres H-E-B store walking order:
   - Produce & Fresh Herbs
   - Bakery & Tortillas
   - Deli & Prepared Foods
   - Meat & Seafood
   - Center Aisles (Pasta, Grains, Canned Goods, Sauces, Spices, Baking, Condiments)
   - Frozen Foods
   - Dairy, Eggs & Refrigerated

Return ONLY a JSON array of strings, one clean grocery item per string.

Raw Ingredients:
{json.dumps(all_ingredients, indent=2)}
"""
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.15,
        ),
    )
    items = json.loads(response.text)
    return [str(i).strip() for i in items if str(i).strip()]


# ---------------------------------------------------------------------------
# Google Keep Client (Cached Delta Sync + Circuit Breaker)
# ---------------------------------------------------------------------------
def connect_keep(settings_ws, current_settings: dict):
    """
    Authenticates Google Keep using cached state when available.
    Implements a strict circuit breaker so failed logins never trigger repeated retries.
    """
    auth_status = current_settings.get("Keep_Auth_Status", "OK").upper()

    # Circuit breaker: if previously marked EXPIRED, only retry on explicit manual dispatch
    if auth_status == "EXPIRED" and TRIGGER_SOURCE != "workflow_dispatch":
        print("[CIRCUIT BREAKER] Keep_Auth_Status is EXPIRED. Skipping Keep authentication.")
        return None

    if not GOOGLE_EMAIL or not GKEEP_MASTER_TOKEN:
        print("[WARN] Missing GOOGLE_EMAIL or GKEEP_MASTER_TOKEN; skipping Keep.")
        return None

    keep = gkeepapi.Keep()
    cached_state = None
    if os.path.exists(KEEP_STATE_PATH):
        try:
            with open(KEEP_STATE_PATH, "r", encoding="utf-8") as f:
                cached_state = json.load(f)
            print("[KEEP] Loaded cached Keep state for incremental delta sync.")
        except Exception as exc:
            print(f"[WARN] Could not read cached Keep state: {exc}")
            cached_state = None

    try:
        keep.authenticate(
            GOOGLE_EMAIL,
            GKEEP_MASTER_TOKEN,
            state=cached_state,
            device_id=KEEP_DEVICE_ID,
        )
        # If we recovered from an EXPIRED state via manual dispatch, clear the breaker
        if auth_status != "OK":
            write_setting(settings_ws, "Keep_Auth_Status", "OK")
            write_setting(settings_ws, "Keep_Auth_Updated_At", datetime.now(timezone.utc).isoformat())
        return keep

    except gkeepapi.exception.LoginException as exc:
        print(f"[ERROR] Google Keep authentication failed: {exc}")
        if auth_status != "EXPIRED":
            write_setting(settings_ws, "Keep_Auth_Status", "EXPIRED")
            write_setting(settings_ws, "Keep_Auth_Updated_At", datetime.now(timezone.utc).isoformat())
            send_discord_message(
                "⚠️ **MealSync Google Keep Session Expired**\n"
                f"Google rejected the Keep sync session (`{exc}`). "
                "Automatic Keep login attempts are now paused so the account stays safe.\n\n"
                "**To restore Keep sync:**\n"
                "1. Mint a fresh `aas_et` token locally on your home PC.\n"
                "2. Update `GKEEP_MASTER_TOKEN` in GitHub Secrets.\n"
                "3. Run **MealSync Keep & Sheet Sync** manually in GitHub Actions."
            )
        return None


def save_keep_state(keep: gkeepapi.Keep):
    try:
        state = keep.dump()
        with open(KEEP_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
        print("[KEEP] Saved incremental Keep state cache.")
    except Exception as exc:
        print(f"[WARN] Failed to save Keep state cache: {exc}")


def find_note_by_title(keep: gkeepapi.Keep, title: str):
    for note in keep.all():
        if not note.trashed and not note.archived and (note.title or "").strip().lower() == title.lower():
            return note
    return None


def extract_urls_from_meal_ideas(keep: gkeepapi.Keep) -> tuple[list[str], object]:
    note = find_note_by_title(keep, MEAL_IDEAS_TITLE)
    if not note:
        print(f"[KEEP] '{MEAL_IDEAS_TITLE}' note not found.")
        return [], None

    urls = []
    if isinstance(note, gkeepapi.node.List):
        for item in note.unchecked:
            found = re.findall(r"https?://[^\s<>\"']+", item.text or "")
            urls.extend(found)
    else:
        found = re.findall(r"https?://[^\s<>\"']+", note.text or "")
        urls.extend(found)

    # Deduplicate preserving order
    seen = set()
    unique_urls = []
    for u in urls:
        clean_u = u.rstrip(".,);]")
        if clean_u not in seen:
            seen.add(clean_u)
            unique_urls.append(clean_u)

    return unique_urls, note


def clear_processed_urls_from_meal_ideas(note, processed_urls: set[str]):
    if not note or not processed_urls:
        return
    if isinstance(note, gkeepapi.node.List):
        for item in note.unchecked:
            if any(u in (item.text or "") for u in processed_urls):
                item.checked = True
    else:
        lines = (note.text or "").splitlines()
        remaining = [line for line in lines if not any(u in line for u in processed_urls)]
        note.text = "\n".join(remaining).strip()


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------
def main():
    print(f"[START] MealSync pipeline started (trigger={TRIGGER_SOURCE})")
    gc = get_gspread_client()
    spreadsheet = gc.open_by_key(SPREADSHEET_ID)
    recipes_ws, settings_ws = ensure_sheets_and_headers(spreadsheet)
    current_settings = read_settings(settings_ws)

    gemini_client = genai.Client(api_key=GEMINI_API_KEY)

    # 1. Read existing Sheet records first (zero Keep dependency)
    all_records = recipes_ws.get_all_records()
    existing_urls = {str(r.get("URL", "")).strip(): idx + 2 for idx, r in enumerate(all_records) if r.get("URL")}
    queued_rows = [
        (idx + 2, r)
        for idx, r in enumerate(all_records)
        if str(r.get("Status", "")).strip().lower() == "queued"
    ]

    # 2. Decide whether we even need to touch Google Keep right now
    # Authenticate Keep if:
    # - There are Queued rows to push to Shopping List, OR
    # - Trigger is manual (workflow_dispatch) or repository_dispatch, OR
    # - Scheduled check (we still check Meal Ideas unless circuit breaker is tripped)
    keep = connect_keep(settings_ws, current_settings)
    meal_ideas_note = None
    keep_urls = []

    if keep:
        keep_urls, meal_ideas_note = extract_urls_from_meal_ideas(keep)
        print(f"[KEEP] Found {len(keep_urls)} URL(s) in '{MEAL_IDEAS_TITLE}'.")

    # 3. Add any brand-new URLs from Keep's Meal Ideas into the Sheet as Queued
    now_iso = datetime.now(timezone.utc).isoformat()
    newly_added_from_keep = set()

    for url in keep_urls:
        if url in existing_urls:
            row_num = existing_urls[url]
            recipes_ws.update_cell(row_num, 6, "Queued")
            newly_added_from_keep.add(url)
        else:
            rec_id = "rec_" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
            new_row = [rec_id, "", url, "", "Dinner", "Queued", "[]", now_iso, "", 0, "", ""]
            recipes_ws.append_row(new_row)
            newly_added_from_keep.add(url)

    # Refresh Sheet records after adding any Keep URLs
    if newly_added_from_keep:
        all_records = recipes_ws.get_all_records()
        queued_rows = [
            (idx + 2, r)
            for idx, r in enumerate(all_records)
            if str(r.get("Status", "")).strip().lower() == "queued"
        ]

    if not queued_rows:
        print("[DONE] No queued recipes to process.")
        if keep:
            save_keep_state(keep)
        return

    # 4. Scrape & parse any Queued rows missing Ingredients_JSON (Persisted to Sheet BEFORE Keep write!)
    combined_ingredients = []
    processed_titles = []
    processed_urls_for_keep_cleanup = set()

    for row_num, rec in queued_rows:
        url = str(rec.get("URL", "")).strip()
        title = str(rec.get("Title", "")).strip()
        raw_ing_json = str(rec.get("Ingredients_JSON", "")).strip()

        try:
            ingredients = json.loads(raw_ing_json) if raw_ing_json else []
        except Exception:
            ingredients = []

        if url and not ingredients:
            print(f"[SCRAPE] Scraping & parsing: {url}")
            try:
                scraped = scrape_recipe_page(url)
                parsed = gemini_parse_single_recipe(gemini_client, url, scraped)
                title = parsed["title"]
                ingredients = parsed["ingredients"]

                # Persist immediately to Google Sheet
                recipes_ws.update_cell(row_num, 2, title)
                if parsed["image_url"] and not rec.get("Image_URL"):
                    recipes_ws.update_cell(row_num, 4, parsed["image_url"])
                if not rec.get("Category"):
                    recipes_ws.update_cell(row_num, 5, parsed["category"])
                recipes_ws.update_cell(row_num, 7, json.dumps(ingredients))
            except Exception as exc:
                print(f"[ERROR] Failed scraping {url}: {exc}")
                traceback.print_exc()
                continue

        if ingredients:
            combined_ingredients.extend(ingredients)
            processed_titles.append(title or url)
            if url in newly_added_from_keep:
                processed_urls_for_keep_cleanup.add(url)

    if not combined_ingredients:
        print("[WARN] Queued recipes had no extractable ingredients.")
        if keep:
            save_keep_state(keep)
        return

    # 5. Consolidate & sort ingredients via Gemini (Single API call)
    shopping_items = gemini_consolidate_shopping_list(gemini_client, combined_ingredients)
    print(f"[GEMINI] Consolidated {len(combined_ingredients)} raw lines into {len(shopping_items)} H-E-B sorted items.")

    # 6. Push to Google Keep Shopping List (Only if Keep is authenticated)
    if not keep:
        print("[HOLD] Keep is offline/expired. Scraped recipes are safely stored as 'Queued' in Google Sheets.")
        return

    shopping_note = find_note_by_title(keep, SHOPPING_LIST_TITLE)
    if not shopping_note:
        print(f"[ERROR] Could not find shared Keep list '{SHOPPING_LIST_TITLE}'.")
        return

    if not isinstance(shopping_note, gkeepapi.node.List):
        print(f"[ERROR] '{SHOPPING_LIST_TITLE}' in Keep must be a checklist (List note).")
        return

    # Idempotency check: skip items already present in unchecked Shopping List
    existing_unchecked = {
        re.sub(r"\s+", " ", (item.text or "").strip().lower())
        for item in shopping_note.unchecked
    }

    added_count = 0
    for item_text in shopping_items:
        norm = re.sub(r"\s+", " ", item_text.strip().lower())
        if norm and norm not in existing_unchecked:
            shopping_note.add(item_text, False)
            existing_unchecked.add(norm)
            added_count += 1

    # Check off processed URLs in Meal Ideas
    clear_processed_urls_from_meal_ideas(meal_ideas_note, processed_urls_for_keep_cleanup)

    # Commit all Keep changes in a single sync call & persist cache
    keep.sync()
    save_keep_state(keep)
    print(f"[KEEP] Added {added_count} new item(s) to '{SHOPPING_LIST_TITLE}'.")

    # 7. Mark Queued rows in Google Sheet as Ready & record Keep_Synced_At
    synced_ts = datetime.now(timezone.utc).isoformat()
    for row_num, rec in queued_rows:
        recipes_ws.update_cell(row_num, 6, "Ready")
        recipes_ws.update_cell(row_num, 12, synced_ts)

    # 8. Send Discord summary if enabled
    notify_manual = current_settings.get("Notify_Manual_Sync", "true").lower() == "true"
    if TRIGGER_SOURCE != "repository_dispatch" or notify_manual:
        recipe_bullets = "\n".join(f"• {t}" for t in processed_titles)
        send_discord_message(
            f"🛒 **MealSync Added {added_count} Item(s) to Shopping List**\n"
            f"{recipe_bullets}\n\n"
            f"Open **[MealSync]({REPO_URL})**"
        )

    print("[DONE] MealSync run completed cleanly.")


if __name__ == "__main__":
    main()
