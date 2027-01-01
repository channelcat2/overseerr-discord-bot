# Reelhound

A Discord bot for [Overseerr](https://overseerr.dev).

Request movies and shows in Discord through Overseerr, and follow each request in one live message: searching, downloading with its progress and quality, in Plex.

- `/request movie`, `movie-4k`, `movie-ultra-quality` and `tv`, with suggestions as you type
- Offers an upgrade to 4K or 1080p for movies and shows that are in Plex in less, and the missing episodes of a show
- Asks whether 1080p will do when a movie has no 4K copy anywhere but a better one than yours, and gets that instead if you say yes
- `/issue` reports a problem to Overseerr
- Clears fake downloads out of Sonarr's queue and searches again

## Set up

1. Copy `config.example.json` to `config/config.json` and fill it in. `movie_commands` links each movie command to a Radarr server and quality profile by their numbers in Overseerr.
2. `docker compose -f compose.example.yaml up -d --build`

The Overseerr key needs administrator rights: the bot reads the Radarr and Sonarr connections from Overseerr. The token and key can also come from `DISCORD_BOT_TOKEN` and `OVERSEERR_API_KEY`. Keep `config/` private.

Coming from Requestrr? `python import_requestrr.py settings.json config.json` takes over its settings. Stop Requestrr first, because both would answer the same commands.

Optional environment variables: `TV_UPGRADE_PROFILE` (default `HD-1080p`) and `MOVIE_1080_PROFILE` (default `HD`) name the quality profiles used for upgrades. `TV_4K_PROFILE` (default `4K or 1080p`) is the one for shows in 4K: Reelhound makes it in Sonarr at the first 4K upgrade of a show. Sonarr replaces each episode when its better copy arrives. `POLL_SECONDS` defaults to 60.

## Connect an app

Apps such as [VibeCast](https://github.com/channelcat2/VibeCast) can browse, request and follow downloads through Reelhound.

1. Set `API_PORT`, for example `30052`, and publish that port in Compose.
2. In Discord, use `/pair`. It needs the Administrator permission.
3. In the app, choose to connect Reelhound and enter the 12-digit code.

You don't type an address. VibeCast looks for Reelhound next to your Plex server and on the home network, also through a VPN, and the code tells it which one it found. The last four digits come from Reelhound's own certificate, so the app knows it is talking to your Reelhound and nothing in between before it sends the rest. After that, every app has a token of its own, and `/unpair` disconnects them all. The owner of a VibeCast server can also let the people on it in from VibeCast, without a code. Each of their devices gets a pass that works once, for 5 minutes, and a token of its own, which the owner can take back from one person. Those devices can't let others in. Apps never see the keys of Overseerr, Sonarr or Radarr.

### From outside the home network

By default Reelhound only answers the home network. To use it from anywhere without a VPN, set `API_ACCESS=anywhere`. Reelhound then:

- asks your router to open `API_PORT`, with UPnP or NAT-PMP, and keeps it open while it runs. In Docker this needs `network_mode: host`, since routers only answer their own network.
- learns the home's public address and gives it to paired apps, so they connect when they are away.

If the router won't open the port, `/pair` says so: forward TCP port `API_PORT` to Reelhound by hand, as you may have done for Plex. Forward it as it is: a reverse proxy that puts its own certificate in front breaks the check above. Optionally set `PUBLIC_ADDRESS` to a name that follows the home, such as `reelhound.example.com:30052`, and `ROUTER_ADDRESS` when the router isn't the default route.

When Reelhound runs on the same computer as Plex, VibeCast also tries the address Plex has outside the home, so nothing has to be typed there either. Wrong codes stop an address from pairing for 15 minutes after 10 tries, and every code works once, for 5 minutes and 5 tries.

## Test

`python -m unittest`

## Credits

The commands follow those of [Requestrr](https://github.com/thomst08/requestrr) by darkalfx and thomst08. This is a separate program and contains none of its code.
