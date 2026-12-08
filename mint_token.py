import os
import subprocess
import requests
import gpsoauth

# Fixed 16-hex-char device ID (must match sync_recipes.py)
KEEP_DEVICE_ID = "a4f89c2e71b305d9"
PWA_URL = "https://josh-riddle.github.io/meal-planning/"


def send_discord(webhook_url: str, title: str, description: str, color: int) -> None:
    if not webhook_url:
        return
    embed = {
        "title": title,
        "url": PWA_URL,
        "description": description,
        "color": color,
    }
    try:
        requests.post(webhook_url, json={"embeds": [embed]}, timeout=15)
    except Exception as exc:
        print(f"[Discord] Alert failed: {exc}")


def main():
    email = os.environ["GOOGLE_EMAIL"].strip()
    app_password = os.environ["GOOGLE_APP_PASSWORD"].replace(" ", "").strip()
    discord_webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

    print(f"Minting fresh Google Keep master token for {email} (device {KEEP_DEVICE_ID})...")
    master_resp = gpsoauth.perform_master_login(email, app_password, KEEP_DEVICE_ID)
    token = master_resp.get("Token")

    if not token:
        error_detail = master_resp.get("Error") or str(master_resp)
        send_discord(
            discord_webhook,
            "⚠️ MealSync Keep Reconnect Failed",
            f"Google rejected the App Password exchange (`{error_detail}`). Check `GOOGLE_APP_PASSWORD` in GitHub Secrets.",
            15158332,  # Red
        )
        raise RuntimeError(f"Failed to mint master token: {error_detail}")

    # Update GKEEP_MASTER_TOKEN directly in GitHub Actions Secrets via gh CLI
    subprocess.run(
        ["gh", "secret", "set", "GKEEP_MASTER_TOKEN", "--body", token],
        check=True,
    )
    print("Successfully updated GKEEP_MASTER_TOKEN in GitHub Secrets!")

    send_discord(
        discord_webhook,
        "✅ MealSync Google Keep Reconnected",
        "Fresh `GKEEP_MASTER_TOKEN` minted and saved. Your shopping list sync is back online!",
        3066993,  # Emerald Green
    )


if __name__ == "__main__":
    main()
