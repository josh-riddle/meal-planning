import hashlib
import json
import os
import re
from datetime import date
from typing import List
import gkeepapi
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# Environment Variables (from GitHub Secrets)
GOOGLE_EMAIL = os.environ["GOOGLE_EMAIL"]
GKEEP_MASTER_TOKEN = os.environ["GKEEP_MASTER_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
APPS_SCRIPT_URL = os.environ["APPS_SCRIPT_URL"]
APPS_SCRIPT_SECRET = os.environ.get("APPS_SCRIPT_SECRET", "")

MEAL_IDEAS_TITLE = os.environ.get("MEAL_IDEAS_TITLE", "Meal Ideas")
SHOPPING_LIST_TITLE = os.environ.get("SHOPPING_LIST_TITLE", "Shopping List")
CHECK_PROCESSED_RECIPES = os.environ.get("CHECK_PROCESSED_RECIPES", "true").lower() == "true"
KEEP_DEVICE_ID = os.environ.get("KEEP_DEVICE_ID", "0123456789abcdef")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}


class ParsedRecipe(BaseModel):
    title: str = Field(description="Clean recipe title")
    prep_time: str = Field(description="Total or prep time, e.g. '35 mins', or empty string if unknown")
    image_url: str = Field(
        description="Direct URL (https://...) of the main finished dish photo from the page links, or empty string if none found"
    )
    ingredients: List[str] = Field(description="List of ingredients with quantities")
    instructions: List[str] = Field(description="Ordered list of cooking steps")


class ShoppingDelta(BaseModel):
    new_items: List[str] = Field(
        description=(
            "Net-new shopping list items with consolidated quantities and clean formatting "
            "(e.g., '2 lbs 97% lean ground beef', '4 cloves garlic'). Exclude items already "
            "present on the existing shopping list."
        )
    )


def make_recipe_id(url: str) -> str:
    return hashlib.sha256(url.strip().lower().encode("utf-8")).hexdigest()[:12]


def find_note_by_title(keep: gkeepapi.Keep, title: str):
    matches = [
        n for n in keep.find(query=title)
        if n.title.strip().lower() == title.strip().lower() and not n.trashed and not n.archived
    ]
    if not matches:
        raise ValueError(f"Could not find active Keep note/list titled '{title}'.")
    return matches[0]


def extract_urls_from_keep_node(node) -> tuple[list[str], list]:
    url_pattern = re.compile(r"https?://[^\s<>\"')]+")
    urls = []
    processed_items = []

    if isinstance(node, gkeepapi.node.List):
        for item in node.unchecked:
            found = url_pattern.findall(item.text)
            if found:
                urls.extend(found)
                processed_items.append(item)
    else:
        for line in node.text.splitlines():
            found = url_pattern.findall(line)
            if found:
                urls.extend(found)

    return list(dict.fromkeys(urls)), processed_items


def parse_iso_duration(iso_str: str) -> str:
    if not iso_str or not isinstance(iso_str, str):
        return ""
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso_str)
    if not match:
        return iso_str
    hours, mins = match.groups()
    parts = []
    if hours:
        parts.append(f"{hours} hr")
    if mins:
        parts.append(f"{mins} min")
    return " ".join(parts)


def flatten_instructions(raw_instructions) -> list[str]:
    steps = []
    if isinstance(raw_instructions, str):
        return [s.strip() for s in raw_instructions.splitlines() if s.strip()]
    if isinstance(raw_instructions, list):
        for entry in raw_instructions:
            if isinstance(entry, str) and entry.strip():
                steps.append(entry.strip())
            elif isinstance(entry, dict):
                if entry.get("text"):
                    steps.append(str(entry["text"]).strip())
                elif isinstance(entry.get("itemListElement"), list):
                    steps.extend(flatten_instructions(entry["itemListElement"]))
    return steps


def extract_image_url(raw_image) -> str:
    if isinstance(raw_image, str):
        return raw_image
    if isinstance(raw_image, list) and raw_image:
        return extract_image_url(raw_image[0])
    if isinstance(raw_image, dict):
        return str(raw_image.get("url", ""))
    return ""


def scrape_full_recipe(url: str, client: genai.Client) -> dict:
    """Scrapes recipe metadata, image, ingredients, and instructions via JSON-LD with Jina/Gemini fallback."""
    html_text = ""
    fallback_markdown = ""

    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        html_text = resp.text
    except Exception as exc:
        print(f"Direct fetch blocked/failed for {url} ({exc}), trying Jina Reader fallback...")
        try:
            jina_resp = requests.get(f"https://r.jina.ai/{url}", headers=HEADERS, timeout=25)
            jina_resp.raise_for_status()
            fallback_markdown = jina_resp.text[:12000]
        except Exception as jina_exc:
            print(f"Warning: Jina fallback also failed for {url}: {jina_exc}")
            return {
                "Recipe_ID": make_recipe_id(url),
                "Title": url,
                "URL": url,
                "Image_URL": "",
                "Prep_Time": "",
                "Ingredients_JSON": [],
                "Instructions_JSON": [],
                "Status": "Planned",
                "Last_Planned_Date": date.today().isoformat(),
            }

    og_image = ""
    if html_text:
        soup = BeautifulSoup(html_text, "html.parser")
        og_tag = soup.find("meta", property="og:image")
        if og_tag and og_tag.get("content"):
            og_image = og_tag["content"].strip()

        for script in soup.find_all("script", type="application/ld+json"):
            if not script.string:
                continue
            try:
                data = json.loads(script.string.strip())
            except json.JSONDecodeError:
                continue

            candidates = data if isinstance(data, list) else data.get("@graph", [data])
            for entry in candidates:
                if not isinstance(entry, dict):
                    continue
                raw_type = entry.get("@type", [])
                types_list = raw_type if isinstance(raw_type, list) else [raw_type]
                if "Recipe" in types_list and isinstance(entry.get("recipeIngredient"), list):
                    ingredients = [str(i).strip() for i in entry["recipeIngredient"] if i]
                    instructions = flatten_instructions(entry.get("recipeInstructions", []))
                    prep_time = parse_iso_duration(entry.get("totalTime") or entry.get("prepTime") or "")
                    image_url = extract_image_url(entry.get("image")) or og_image
                    title = str(entry.get("name") or (soup.title.string if soup.title else url)).strip()

                    return {
                        "Recipe_ID": make_recipe_id(url),
                        "Title": title,
                        "URL": url,
                        "Image_URL": image_url,
                        "Prep_Time": prep_time,
                        "Ingredients_JSON": ingredients,
                        "Instructions_JSON": instructions,
                        "Status": "Planned",
                        "Last_Planned_Date": date.today().isoformat(),
                    }

        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        fallback_markdown = " ".join(soup.get_text(separator=" ").split())[:8000]

    # Fallback: use Gemini to extract recipe structure + image URL from cleaned text or Jina Markdown
    fallback_resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=(
            "Extract the recipe title, prep/total time, main finished-dish image URL (from markdown image links "
            "or image URLs, ignoring icons/logos/avatars), ingredients list, and step-by-step instructions from "
            f"this recipe page:\n\n{fallback_markdown}"
        ),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ParsedRecipe,
            temperature=0.1,
        ),
    )
    parsed = ParsedRecipe.model_validate_json(fallback_resp.text)
    return {
        "Recipe_ID": make_recipe_id(url),
        "Title": parsed.title or url,
        "URL": url,
        "Image_URL": og_image or parsed.image_url,
        "Prep_Time": parsed.prep_time,
        "Ingredients_JSON": parsed.ingredients,
        "Instructions_JSON": parsed.instructions,
        "Status": "Planned",
        "Last_Planned_Date": date.today().isoformat(),
    }


def fetch_queued_recipes_from_sheet() -> list[dict]:
    params = {"action": "list", "status": "Queued"}
    if APPS_SCRIPT_SECRET:
        params["secret"] = APPS_SCRIPT_SECRET

    resp = requests.get(APPS_SCRIPT_URL, params=params, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script GET error: {data.get('error')}")
    return data.get("recipes", [])


def upsert_recipes_to_sheet(recipes: list[dict]):
    if not recipes:
        return
    payload = {"action": "upsert_recipes", "recipes": recipes}
    if APPS_SCRIPT_SECRET:
        payload["secret"] = APPS_SCRIPT_SECRET

    resp = requests.post(APPS_SCRIPT_URL, json=payload, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script POST error: {data.get('error')}")


def consolidate_with_gemini(
    client: genai.Client, recipes_to_sync: list[dict], existing_shopping_items: list[str]
) -> list[str]:
    recipe_payload = [
        {"title": r["Title"], "ingredients": r["Ingredients_JSON"]}
        for r in recipes_to_sync
        if r.get("Ingredients_JSON")
    ]
    if not recipe_payload:
        return []

    prompt = f"""
You are a grocery list consolidation assistant.

TASK:
1. Extract all ingredients and quantities from the provided recipes.
2. Combine identical or equivalent ingredients across all recipes and sum their quantities cleanly (e.g., "1 cup milk" + "0.5 cup milk" -> "1.5 cups milk"; "2 cloves garlic" + "3 cloves garlic" -> "5 cloves garlic").
3. Compare the consolidated ingredients against the EXISTING SHOPPING LIST below.
4. Omit any ingredient that is already present (unchecked) on the existing shopping list.
5. Exclude plain water, ice, or non-ingredient cooking instructions.
6. Return ONLY the net-new items to add, formatted cleanly as "<quantity> <unit> <ingredient>" (or "<ingredient>" if no quantity is specified).

EXISTING SHOPPING LIST (already on list - DO NOT DUPLICATE):
{json.dumps(existing_shopping_items, indent=2)}

RECIPES TO PROCESS:
{json.dumps(recipe_payload, indent=2)}
"""

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ShoppingDelta,
            temperature=0.1,
        ),
    )

    result = ShoppingDelta.model_validate_json(response.text)
    return [item.strip() for item in result.new_items if item.strip()]


def main():
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)

    keep = gkeepapi.Keep()
    keep.authenticate(GOOGLE_EMAIL, GKEEP_MASTER_TOKEN, device_id=KEEP_DEVICE_ID)
    keep.sync()

    meal_ideas_note = find_note_by_title(keep, MEAL_IDEAS_TITLE)
    shopping_list_note = find_note_by_title(keep, SHOPPING_LIST_TITLE)

    if not isinstance(shopping_list_note, gkeepapi.node.List):
        raise TypeError(f"'{SHOPPING_LIST_TITLE}' must be a Google Keep checklist.")

    # 1. Scrape any new URLs sitting in Keep's "Meal Ideas" note
    keep_urls, processed_checklist_items = extract_urls_from_keep_node(meal_ideas_note)
    newly_scraped = [scrape_full_recipe(u, gemini_client) for u in keep_urls]
    print(f"Scraped {len(newly_scraped)} new recipe(s) from Keep '{MEAL_IDEAS_TITLE}'.")

    # 2. Fetch any saved recipes queued in the PWA ("Status == Queued")
    pwa_queued = fetch_queued_recipes_from_sheet()
    print(f"Fetched {len(pwa_queued)} queued recipe(s) from Google Sheet.")

    # Merge both sources (avoiding duplicates if same URL was in both)
    combined_by_id = {}
    for r in pwa_queued + newly_scraped:
        r["Status"] = "Planned"
        r["Last_Planned_Date"] = date.today().isoformat()
        combined_by_id[r["Recipe_ID"]] = r

    all_recipes_to_sync = list(combined_by_id.values())
    if not all_recipes_to_sync:
        print("No new Keep links or PWA-queued recipes to sync. Exiting.")
        return

    # 3. Deduplicate against existing unchecked Keep Shopping List items
    existing_unchecked = [item.text.strip() for item in shopping_list_note.unchecked if item.text.strip()]
    net_new_items = consolidate_with_gemini(gemini_client, all_recipes_to_sync, existing_unchecked)
    print(f"Adding {len(net_new_items)} net-new item(s) to Keep '{SHOPPING_LIST_TITLE}': {net_new_items}")

    for item_text in net_new_items:
        shopping_list_note.add(item_text, checked=False)

    # 4. Check off processed links in Keep "Meal Ideas"
    if CHECK_PROCESSED_RECIPES and processed_checklist_items:
        for item in processed_checklist_items:
            item.checked = True

    keep.sync()

    # 5. Save/update all synced recipes as "Planned" in Google Sheets
    upsert_recipes_to_sheet(all_recipes_to_sync)
    print("Sync complete across Keep and Google Sheets.")


if __name__ == "__main__":
    main()
