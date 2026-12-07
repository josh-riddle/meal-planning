import os
import requests

PWA_URL = "https://josh-riddle.github.io/meal-planning/"


def main():
    apps_script_url = os.environ["APPS_SCRIPT_URL"].strip()
    discord_webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    if not discord_webhook_url:
        print("No DISCORD_WEBHOOK_URL configured; skipping reminder.")
        return

    resp = requests.get(apps_script_url, params={"action": "list"}, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script error: {data.get('error')}")

    settings = data.get("settings", {})
    if not settings.get("discord_saturday_reminder", True):
        print("Saturday reminder disabled in MealSync Settings; skipping.")
        return

    recipes = data.get("recipes", [])
    queued = [r for r in recipes if r.get("Status") == "Queued"]

    if queued:
        queued_lines = "\n".join(f"• **{r.get('Title', 'Untitled')}**" for r in queued)
        desc = (
            f"Tomorrow morning's Wooded Acres H-E-B grocery sync runs at **8:00 AM**.\n\n"
            f"**Currently Queued ({len(queued)}):**\n{queued_lines}\n\n"
            f"Open [MealSync]({PWA_URL}) to add or adjust anything tonight!"
        )
    else:
        desc = (
            f"Tomorrow morning's Wooded Acres H-E-B grocery sync runs at **8:00 AM**, "
            f"and you don't have any meals queued yet!\n\n"
            f"Open [MealSync]({PWA_URL}) (or drop links in Keep's **Meal Ideas** list) tonight."
        )

    embed = {
        "title": "⏰ MealSync Saturday Evening Check-In",
        "url": PWA_URL,
        "description": desc,
        "color": 16098851,
        "footer": {"text": "Manage alerts anytime via the ⚙️ icon in MealSync"},
    }

    r = requests.post(discord_webhook_url, json={"embeds": [embed]}, timeout=15)
    r.raise_for_status()
    print("Sent Saturday evening Discord reminder.")


if __name__ == "__main__":
    main()
