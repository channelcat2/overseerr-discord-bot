#!/usr/bin/env python3
"""Make config.json from the settings of Requestrr, once. Requestrr is not needed afterwards.

    python import_requestrr.py /path/to/requestrr/settings.json /path/to/config.json

Prints no secrets, and never overwrites an existing file.
"""
import json
import os
import sys

from config import read_json


def convert(old):
    discord, overseerr = old["ChatClients"]["Discord"], old["DownloadClients"]["Overseerr"]
    channels = discord.get("NotificationChannels") or discord.get("MonitoredChannels") or []
    if not channels:
        raise SystemExit("Requestrr has no Discord channel configured.")
    return {
        "discord": {"bot_token": discord["BotToken"], "channel_id": str(channels[0])},
        "overseerr": {"url": f"{'https' if overseerr.get('UseSSL') else 'http'}://{overseerr['Hostname']}:{overseerr['Port']}",
                      "api_key": overseerr["ApiKey"]},
        "movie_commands": {c["Name"].lower(): {"is_4k": bool(c["Is4K"]), "server_id": c["ServiceId"],
                                               "profile_id": c["ProfileId"], "root_folder": c.get("RootFolder") or None}
                           for c in overseerr["Movies"]["Categories"]},
    }


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    new = convert(read_json(sys.argv[1]))
    # Holds secrets, so only its owner may read it.
    with os.fdopen(os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(new, f, indent=2)
    print("Wrote", sys.argv[2], "with the commands:", ", ".join(new["movie_commands"]))


if __name__ == "__main__":
    main()
