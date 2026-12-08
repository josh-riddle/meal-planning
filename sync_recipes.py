import os
import re
import json
import hashlib
from datetime import date
from dataclasses import dataclass, asdict
from typing import List, Dict, Optional, Tuple

import requests
from bs4 import BeautifulSoup
import gkeepapi
from google import genai
from google.genai import types

# ==============================================================================
# Configuration & Constants
# ==============================================================================
KEEP_DEVICE_ID = "a4f89c2e71b305d9"  # Must match mint_token.py
KEEP_STATE_FILE = ".keep_session_cache.json"
MEAL_IDEAS_NOTE_TITLE = "Meal Ideas"
SHOPPING_LIST_NOTE_TITLE = "Shopping List"
PWA_URL = "https://josh-riddle.github.io/meal-planning/"

URL_REGEX = re.compile(r"https?://[^\s<>\"'\)\]]+")

ALLOWED_CATEGORIES = [
    "Chicken",
    "Beef",
    "Pork",
    "Seafood",
    "Vegetarian",
    "Pasta",
    "Soup & Stew",
    "Mexican",
    "Asian",
    "Breakfast",
    "Sides & Salads",
    "Dessert",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


@dataclass
class ParsedRecipe:
    Recipe_ID: str
    Title: str
    URL: str
    Image_URL: str
    Prep_Time: str
    Ingredients_JSON: List[str]
    Instructions_JSON: List[str]
    Status: str = "Planned"
    Last_Planned_Date: str = ""
    Categories: str = ""


def make_recipe_id(url: str) -> str:
    clean = url.strip().lower()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]


def infer_categories_from_text(title: str, ingredients: List[str]) -> str:
    haystack = f"{title} {' '.join(ingredients)}".lower()
    tags: List[str] = []
    rules = [
        ("Chicken", r"\b(chicken|turkey)\b"),
        ("Beef", r"\b(beef|steak|sirloin|brisket|meatball)\b"),
        ("Pork", r"\b(pork|bacon|sausage|ham|carnitas)\b"),
        ("Seafood", r"\b(salmon|shrimp|fish|tuna|tilapia|cod|crab)\b"),
        ("Pasta", r"\b(pasta|spaghetti|penne|lasagna|noodle|macaroni|fettuccine|orzo)\b"),
        ("Soup & Stew", r"\b(soup|stew|chili|chowder|broth)\b"),
        ("Mexican", r"\b(taco|enchilada|fajita|burrito|quesadilla|salsa|tortilla)\b"),
        ("Asian", r"\b(mongolian|teriyaki|soy sauce|ginger|stir fry|stir-fry|ramen|curry|sesame)\b"),
        ("Breakfast", r"\b(pancake|waffle|omelet|oatmeal|french toast|breakfast)\b"),
        ("Sides & Salads", r"\b(salad|slaw|roasted veggies|side dish)\b"),
        ("Dessert", r"\b(cookie|brownie|cake|pie|cobbler|dessert)\b"),
    ]
    for label, pattern in rules:
        if re.search(pattern, haystack):
            tags.append(label)
    if not tags and haystack.strip():
        tags.append("Vegetarian")
    return ", ".join(tags[:3])


# ==============================================================================
# 1. Google Keep Helpers (With Session State Caching & Expiry Alert)
# ==============================================================================
def send_discord_token_expired(webhook_url: str, err_msg: str) -> None:
    if not webhook_url:
        return
    embed = {
        "title": "⚠️ MealSync Google Keep Session Expired",
        "url": PWA_URL,
        "description": (
            f"Google signed out the Keep sync session (`{err_msg}`).\n\n"
            f"Open **[MealSync]({PWA_URL}) → ⚙️ Settings → Reconnect Keep** for a 1-tap refresh!"
        ),
        "color": 15158332,  # Red
    }
    try:
        requests.post(webhook_url, json={"embeds": [embed]}, timeout=15)
    except Exception as exc:
        print(f"[Discord] Failed to send expiry alert: {exc}")


def login_keep(discord_webhook_url: str) -> gkeepapi.Keep:
    email = os.environ["GOOGLE_EMAIL"].strip()
    master_token = os.environ["GKEEP_MASTER_TOKEN"].strip()

    keep = gkeepapi.Keep()
    resumed = False

    # 1. Try resuming cached Keep session first to avoid triggering OAuth sign-in logs
    if os.path.exists(KEEP_STATE_FILE):
        try:
            with open(KEEP_STATE_FILE, "r", encoding="utf-8") as f:
                cached_state = json.load(f)
            keep.resume(email, master_token, state=cached_state, device_id=KEEP_DEVICE_ID)
            keep.sync()
            resumed = True
            print("Resumed cached Google Keep session cleanly.")
        except Exception as exc:
            print(f"[Keep Cache] Cached session resume failed ({exc}); falling back to authenticate...")
            keep = gkeepapi.Keep()

    # 2. Fall back to master token authentication if no valid cache exists
    if not resumed:
        try:
            keep.authenticate(email, master_token, device_id=KEEP_DEVICE_ID)
            keep.sync()
            print("Authenticated Google Keep with master token.")
        except Exception as exc:
            send_discord_token_expired(discord_webhook_url, str(exc))
            raise

    # 3. Save updated session state for GitHub Actions cache
    try:
        with open(KEEP_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(keep.dump(), f)
    except Exception as exc:
        print(f"[Keep Cache] Could not write session cache: {exc}")

    return keep


def find_or_create_list(keep: gkeepapi.Keep, title: str) -> gkeepapi.node.List:
    for note in keep.all():
        if not note.trashed and note.title.strip().lower() == title.strip().lower():
            if isinstance(note, gkeepapi.node.List):
                return note
    return keep.createList(title, [])


def get_unchecked_meal_idea_links(
    meal_ideas_list: gkeepapi.node.List,
) -> List[Tuple[str, gkeepapi.node.ListItem]]:
    results = []
    for item in meal_ideas_list.items:
        if item.checked:
            continue
        match = URL_REGEX.search(item.text or "")
        if match:
            results.append((match.group(0), item))
    return results


# ==============================================================================
# 2. Recipe Scraping (Schema.org JSON-LD -> Jina Reader + Gemini Fallback)
# ==============================================================================
def _parse_iso_duration(iso_str: Optional[str]) -> str:
    if not iso_str or not isinstance(iso_str, str):
        return ""
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso_str.strip())
    if not match:
        return iso_str
    hours, mins = match.groups()
    parts = []
    if hours:
        parts.append(f"{hours} hr")
    if mins:
        parts.append(f"{mins} min")
    return " ".join(parts)


def _extract_image_url(image_field) -> str:
    if isinstance(image_field, str):
        return image_field
    if isinstance(image_field, list) and image_field:
        first = image_field[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            return first.get("url", "")
    if isinstance(image_field, dict):
        return image_field.get("url", "")
    return ""


def _extract_instructions(inst_field) -> List[str]:
    steps: List[str] = []
    if isinstance(inst_field, str):
        return [s.strip() for s in inst_field.split("\n") if s.strip()]
    if isinstance(inst_field, list):
        for entry in inst_field:
            if isinstance(entry, str) and entry.strip():
                steps.append(entry.strip())
            elif isinstance(entry, dict):
                if entry.get("@type") == "HowToSection" and "itemListElement" in entry:
                    steps.extend(_extract_instructions(entry["itemListElement"]))
                else:
                    txt = entry.get("text") or entry.get("name") or ""
                    if txt.strip():
                        steps.append(BeautifulSoup(txt, "html.parser").get_text(" ", strip=True))
    return steps


def _find_recipe_schema(data) -> Optional[dict]:
    if isinstance(data, dict):
        schema_type = data.get("@type", "")
        if isinstance(schema_type, list) and "Recipe" in schema_type:
            return data
        if schema_type == "Recipe":
            return data
        if "@graph" in data and isinstance(data["@graph"], list):
            for node in data["@graph"]:
                found = _find_recipe_schema(node)
                if found:
                    return found
    elif isinstance(data, list):
        for item in data:
            found = _find_recipe_schema(item)
            if found:
                return found
    return None


def scrape_recipe_via_jina_and_gemini(url: str, gemini_client: genai.Client) -> Optional[ParsedRecipe]:
    jina_url = f"https://r.jina.ai/{url}"
    try:
        resp = requests.get(jina_url, headers={"Accept": "text/plain"}, timeout=25)
        resp.raise_for_status()
        markdown_text = resp.text[:35000]
    except Exception as exc:
        print(f"[Jina Fallback] Failed to fetch {url}: {exc}")
        return None

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "title": types.Schema(type=types.Type.STRING),
            "image_url": types.Schema(type=types.Type.STRING),
            "prep_time": types.Schema(type=types.Type.STRING),
            "ingredients": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
            ),
            "instructions": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
            ),
            "categories": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
            ),
        },
        required=["title", "image_url", "prep_time", "ingredients", "instructions", "categories"],
    )

    prompt = f"""Extract the recipe details from the webpage markdown below.
Pick 1 to 3 relevant categories ONLY from: {', '.join(ALLOWED_CATEGORIES)}.

URL: {url}
Webpage Markdown:
{markdown_text}
"""

    try:
        ai_resp = gemini_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                temperature=0.1,
            ),
        )
        extracted = json.loads(ai_resp.text)
        ingredients = [str(i).strip() for i in extracted.get("ingredients", []) if str(i).strip()]
        if not ingredients:
            return None

        title = extracted.get("title") or url
        raw_cats = [c for c in extracted.get("categories", []) if c in ALLOWED_CATEGORIES]
        cats_str = ", ".join(raw_cats[:3]) if raw_cats else infer_categories_from_text(title, ingredients)

        return ParsedRecipe(
            Recipe_ID=make_recipe_id(url),
            Title=title,
            URL=url,
            Image_URL=extracted.get("image_url") or "",
            Prep_Time=extracted.get("prep_time") or "",
            Ingredients_JSON=ingredients,
            Instructions_JSON=[str(s).strip() for s in extracted.get("instructions", []) if str(s).strip()],
            Status="Planned",
            Last_Planned_Date=date.today().isoformat(),
            Categories=cats_str,
        )
    except Exception as exc:
        print(f"[Jina + Gemini] Extraction error for {url}: {exc}")
        return None


def scrape_recipe(url: str, gemini_client: genai.Client) -> Optional[ParsedRecipe]:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except Exception as exc:
        print(f"[Scraper] Direct fetch failed for {url} ({exc}). Trying Jina Reader fallback...")
        return scrape_recipe_via_jina_and_gemini(url, gemini_client)

    soup = BeautifulSoup(resp.text, "html.parser")

    for script in soup.find_all("script", type="application/ld+json"):
        if not script.string:
            continue
        try:
            parsed_json = json.loads(script.string)
            recipe_node = _find_recipe_schema(parsed_json)
            if recipe_node:
                title = BeautifulSoup(
                    str(recipe_node.get("name", "Untitled Recipe")), "html.parser"
                ).get_text(strip=True)
                raw_ingredients = recipe_node.get("recipeIngredient") or []
                ingredients = [
                    BeautifulSoup(str(i), "html.parser").get_text(" ", strip=True)
                    for i in raw_ingredients
                    if str(i).strip()
                ]
                instructions = _extract_instructions(recipe_node.get("recipeInstructions"))
                prep_time = _parse_iso_duration(
                    recipe_node.get("totalTime") or recipe_node.get("prepTime")
                )
                image_url = _extract_image_url(recipe_node.get("image"))

                if ingredients:
                    return ParsedRecipe(
                        Recipe_ID=make_recipe_id(url),
                        Title=title,
                        URL=url,
                        Image_URL=image_url,
                        Prep_Time=prep_time,
                        Ingredients_JSON=ingredients,
                        Instructions_JSON=instructions,
                        Status="Planned",
                        Last_Planned_Date=date.today().isoformat(),
                        Categories=infer_categories_from_text(title, ingredients),
                    )
        except (json.JSONDecodeError, TypeError):
            continue

    print(f"[Scraper] No JSON-LD found on {url}. Trying Jina Reader fallback...")
    return scrape_recipe_via_jina_and_gemini(url, gemini_client)


# ==============================================================================
# 3. Gemini True Quantity Merging & Wooded Acres H-E-B Aisle Sorting
# ==============================================================================
def merge_and_sort_grocery_list(
    gemini_client: genai.Client,
    new_ingredients: List[str],
    existing_keep_items: List[Tuple[str, str]],
) -> Dict:
    if not new_ingredients and not existing_keep_items:
        return {"updates": [], "new_items": [], "sorted_all_items": []}

    schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "updates": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "item_id": types.Schema(type=types.Type.STRING),
                        "updated_text": types.Schema(type=types.Type.STRING),
                    },
                    required=["item_id", "updated_text"],
                ),
            ),
            "new_items": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
            ),
            "sorted_all_items": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
            ),
        },
        required=["updates", "new_items", "sorted_all_items"],
    )

    existing_formatted = [
        {"item_id": item_id, "text": text} for item_id, text in existing_keep_items
    ]

    prompt = f"""You are a smart kitchen and grocery assistant shopping at the Wooded Acres H-E-B in Waco, TX (1821 S Valley Mills Dr).

Tasks:
1. Combine and sum identical/overlapping ingredients from the New Recipe Ingredients list (e.g., "1/2 cup diced onion" + "1/4 cup chopped onion" -> "1 whole yellow onion").
2. TRUE QUANTITY MERGING WITH EXISTING LIST:
   - Compare against the Existing Unchecked Keep Items below.
   - If an ingredient is already on the Keep list with a quantity (e.g. Keep has "1 lb ground beef" and recipes need "1.5 lbs ground beef"), add an entry to `updates` with that `item_id` and `updated_text` = "2.5 lbs ground beef".
   - If an ingredient is already on the Keep list WITHOUT a quantity (e.g. Keep has "Chicken breasts" and a recipe needs "4 chicken breasts"), update it to "4 chicken breasts".
   - If an ingredient is a pantry staple without units (e.g. "Salt", "Black pepper", "Olive oil") that is already on the Keep list, do NOT duplicate it and do NOT add to `new_items`.
   - Any ingredient not already on the Keep list goes into `new_items` in clean, concise title-case format (e.g., "2 lbs boneless skinless chicken breasts").
3. WOODED ACRES H-E-B AISLE ORDER (`sorted_all_items`):
   - Output EVERY final item (all untouched existing Keep items + all `updated_text` items + all `new_items`) sorted in the exact order a shopper walks the Wooded Acres H-E-B from entrance to checkout:
     1) Fresh Produce & Floral (front-right entrance)
     2) Bakery, Tortillas & Deli (right perimeter)
     3) Fresh Meat Market & Seafood (back-right / rear wall)
     4) Center Aisles: Pasta, Rice, Grains, Canned Goods, Broth & Beans
     5) Center Aisles: Condiments, Sauces, Oils, Spices & Baking
     6) Snacks, Chips, Cereal, Coffee & Beverages
     7) Dairy, Eggs, Shredded Cheese, Butter & Refrigerated (left perimeter)
     8) Frozen Foods (far-left freezer aisles before checkout)
     9) Non-food / Household / Other

Existing Unchecked Keep Items:
{json.dumps(existing_formatted, indent=2)}

New Recipe Ingredients to Add:
{json.dumps(new_ingredients, indent=2)}
"""

    response = gemini_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.1,
        ),
    )

    return json.loads(response.text)


# ==============================================================================
# 4. Apps Script / Google Sheets & Discord Helpers
# ==============================================================================
def fetch_queued_and_settings(apps_script_url: str) -> Tuple[List[dict], dict]:
    resp = requests.get(
        apps_script_url,
        params={"action": "list", "status": "Queued"},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script GET error: {data.get('error')}")
    return data.get("recipes", []), data.get("settings", {})


def upsert_recipes_to_sheet(apps_script_url: str, recipes_payload: List[dict]) -> None:
    if not recipes_payload:
        return
    resp = requests.post(
        apps_script_url,
        json={"action": "upsert_recipes", "recipes": recipes_payload},
        timeout=25,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script POST error: {data.get('error')}")


def send_discord_sync_summary(
    webhook_url: str,
    synced_titles: List[str],
    added_count: int,
    updated_count: int,
    is_scheduled: bool,
) -> None:
    if not webhook_url:
        return

    heading = (
        "🛒 Weekly Sunday Grocery Sync Complete!"
        if is_scheduled
        else "🛒 MealSync Batch Added to Shopping List!"
    )

    meals_text = (
        "\n".join(f"• **{t}**" for t in synced_titles)
        if synced_titles
        else "• No new meals queued (existing list sorted for Wooded Acres H-E-B)"
    )

    embed = {
        "title": heading,
        "url": PWA_URL,
        "color": 16098851,
        "fields": [
            {"name": "Meals Moved On Deck", "value": meals_text, "inline": False},
            {
                "name": "Wooded Acres H-E-B Shopping List",
                "value": f"**{added_count}** new item(s) added • **{updated_count}** quantity total(s) updated",
                "inline": False,
            },
        ],
        "footer": {"text": "MealSync • Open app for Cooking Mode"},
    }

    try:
        resp = requests.post(webhook_url, json={"embeds": [embed]}, timeout=15)
        resp.raise_for_status()
        print("Sent Discord sync summary.")
    except Exception as exc:
        print(f"[Discord] Failed to send summary: {exc}")


# ==============================================================================
# 5. Main Orchestration Pipeline
# ==============================================================================
def main():
    apps_script_url = os.environ["APPS_SCRIPT_URL"].strip()
    gemini_api_key = os.environ["GEMINI_API_KEY"].strip()
    discord_webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    is_scheduled = event_name == "schedule"

    # A. Check Google Sheet FIRST (avoids unnecessary Google Keep calls on empty manual triggers)
    queued_sheet_rows, settings = fetch_queued_and_settings(apps_script_url)
    print(f"Found {len(queued_sheet_rows)} 'Queued' recipe(s) in Google Sheet.")

    if not is_scheduled and not queued_sheet_rows:
        print("Manual trigger with 0 queued recipes in Sheet — skipping Google Keep connection.")
        return

    gemini_client = genai.Client(api_key=gemini_api_key)
    keep = login_keep(discord_webhook_url)

    meal_ideas_list = find_or_create_list(keep, MEAL_IDEAS_NOTE_TITLE)
    shopping_list = find_or_create_list(keep, SHOPPING_LIST_NOTE_TITLE)

    # B. Gather new URLs from Google Keep "Meal Ideas"
    keep_links = get_unchecked_meal_idea_links(meal_ideas_list)
    print(f"Found {len(keep_links)} unchecked link(s) in Keep '{MEAL_IDEAS_NOTE_TITLE}'.")

    all_new_ingredients: List[str] = []
    sheet_upserts: List[dict] = []
    processed_keep_items: List[gkeepapi.node.ListItem] = []

    for url, keep_item in keep_links:
        print(f"Scraping Keep recipe: {url}")
        parsed = scrape_recipe(url, gemini_client)
        if parsed:
            all_new_ingredients.extend(parsed.Ingredients_JSON)
            sheet_upserts.append(asdict(parsed))
        else:
            fallback = ParsedRecipe(
                Recipe_ID=make_recipe_id(url),
                Title=url,
                URL=url,
                Image_URL="",
                Prep_Time="",
                Ingredients_JSON=[],
                Instructions_JSON=[],
                Status="Planned",
                Last_Planned_Date=date.today().isoformat(),
                Categories="",
            )
            sheet_upserts.append(asdict(fallback))
        processed_keep_items.append(keep_item)

    for row in queued_sheet_rows:
        ingredients = row.get("Ingredients_JSON") or []
        url = (row.get("URL") or "").strip()

        if not ingredients and url:
            print(f"Scraping newly queued PWA URL: {url}")
            parsed = scrape_recipe(url, gemini_client)
            if parsed:
                parsed.Recipe_ID = str(row.get("Recipe_ID") or parsed.Recipe_ID)
                parsed.Is_Favorite = bool(row.get("Is_Favorite", False))
                all_new_ingredients.extend(parsed.Ingredients_JSON)
                sheet_upserts.append(asdict(parsed))
                continue

        all_new_ingredients.extend(ingredients)
        updated_row = dict(row)
        updated_row["Status"] = "Planned"
        updated_row["Last_Planned_Date"] = date.today().isoformat()
        if not updated_row.get("Categories"):
            updated_row["Categories"] = infer_categories_from_text(
                updated_row.get("Title", ""), ingredients
            )
        updated_row.pop("_rowIndex", None)
        sheet_upserts.append(updated_row)

    # C. Merge quantities with existing Keep items & sort by Wooded Acres H-E-B layout
    existing_unchecked_items = [
        (item.id, item.text.strip())
        for item in shopping_list.items
        if not item.checked and item.text.strip()
    ]

    added_count = 0
    updated_count = 0

    if all_new_ingredients:
        print("Merging quantities & sorting for Wooded Acres H-E-B via Gemini...")
        result = merge_and_sort_grocery_list(
            gemini_client,
            all_new_ingredients,
            existing_unchecked_items,
        )

        updates_map = {
            u["item_id"]: u["updated_text"].strip()
            for u in result.get("updates", [])
            if u.get("item_id") and u.get("updated_text")
        }
        for item in shopping_list.items:
            if not item.checked and item.id in updates_map:
                print(f"  Updating Keep item: '{item.text}' -> '{updates_map[item.id]}'")
                item.text = updates_map[item.id]
                updated_count += 1

        for new_item_text in result.get("new_items", []):
            clean_text = new_item_text.strip()
            if clean_text:
                print(f"  Adding Keep item: '{clean_text}'")
                shopping_list.add(clean_text, False)
                added_count += 1

        sorted_order = [s.strip().lower() for s in result.get("sorted_all_items", []) if s.strip()]
        if sorted_order:
            def aisle_rank(list_item: gkeepapi.node.ListItem) -> int:
                txt = list_item.text.strip().lower()
                if txt in sorted_order:
                    return sorted_order.index(txt)
                for idx, candidate in enumerate(sorted_order):
                    if txt in candidate or candidate in txt:
                        return idx
                return len(sorted_order) + 100

            unchecked_now = [i for i in shopping_list.items if not i.checked]
            unchecked_now.sort(key=aisle_rank)
            base_sort = 9000000
            for idx, list_item in enumerate(unchecked_now):
                list_item.sort = base_sort - (idx * 1000)

    # D. Check off processed links in Google Keep "Meal Ideas"
    for keep_item in processed_keep_items:
        keep_item.checked = True

    # E. Sync Keep changes & update Google Sheet
    keep.sync()
    upsert_recipes_to_sheet(apps_script_url, sheet_upserts)
    print(f"Sync complete! Upserted {len(sheet_upserts)} recipe(s) to Google Sheet.")

    # F. Send Discord Notification if enabled in Settings
    should_notify = (
        settings.get("discord_sunday_summary", True)
        if is_scheduled
        else settings.get("discord_manual_sync", False)
    )
    if discord_webhook_url and should_notify:
        synced_titles = [r.get("Title", "Untitled") for r in sheet_upserts]
        send_discord_sync_summary(
            discord_webhook_url,
            synced_titles,
            added_count,
            updated_count,
            is_scheduled,
        )


if __name__ == "__main__":
    main()
