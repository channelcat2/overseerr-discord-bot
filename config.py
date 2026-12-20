"""The bot's settings: config.json, with the two secrets optionally from the environment instead."""
import json
import os

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/config/config.json")


def read_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def load(path=None, env=os.environ):
    """Read and check the settings. Errors name the setting, never its value."""
    path = path or CONFIG_PATH
    try:
        cfg = read_json(path)
    except FileNotFoundError:
        raise SystemExit(f"No settings at {path}. Copy config.example.json there and fill it in.") from None
    if env.get("DISCORD_BOT_TOKEN"):
        cfg.setdefault("discord", {})["bot_token"] = env["DISCORD_BOT_TOKEN"]
    if env.get("OVERSEERR_API_KEY"):
        cfg.setdefault("overseerr", {})["api_key"] = env["OVERSEERR_API_KEY"]
    missing = [f"{section}.{name}" for section, name in (
        ("discord", "bot_token"), ("discord", "channel_id"), ("overseerr", "url"), ("overseerr", "api_key"))
        if not (cfg.get(section) or {}).get(name)]
    if missing:
        raise SystemExit("Missing in the settings: " + ", ".join(missing))
    cfg["discord"]["channel_id"] = str(cfg["discord"]["channel_id"])
    cfg["movie_commands"] = {name.lower(): c for name, c in (cfg.get("movie_commands") or {}).items()}
    return cfg
