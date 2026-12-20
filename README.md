# Reelhound

A Discord bot for [Overseerr](https://overseerr.dev).

Request movies and shows in Discord through Overseerr, and follow each request in one live message: searching, downloading with its progress and quality, in Plex.

- `/request movie`, `movie-4k`, `movie-ultra-quality` and `tv`, with suggestions as you type
- Offers an upgrade for what is already in Plex, and the missing episodes of a show
- `/issue` reports a problem to Overseerr
- Clears fake downloads out of Sonarr's queue and searches again

## Set up

1. Copy `config.example.json` to `config/config.json` and fill it in. `movie_commands` links each movie command to a Radarr server and quality profile by their numbers in Overseerr.
2. `docker compose -f compose.example.yaml up -d --build`

The Overseerr key needs administrator rights: the bot reads the Radarr and Sonarr connections from Overseerr. The token and key can also come from `DISCORD_BOT_TOKEN` and `OVERSEERR_API_KEY`. Keep `config/` private.

Coming from Requestrr? `python import_requestrr.py settings.json config.json` takes over its settings. Stop Requestrr first, because both would answer the same commands.

Optional environment variables: `TV_UPGRADE_PROFILE` (default `HD-1080p`) and `MOVIE_1080_PROFILE` (default `HD`) name the quality profiles used for upgrades. `POLL_SECONDS` defaults to 60.

## Connect an app

Apps on your home network, such as [VibeCast](https://github.com/channelcat2/VibeCast), can browse, request and follow downloads through Reelhound. VibeCast finds it on the network by itself. This is off until you set `API_PORT`, for example `30052`, and publish that port in Compose.

Then use `/pair` in Discord, which needs the Administrator permission, and enter the code in the app. The connection is encrypted, each app gets its own token, and `/unpair` disconnects them all. The app never sees the keys of Overseerr, Sonarr or Radarr. Keep the port inside your home network.

## Test

`python -m unittest`

## Credits

The commands follow those of [Requestrr](https://github.com/thomst08/requestrr) by darkalfx and thomst08. This is a separate program and contains none of its code.
