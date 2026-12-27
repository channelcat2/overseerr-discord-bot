#!/usr/bin/env python3
"""Discord bot for Overseerr: request movies and shows, upgrade what is in Plex, and report issues.

- The reply to a request is one live status message (see progress.py), posted the moment the request is made.
- Asking for something that is already in Plex offers an upgrade instead (only the requester sees the
  prompt): 4K or 1080p, through Radarr for movies and Sonarr for shows, and only what is better than the copy there.

Settings come from config.json, see config.py.
"""
import asyncio
import copy
import logging
import os
import sys
import time

import discord
from discord import app_commands

import api
import portmap
import config
import progress as p

TV_UPGRADE_PROFILE = os.environ.get("TV_UPGRADE_PROFILE", "HD-1080p")
TV_4K_PROFILE = os.environ.get("TV_4K_PROFILE", "4K or 1080p")  # made in Sonarr at the first 4K upgrade, see tv_4k_profile
MOVIE_1080_PROFILE = p.MOVIE_1080_PROFILE
SWEEP_MINUTES = float(os.environ.get("SWEEP_MINUTES", "10"))  # how often to clear junk grabs from Sonarr's queue
MISSING_GRACE_HOURS =float(os.environ.get("MISSING_GRACE_HOURS", "24"))  # a just-aired episode isn't "missing" yet
API_PORT = int(os.environ.get("API_PORT") or 0)  # 0 is off, see api.py
API_ACCESS = os.environ.get("API_ACCESS", "home")  # "anywhere" also answers apps outside the home network
PUBLIC_ADDRESS = os.environ.get("PUBLIC_ADDRESS", "")  # such as reelhound.example.com:30052, told to paired apps
DATA_DIR = os.path.dirname(config.CONFIG_PATH)
AVAILABLE, PARTIAL = p.MEDIA_AVAILABLE, p.MEDIA_PARTIAL
PENDING, PROCESSING = 2, 3  # Overseerr media status
OPEN_REQUEST = (p.REQ_PENDING, p.REQ_APPROVED)
ISSUE_TYPES = {"video": 1, "audio": 2, "subtitles": 3, "other": 4}

log = logging.getLogger("request-bot")
BACKGROUND = set()  # follow-up tasks, held so they aren't garbage-collected mid-run


# ---------------------------------------------------------------------------
# Decisions. Pure functions, exercised directly by the tests.
# ---------------------------------------------------------------------------

def is_stale(media_info):
    """Overseerr has the title as pending/processing, but no request on it is open - the request was deleted,
    or the arr holds it unmonitored. Nothing will ever come of that, and Overseerr won't take a new request
    for those seasons until the title's data is cleared (see clear_if_stale)."""
    mi = media_info or {}
    statuses = [mi.get("status"), mi.get("status4k")]
    statuses += [s.get(key) for s in mi.get("seasons") or [] for key in ("status", "status4k")]
    open_requests = [r for r in mi.get("requests") or [] if r.get("status") in OPEN_REQUEST]
    return any(s in (PENDING, PROCESSING) for s in statuses) and not open_requests


def movie_action(media_info, want_4k):
    """What a movie request should do, given Overseerr's mediaInfo (or None if Overseerr never saw it).

    Returns one of: 'request', 'offer-upgrade', 'have-4k', 'join-hd', 'join-4k'.
    """
    mi = media_info or {}
    hd, uhd = mi.get("status"), mi.get("status4k")
    in_flight = () if is_stale(mi) else (PENDING, PROCESSING)
    if want_4k:
        if uhd == AVAILABLE:
            return "have-4k"
        if uhd in in_flight + (PARTIAL,):
            return "join-4k"
        return "request"
    if hd in (AVAILABLE, PARTIAL) or uhd == AVAILABLE:
        if uhd == AVAILABLE:
            return "have-4k"
        if uhd in in_flight + (PARTIAL,):
            return "join-4k"
        return "offer-upgrade"
    if hd in in_flight:
        return "join-hd"
    return "request"


def tv_action(details):
    """('request', [seasons]) | ('offer-upgrade', []) | ('join', []) for a show, from Overseerr /tv/{id}."""
    numbers = [s["seasonNumber"] for s in details.get("seasons") or [] if s.get("seasonNumber", 0) > 0]
    mi = details.get("mediaInfo") or {}
    status = {s["seasonNumber"]: s.get("status") for s in mi.get("seasons") or []}
    in_flight = () if is_stale(mi) else (PENDING, PROCESSING)
    # An airing season sits at "partial"; it is already being fetched as episodes air.
    missing = [n for n in numbers if status.get(n) not in in_flight + (PARTIAL, AVAILABLE)]
    if missing:
        return "request", missing
    if (numbers and all(status.get(n) == AVAILABLE for n in numbers)) or mi.get("status") == AVAILABLE:
        return "offer-upgrade", []
    return "join", []


STUCK_STATES = ("importBlocked", "importFailed", "failedPending", "failed")


def episode_gaps(episodes, queue, now, seasons=None):
    """Aired episodes Plex should have but doesn't, from Sonarr's /episode list and /queue records.

    Returns (missing, stuck): missing = episodes aired over MISSING_GRACE_HOURS ago with no file and no healthy
    download under way; stuck = the queue records holding some of them - grabbed, but blocked at import (often a
    fake: an .exe or .scr dressed up as the episode). Sonarr counts a stuck grab as handled and never searches
    that episode again, so the gap stays open until the record is cleared. seasons limits the check."""
    cutoff = now - MISSING_GRACE_HOURS * 3600
    healthy, stuck_by_ep = set(), {}
    for r in queue:
        ids = [r["episodeId"]] if r.get("episodeId") else []
        if r.get("trackedDownloadState") in STUCK_STATES or r.get("status") == "failed":
            for i in ids:
                stuck_by_ep[i] = r
        else:
            healthy.update(ids)
    missing = [e for e in episodes
               if e.get("seasonNumber", 0) > 0 and (seasons is None or e["seasonNumber"] in seasons)
               and not e.get("hasFile") and (p.ts(e.get("airDateUtc")) or now) < cutoff
               and e["id"] not in healthy]
    missing.sort(key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
    stuck = list({stuck_by_ep[e["id"]]["id"]: stuck_by_ep[e["id"]] for e in missing if e["id"] in stuck_by_ep}.values())
    return missing, stuck


JUNK_MARKERS = ("found executable file", "found potentially dangerous file")
JUNK_ARCHIVES = (".7z'", ".zip'", ".zipx'")  # single-file "episode" archives: password-locked bait
JUNK_EXTENSIONS = (".exe", ".scr", ".com", ".bat", ".cmd", ".msi", ".lnk", ".vbs", ".js", ".7z", ".zip", ".zipx")


def is_junk(record):
    """A grab Sonarr blocked at import because the download is malware or bait rather than video: an .exe/.scr
    etc. dressed up as an episode, or a lone .7z/.zip. Never a real release, so it is safe to throw out unseen.
    Other import blocks (sample, unparsable name, wrong episode) need a human and are left alone.
    A junk outputPath counts in any state (e.g. importPending). Sonarr leaves outputPath empty while a torrent is
    still downloading, so fakes are caught once they complete, not before."""
    if (record.get("outputPath") or "").lower().endswith(JUNK_EXTENSIONS):
        return True
    if record.get("trackedDownloadState") != "importBlocked":
        return False
    texts = [m.lower() for s in record.get("statusMessages") or [] for m in [s.get("title", "")] + (s.get("messages") or [])]
    return any(marker in t for t in texts for marker in JUNK_MARKERS) or any(
        "unsupported extension" in t and t.endswith(JUNK_ARCHIVES) for t in texts)


def episode_list(episodes, limit=8):
    """'S01E07, S01E08' / 'S01E01-E10' style, for a prompt."""
    runs = []
    for e in episodes:
        s, n = e["seasonNumber"], e["episodeNumber"]
        if runs and runs[-1][0] == s and runs[-1][2] == n - 1:
            runs[-1][2] = n
        else:
            runs.append([s, n, n])
    parts = [f"S{s:02}E{a:02}" if a == z else f"S{s:02}E{a:02}-E{z:02}" for s, a, z in runs]
    return ", ".join(parts[:limit]) + (f" and {len(parts) - limit} more" if len(parts) > limit else "")


def gap_summary(name, missing, stuck, total_aired):
    have = total_aired - len(missing)
    text = f"**{name}** is only partly in Plex - {have} of {total_aired} aired episodes. Missing: {episode_list(missing)}."
    if stuck:
        text += (f"\n{len(stuck)} of those downloaded as junk (fakes or broken files) that Sonarr refused to "
                 "import, so it stopped looking. Getting them throws the junk out and searches again.")
    return text


def choice_label(result):
    name = result.get("title") or result.get("name") or "?"
    year = (result.get("releaseDate") or result.get("firstAirDate") or "")[:4]
    label = f"{name} ({year})" if year else name
    status = (result.get("mediaInfo") or {}).get("status")
    if status == AVAILABLE:
        label += " · in Plex"
    elif status == PARTIAL:
        label += " · partly in Plex"
    return label[:100]


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

def link(guild_id, channel_id, message_id):
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


class Bot(discord.Client):
    def __init__(self, state, link=None):
        super().__init__(intents=discord.Intents(guilds=True))
        self.state, self.api = state, link
        self.tree = app_commands.CommandTree(self)
        self.tree.on_error = self.on_command_error

    async def setup_hook(self):
        self.loop.create_task(self.poller())
        if self.api:
            context = api.certificate(os.path.join(DATA_DIR, "api.pem"))
            self.api.devices.check = api.check_digits(os.path.join(DATA_DIR, "api.pem"))
            await self.api.start(API_PORT, context)
            if self.api.anywhere:
                self.loop.create_task(self.api.given.keep())

    async def on_ready(self):
        for guild in self.guilds:
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("commands synced to %s: %s", guild.name, ", ".join(c.name for c in synced))
        log.info("logged in as %s", self.user)

    async def on_interaction(self, interaction):
        """The buttons of p.question. They have to work after a restart too, so they carry the request themselves."""
        name = str((interaction.data or {}).get("custom_id") or "")
        if interaction.type is not discord.InteractionType.component or not name.startswith("instead:"):
            return
        _, answer, rid = name.split(":")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            track = self.state["tracked"].get(rid)
            text = track and await asyncio.to_thread(answer_instead, p.Context(), self.state, track["tmdb_id"], answer == "yes", interaction.user.id)
        except Exception:
            log.exception("answering about request #%s failed", rid)
            text = "Something went wrong talking to Overseerr or Radarr - try again in a minute."
        await interaction.followup.send(text or "That has been settled already.", ephemeral=True)

    async def poller(self):
        last_sweep = 0
        while True:
            await asyncio.to_thread(p.poll_once, self.state)
            if time.time() - last_sweep >= SWEEP_MINUTES * 60:
                last_sweep = time.time()
                try:
                    await asyncio.to_thread(sweep_junk, p.Context())
                except Exception:
                    log.exception("junk sweep failed")
            await asyncio.sleep(p.POLL_SECONDS)

    async def on_command_error(self, interaction, error):
        log.error("command failed: %s", error, exc_info=error)
        await say(interaction, "Something went wrong talking to Overseerr - try again in a minute.")


async def say(interaction, text, view=None):
    """Private reply to whoever ran the command."""
    kwargs = {"ephemeral": True}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(text, **kwargs)
    else:
        await interaction.response.send_message(text, **kwargs)


async def done(interaction, ctx, message_id, note=None):
    """Finish a request: the status message is the answer, so drop the private 'thinking' reply - unless the
    command was used somewhere other than the status channel, where a link is the only way to find it."""
    if message_id and str(interaction.channel_id) == ctx.channel_id and not note:
        try:
            await interaction.delete_original_response()
            return
        except discord.HTTPException:
            pass
    text = note or "Requested."
    if message_id:
        text += f" Status: {link(interaction.guild_id, ctx.channel_id, message_id)}"
    await interaction.edit_original_response(content=text, view=None)


async def resolve(ctx, value, media_type):
    """Autocomplete hands us a TMDB id; someone who typed and hit enter hands us text."""
    if value.isdigit():
        return int(value)
    results = await asyncio.to_thread(ctx.overseerr.search, value)
    return next((r["id"] for r in results if r.get("mediaType") == media_type), None)


async def autocomplete(media_type, current):
    if len(current.strip()) < 2:
        return []
    try:
        results = await asyncio.wait_for(asyncio.to_thread(p.Context().overseerr.search, current), 2.5)
    except Exception as e:
        log.warning("autocomplete failed for %r: %s", current, e)
        return []
    return [app_commands.Choice(name=choice_label(r), value=str(r["id"]))
            for r in results if r.get("mediaType") == media_type][:25]


async def movie_autocomplete(interaction, current):
    return await autocomplete("movie", current)


async def tv_autocomplete(interaction, current):
    return await autocomplete("tv", current)


def bot_state(interaction):
    return interaction.client.state


def clear_if_stale(ctx, media):
    """Clear Overseerr's data for a stuck title (see is_stale) so it can be requested again. Its old requests go
    with it; Plex and the arr syncs put back what is really there within the hour."""
    if not is_stale(media):
        return
    log.info("clearing stale Overseerr data: %s tmdb %s", media.get("mediaType"), media.get("tmdbId"))
    ctx.overseerr.delete(f"/media/{media['id']}")


def monitored_without_file(ctx, media, is4k):
    """Radarr's (base, headers, id) when it monitors the movie but has no file. A request skips such a movie
    without searching, so the bot has to start the search itself."""
    found = media and ctx.overseerr.arr("radarr", media, is4k)
    if not found:
        return None
    base, headers, movie_id = found
    try:
        movie = p.http("GET", f"{base}/movie/{movie_id}", headers)
    except p.HttpError:
        return None
    return found if movie.get("monitored") and not movie.get("hasFile") else None


def submit_movie(ctx, tmdb_id, category):
    """Request a movie in Overseerr. Returns the request, or None when there already is one."""
    is4k = bool(category["is_4k"])
    media = ctx.overseerr.get(f"/movie/{tmdb_id}").get("mediaInfo")
    stuck = monitored_without_file(ctx, media, is4k) if is_stale(media) else None
    clear_if_stale(ctx, media)
    body = {"mediaType": "movie", "mediaId": tmdb_id, "is4k": is4k,
            "serverId": category["server_id"], "profileId": category["profile_id"],
            "rootFolder": category.get("root_folder") or None}
    try:
        req = ctx.overseerr.post("/request", body)
    except p.HttpError as e:
        if e.status == 409:
            return None
        raise
    if stuck:
        base, headers, movie_id = stuck
        p.http("POST", f"{base}/command", headers, {"name": "MoviesSearch", "movieIds": [movie_id]})
    return req


def submit_tv(ctx, tmdb_id, seasons, media):
    """Request seasons of a show in Overseerr. Returns the request, or None when there already is one."""
    clear_if_stale(ctx, media)
    try:
        return ctx.overseerr.post("/request", {"mediaType": "tv", "mediaId": tmdb_id, "is4k": False, "seasons": seasons})
    except p.HttpError as e:
        if e.status in (409, 202):
            return None
        raise


async def create_movie_request(interaction, ctx, tmdb_id, category):
    req = await asyncio.to_thread(submit_movie, ctx, tmdb_id, category)
    if req is None:
        return await join(interaction, ctx, "movie", tmdb_id, bool(category["is_4k"]))
    message_id = await asyncio.to_thread(p.track_now, bot_state(interaction), ctx, req, [str(interaction.user.id)])
    await done(interaction, ctx, message_id)


async def join(interaction, ctx, media_type, tmdb_id, is4k):
    message_id = await asyncio.to_thread(p.add_mention, bot_state(interaction), ctx, media_type, tmdb_id,
                                         is4k, interaction.user.id)
    await done(interaction, ctx, message_id, note="That's already been requested - I've added you to it."
               if message_id else "That's already been requested and is on its way.")


MOVIE_UPGRADES = {"movie-4k": "Upgrade to 4K", "movie-ultra-quality": "Upgrade to 4K Remux"}


def movie_upgrades(commands, found, running=False):
    """{option: label} of what is better than the copy in the main Radarr, best choice first.

    found: its (quality name, lines), or None when Radarr can't tell. running: a 1080p upgrade is on its way."""
    has_4k = found is not None and found[1] >= 2160  # the main Radarr may take 4K too: then only a remux is better
    options = {n: MOVIE_UPGRADES.get(n, n) for n, c in commands.items() if c["is_4k"]
               and not (has_4k and (n == "movie-4k" or "remux" in found[0].lower()))}
    if wants_1080_offer(found) and not running:
        options["1080p"] = "Upgrade to 1080p"
    return options


def add_choices(view, options, make_callback):
    """A button for each option, the first one highlighted."""
    for i, (option, label) in enumerate(options.items()):
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary if i else discord.ButtonStyle.primary)
        button.callback = make_callback(option)
        view.add_item(button)


class MovieUpgrade(discord.ui.View):
    def __init__(self, tmdb_id, categories, options, media=None, have=None):
        """options: from movie_upgrades. media/have: Overseerr mediaInfo and Radarr's quality name, for a 1080p upgrade in place."""
        super().__init__(timeout=900)
        self.tmdb_id = tmdb_id
        self.media, self.have = media, have
        add_choices(self, options, lambda o: self.upgrade_1080 if o == "1080p" else self.make_callback(categories[o]))
        cancel = discord.ui.Button(label="No thanks", style=discord.ButtonStyle.secondary)
        cancel.callback = self.cancel
        self.add_item(cancel)

    def make_callback(self, category):
        async def callback(interaction):
            await interaction.response.defer()
            await create_movie_request(interaction, p.Context(), self.tmdb_id, category)
        return callback

    async def upgrade_1080(self, interaction):
        await interaction.response.defer()
        ctx = p.Context()
        record = await asyncio.to_thread(radarr_upgrade, ctx, self.tmdb_id, self.media, self.have, interaction.user.id)
        message_id = await asyncio.to_thread(p.track_upgrade, bot_state(interaction), ctx, record)
        await done(interaction, ctx, message_id)

    async def cancel(self, interaction):
        await interaction.response.defer()
        await interaction.delete_original_response()


def wants_1080_offer(found):
    """Offer an in-place 1080p upgrade when Radarr's file is below 1080p. found = (quality, resolution) or None."""
    return found is not None and found[1] < 1080


def radarr_upgrade(ctx, tmdb_id, media, have, user_id):
    """Move the movie to MOVIE_1080_PROFILE in the main Radarr and search. Returns a progress tracking record."""
    base, headers, movie_id = ctx.overseerr.arr("radarr", media, False)
    movie = p.http("GET", f"{base}/movie/{movie_id}", headers)
    profile = next(q for q in p.http("GET", f"{base}/qualityprofile", headers) if q["name"] == MOVIE_1080_PROFILE)
    if movie["qualityProfileId"] != profile["id"] or not movie.get("monitored"):
        movie.update(qualityProfileId=profile["id"], monitored=True)
        p.http("PUT", f"{base}/movie/{movie_id}", headers, movie)
    p.http("POST", f"{base}/command", headers, {"name": "MoviesSearch", "movieIds": [movie_id]})
    log.info("1080p upgrade: %s (had %s)", movie["title"], have)
    record = {"kind": "upgrade", "media_type": "movie", "tmdb_id": tmdb_id, "is4k": False,
              "created": int(time.time()), "service_id": media["serviceId"], "arr_id": movie_id,
              "target_resolution": 1080, "wanted_quality": "1080p", "upgrade_from": have,
              "mentions": [str(user_id)] if user_id else [], "requested_by": None, "season_label": "",
              "message_id": None, "digest": None, "done_at": None}
    record.update(ctx.overseerr.details("movie", tmdb_id))
    return record


def answer_instead(ctx, state, tmdb_id, yes, user_id=None):
    """The answer to whether a lesser copy will do, since there is none in 4K (see p.look_lower). Yes ends the 4K request and gets the
    other copy in its place, in the same status message. Returns what came of it, in words, or None when that is no longer the question."""
    found = p.not_found(state, tmdb_id)
    if not found:
        return None
    rid, track = found
    with p.STATE_LOCK:
        if track["instead"]["answer"] == "yes" or (not yes and track["instead"]["answer"]):
            return None
        before, track["instead"]["answer"] = track["instead"]["answer"], "yes" if yes else "no"
    if not yes:
        text = "Still looking for 4K. It downloads as soon as there is a copy."
        with p.STATE_LOCK:
            p.close_question(track, ctx.discord, ctx.channel_id, text)
            p.save_state(state)
        return text
    option = track["instead"]["option"]
    try:
        media = ctx.overseerr.get(f"/movie/{tmdb_id}")["mediaInfo"]
        if ctx.overseerr.live_downloads(media, True):
            track["instead"]["answer"] = before
            return "A 4K copy was just found and is downloading."
        if option == "1080p":  # first, so that nothing is given up when this fails
            record = radarr_upgrade(ctx, tmdb_id, media, track["instead"]["have"], user_id)
            record.update(message_id=track["message_id"], mentions=sorted(set(record["mentions"]) | set(track["mentions"])))
            give_up_4k(ctx, rid, media)
            end_replaced(track)
            p.track_upgrade(state, ctx, record)
        else:
            give_up_4k(ctx, rid, media)
            end_replaced(track)
            if req := submit_movie(ctx, tmdb_id, ctx.settings["movie_commands"][option]):
                p.track_now(state, ctx, req, track["mentions"], track["message_id"])
    except Exception:
        if not track["done_at"]:
            track["instead"]["answer"] = before
        raise
    text = "Looking for the " + ("4K" if option == "movie-4k" else option) + " copy instead. It replaces the one in Plex when it is here."
    with p.STATE_LOCK:
        p.close_question(track, ctx.discord, ctx.channel_id, text)
        p.save_state(state)
    return text


class Instead(discord.ui.View):
    """The same question for somebody who asks for the movie again. The one in the channel is p.question."""
    def __init__(self, tmdb_id, label):
        super().__init__(timeout=900)
        self.tmdb_id = tmdb_id
        add_choices(self, {True: label, False: "Keep looking"}, self.make_callback)

    def make_callback(self, yes):
        async def callback(interaction):
            await interaction.response.defer()
            text = await asyncio.to_thread(answer_instead, p.Context(), bot_state(interaction), self.tmdb_id, yes, interaction.user.id)
            await interaction.edit_original_response(content=text or "Reelhound keeps looking for it in 4K.", view=None)
        return callback


def end_replaced(track):
    with p.STATE_LOCK:
        track["done_at"], track["ended"] = int(time.time()), "replaced"


def give_up_4k(ctx, rid, media):
    """Radarr stops looking for the 4K copy, and Overseerr forgets the request, so that 4K can be asked for again some day."""
    if found := ctx.overseerr.arr("radarr", media, True):
        base, headers, movie_id = found
        movie = p.http("GET", f"{base}/movie/{movie_id}", headers)
        if movie.get("monitored") and not movie.get("hasFile"):
            p.http("PUT", f"{base}/movie/{movie_id}", headers, {**movie, "monitored": False})
    try:
        ctx.overseerr.delete(f"/request/{rid}")
    except p.HttpError as e:
        if e.status != 404:
            raise


async def start_tv_upgrade(interaction, ctx, details, option):
    """Look for the better copies and follow them in one status message. Returns its id, or None if that was on its way already."""
    lines, user = TV_UPGRADES[option], str(interaction.user.id)
    if p.upgrading(bot_state(interaction), "tv", details["id"], lines):
        return await asyncio.to_thread(p.add_mention, bot_state(interaction), ctx, "tv", details["id"], False, user)
    record = await asyncio.to_thread(sonarr_upgrade_to, ctx, details, lines, user)
    return await asyncio.to_thread(p.track_upgrade, bot_state(interaction), ctx, record)


class TvUpgrade(discord.ui.View):
    def __init__(self, details, options):
        """options: from tv_upgrades."""
        super().__init__(timeout=900)
        self.details = details
        add_choices(self, options, self.make_callback)
        cancel = discord.ui.Button(label="No thanks", style=discord.ButtonStyle.secondary)
        cancel.callback = self.cancel
        self.add_item(cancel)

    def make_callback(self, option):
        async def callback(interaction):
            await interaction.response.defer()
            ctx = p.Context()
            await done(interaction, ctx, await start_tv_upgrade(interaction, ctx, self.details, option))
        return callback

    async def cancel(self, interaction):
        await interaction.response.defer()
        await interaction.delete_original_response()


def sonarr_api(ctx):
    """(base url, headers) of the main Sonarr, from Overseerr's settings."""
    cfg = next(s for s in ctx.overseerr.get("/settings/sonarr") if not s.get("is4k"))
    base = f"{'https' if cfg.get('useSsl') else 'http'}://{cfg['hostname']}:{cfg['port']}{cfg.get('baseUrl') or ''}/api/v3"
    return base, {"X-Api-Key": cfg["apiKey"]}


def sweep_junk(ctx):
    """Throw out grabs that turned out to be junk (see is_junk): remove from Sonarr's queue and qBittorrent,
    blocklist the release, and let Sonarr search that episode again. Returns the titles removed."""
    base, headers = sonarr_api(ctx)
    queue = p.http("GET", f"{base}/queue?pageSize=1000", headers).get("records", [])
    removed = []
    for r in queue:
        if not is_junk(r):
            continue
        try:
            drop_grab(base, headers, r, search=True)
        except p.HttpError as e:
            log.warning("couldn't sweep %s: %s", r.get("title"), e)
            continue
        log.info("swept junk grab: %s -> %s", r.get("title"), r.get("outputPath"))
        removed.append(r.get("title"))
    return removed


def drop_grab(base, headers, record, search):
    """Remove a queue record and its torrent, blocklisting the release so it isn't grabbed again; search=True has
    Sonarr look for the episode again. Sonarr can only blocklist a grab it has history for (it refuses with 400
    otherwise, e.g. after a history cleanup) - then remove it plainly and start the search ourselves."""
    try:
        p.http("DELETE", f"{base}/queue/{record['id']}?removeFromClient=true&blocklist=true"
                         f"&skipRedownload={'false' if search else 'true'}", headers)
    except p.HttpError as e:
        if e.status != 400:
            raise
        p.http("DELETE", f"{base}/queue/{record['id']}?removeFromClient=true&blocklist=false", headers)
        if search and record.get("episodeId"):
            p.http("POST", f"{base}/command", headers, {"name": "EpisodeSearch", "episodeIds": [record["episodeId"]]})


def sonarr_series(ctx, details):
    """(base url, headers, Sonarr's series) for a show from Overseerr /tv/{id}; series is None if Sonarr lacks it."""
    base, headers = sonarr_api(ctx)
    tvdb = (details.get("externalIds") or {}).get("tvdbId")
    series = p.http("GET", f"{base}/series?tvdbId={tvdb}", headers) if tvdb else []
    return base, headers, (series[0] if series else None)


def monitor_requested_episodes(ctx, details, seasons):
    """Keep a requested show monitored in Sonarr, new seasons included, so future seasons download by themselves.
    A request also re-monitors each season but leaves its episodes as they were, so a season whose episodes
    were unmonitored gets searched and every release rejected. Monitor them and search those seasons."""
    base, headers, series = sonarr_series(ctx, details)
    if not series:
        return
    if not series.get("monitored") or series.get("monitorNewItems") != "all":
        series.update(monitored=True, monitorNewItems="all")
        p.http("PUT", f"{base}/series/{series['id']}", headers, series)
        log.info("monitoring %s and its new seasons", series["title"])
    episodes = p.http("GET", f"{base}/episode?seriesId={series['id']}", headers)
    off = [e for e in episodes if e["seasonNumber"] in seasons and not e["monitored"]]
    if not off:
        return
    p.http("PUT", f"{base}/episode/monitor", headers, {"episodeIds": [e["id"] for e in off], "monitored": True})
    for n in sorted({e["seasonNumber"] for e in off}):
        p.http("POST", f"{base}/command", headers, {"name": "SeasonSearch", "seriesId": series["id"], "seasonNumber": n})
    log.info("monitored %d episodes of %s seasons %s", len(off), series["title"], sorted({e["seasonNumber"] for e in off}))


def find_gaps(ctx, details, seasons=None):
    """Sonarr's view of a show: (missing, stuck, aired count) - see episode_gaps. ([], [], 0) if Sonarr lacks it."""
    base, headers, series = sonarr_series(ctx, details)
    if not series:
        return [], [], 0
    episodes = p.http("GET", f"{base}/episode?seriesId={series['id']}", headers)
    queue = p.http("GET", f"{base}/queue?pageSize=1000&includeUnknownSeriesItems=false", headers).get("records", [])
    queue = [r for r in queue if r.get("seriesId") == series["id"]]
    now = time.time()
    missing, stuck = episode_gaps(episodes, queue, now, seasons)
    aired = [e for e in episodes if e.get("seasonNumber", 0) > 0 and (seasons is None or e["seasonNumber"] in seasons)
             and (p.ts(e.get("airDateUtc")) or now) < now - MISSING_GRACE_HOURS * 3600]
    return missing, stuck, len(aired)


def fetch_missing(ctx, details, search=True):
    """Close a show's gaps: drop junk grabs (blocklisted, so the same release isn't picked again, and deleted from
    qBittorrent), monitor the show and the missing episodes, and search for them. Returns (title, missing)."""
    base, headers, series = sonarr_series(ctx, details)
    if not series:
        raise RuntimeError(f"tvdb {(details.get('externalIds') or {}).get('tvdbId')} not in Sonarr")
    episodes = p.http("GET", f"{base}/episode?seriesId={series['id']}", headers)
    queue = [r for r in p.http("GET", f"{base}/queue?pageSize=1000", headers).get("records", [])
             if r.get("seriesId") == series["id"]]
    missing, stuck = episode_gaps(episodes, queue, time.time())
    for r in stuck:
        drop_grab(base, headers, r, search=False)
        log.info("dropped stuck grab for %s: %s (%s)", series["title"], r.get("title"), r.get("trackedDownloadState"))
    if not series.get("monitored") or series.get("monitorNewItems") != "all":
        series.update(monitored=True, monitorNewItems="all")
        p.http("PUT", f"{base}/series/{series['id']}", headers, series)
    off = [e["id"] for e in missing if not e.get("monitored")]
    if off:
        p.http("PUT", f"{base}/episode/monitor", headers, {"episodeIds": off, "monitored": True})
    if search and missing:
        p.http("POST", f"{base}/command", headers, {"name": "EpisodeSearch", "episodeIds": [e["id"] for e in missing]})
    log.info("fetching %d missing episodes of %s: %s", len(missing), series["title"], episode_list(missing, 50))
    return series["title"], missing


class TvGaps(discord.ui.View):
    """Shown when a requested show is partly in Plex with aired episodes missing: fill the gaps, optionally
    upgrading what's there in the same go."""

    def __init__(self, details, options):
        """options: from tv_upgrades."""
        super().__init__(timeout=900)
        self.details = details
        get = discord.ui.Button(label="Get the missing episodes", style=discord.ButtonStyle.primary)
        get.callback = self.get_missing
        self.add_item(get)
        for option, label in options.items():
            both = discord.ui.Button(label=f"Missing + {label[0].lower()}{label[1:]}", style=discord.ButtonStyle.secondary)
            both.callback = self.make_callback(option)
            self.add_item(both)
        cancel = discord.ui.Button(label="No thanks", style=discord.ButtonStyle.secondary)
        cancel.callback = self.cancel
        self.add_item(cancel)

    async def run(self, interaction, option=None):
        await interaction.response.defer()
        ctx = p.Context()
        if option:  # first, so that the missing episodes are looked for in the better quality too
            await start_tv_upgrade(interaction, ctx, self.details, option)
        title, missing = await asyncio.to_thread(fetch_missing, ctx, self.details)
        lines = []
        if missing:
            lines.append(f"\U0001f9e9 Getting {len(missing)} missing episode{'s' * (len(missing) != 1)}: "
                         f"{episode_list(missing)}")
        lines.append("\U0001f50e Sonarr is searching - episodes show up in Plex as they land.")
        await asyncio.to_thread(ctx.discord.post, ctx.channel_id, {
            "content": f"<@{interaction.user.id}>",
            "embeds": [{"title": f"\U0001f4fa {title}", "color": p.COLORS["searching"], "description": "\n".join(lines)}],
            "allowed_mentions": {"parse": [], "users": [str(interaction.user.id)]},
        })
        await interaction.delete_original_response()

    def make_callback(self, option):
        async def callback(interaction):
            await self.run(interaction, option)
        return callback

    async def get_missing(self, interaction):
        await self.run(interaction)

    async def cancel(self, interaction):
        await interaction.response.defer()
        await interaction.delete_original_response()


async def offer_gaps(interaction, ctx, details, name, seasons=None):
    """If aired episodes are missing, offer to get them (requester only). Returns True if it offered."""
    try:
        missing, stuck, aired = await asyncio.to_thread(find_gaps, ctx, details, seasons)
        if not missing:
            return False
        options, _ = await asyncio.to_thread(tv_upgrades, ctx, details, bot_state(interaction))
    except Exception:
        log.exception("checking %s for missing episodes failed", name)
        return False
    await say(interaction, gap_summary(name, missing, stuck, aired), view=TvGaps(details, options))
    return True


def tv_copies(ctx, details):
    """(Sonarr's series, {episode id: (season, lines of its copy)}) for the episodes that Plex has, without specials.
    (None, {}) if Sonarr lacks the show."""
    base, headers, series = sonarr_series(ctx, details)
    return (series, p.episode_copies(base, headers, series["id"])) if series else (None, {})


TV_UPGRADES = {"tv-4k": 2160, "upgrade": 1080}  # option: lines


def copies_text(copies):
    """Such as "Season 1 in 480p and 720p, season 2 in 4K", from tv_copies. Counted for a show with many seasons."""
    name = lambda lines: "4K" if lines >= 2160 else f"{lines}p" if lines else "SD"
    seasons, every = {}, sorted((lines for _, lines in copies.values()), reverse=True)
    for season, lines in copies.values():
        seasons.setdefault(season, set()).add(lines)
    if len(set(every)) == 1:
        return "in " + name(every[0])
    if len(seasons) > 4:
        return ", ".join(f"{every.count(n)} episode{'s' * (every.count(n) != 1)} in {name(n)}" for n in dict.fromkeys(every))
    return ", ".join(f"season {n} in {' and '.join(name(x) for x in sorted(seasons[n]))}" for n in sorted(seasons))


def tv_upgrades(ctx, details, state):
    """({option: label} of the better copies that can be looked for, best choice first, copies_text of what is there).
    Leaves out what is on its way already."""
    series, copies = tv_copies(ctx, details)
    if not copies:
        return {}, ""
    options = {}
    if any(lines < 2160 for _, lines in copies.values()):
        base, headers = sonarr_api(ctx)
        profile = next((q["name"] for q in p.http("GET", f"{base}/qualityprofile", headers)
                        if q["id"] == series["qualityProfileId"]), "")
        options["tv-4k"] = "Look for 4K again" if profile == TV_4K_PROFILE else "Upgrade to 4K"
        if any(lines < 1080 for _, lines in copies.values()) and profile != TV_UPGRADE_PROFILE and "4K" not in profile:
            options["upgrade"] = "Upgrade to " + TV_UPGRADE_PROFILE.removeprefix("HD-")
    return ({o: label for o, label in options.items() if not p.upgrading(state, "tv", details["id"], TV_UPGRADES[o])},
            copies_text(copies))


async def offer_tv_upgrade(interaction, ctx, details, name):
    """After requesting the missing seasons, offer to upgrade the ones already in Plex (requester only)."""
    try:
        options, have = await asyncio.to_thread(tv_upgrades, ctx, details, bot_state(interaction))
        if not options:
            return
    except Exception:
        return log.exception("checking for a TV upgrade failed")
    await interaction.followup.send(f"**{name}** is already in Plex: {have}. Want an upgrade? Each new copy "
                                    "replaces the old one.", view=TvUpgrade(details, options), ephemeral=True)


async def after_tv_request(ctx, details, seasons):
    await asyncio.sleep(30)  # let Overseerr hand the request to Sonarr first
    try:
        await asyncio.to_thread(monitor_requested_episodes, ctx, details, seasons)
    except Exception:
        log.exception("monitoring requested episodes failed")


def follow_up(ctx, details, seasons):
    task = asyncio.create_task(after_tv_request(ctx, details, seasons))
    BACKGROUND.add(task)
    task.add_done_callback(BACKGROUND.discard)


def tv_4k_profile(base, headers):
    """Sonarr's TV_4K_PROFILE, made from TV_UPGRADE_PROFILE when it isn't there yet: 4K, and 1080p for the episodes that have
    no 4K release, so that a running show never waits for one. It is content with any 4K copy, and leaves out remuxes."""
    profiles = p.http("GET", f"{base}/qualityprofile", headers)
    if found := next((q for q in profiles if q["name"] == TV_4K_PROFILE), None):
        return found
    new = copy.deepcopy(next(q for q in profiles if q["name"] == TV_UPGRADE_PROFILE))
    del new["id"]
    new.update(name=TV_4K_PROFILE, upgradeAllowed=True)
    enough = None
    for item in new["items"]:  # from the worst to the best; some are groups, such as WEBDL and WEBRip together
        parts = [i["quality"] for i in item.get("items") or [item]]
        item["allowed"] = all(q.get("resolution") in (1080, 2160) and not str(q.get("source")).endswith("Raw") for q in parts)
        for i in item.get("items") or []:
            i["allowed"] = item["allowed"]
        if enough is None and item["allowed"] and parts[0]["resolution"] == 2160:
            enough = item.get("id") or parts[0]["id"]
    new["cutoff"] = enough
    log.info("made the Sonarr profile %s", TV_4K_PROFILE)
    return p.http("POST", f"{base}/qualityprofile", headers, new)


def sonarr_upgrade_to(ctx, details, lines, user_id=None):
    """Look for copies with at least that many lines (1080 or 2160) of the episodes in Plex that have fewer. Sonarr replaces
    each old copy when the better one is imported. Returns a progress tracking record, see p.upgrade_request."""
    series, copies = tv_copies(ctx, details)
    if not series:
        raise RuntimeError(f"tvdb {(details.get('externalIds') or {}).get('tvdbId')} not in Sonarr")
    base, headers = sonarr_api(ctx)
    low = {e: had for e, had in copies.items() if had[1] < lines}
    profile = (tv_4k_profile(base, headers) if lines == 2160 else
               next(q for q in p.http("GET", f"{base}/qualityprofile", headers) if q["name"] == TV_UPGRADE_PROFILE))
    if series["qualityProfileId"] != profile["id"] or not series.get("monitored"):
        series.update(qualityProfileId=profile["id"], monitored=True)
        p.http("PUT", f"{base}/series/{series['id']}", headers, series)
    # Sonarr passes over episodes that aren't monitored, which those of most ended shows are not.
    p.http("PUT", f"{base}/episode/monitor", headers, {"episodeIds": sorted(low), "monitored": True})
    seasons = sorted({season for season, _ in low.values()})
    searches = [p.http("POST", f"{base}/command", headers, {"name": "SeasonSearch", "seriesId": series["id"], "seasonNumber": n})
                for n in seasons]
    wanted = "4K" if lines == 2160 else f"{lines}p"
    log.info("tv upgrade: %s %s -> %s", series["title"], seasons, wanted)
    server = next(s for s in ctx.overseerr.get("/settings/sonarr") if not s.get("is4k"))
    record = {"kind": "upgrade", "media_type": "tv", "tmdb_id": details["id"], "is4k": False, "created": int(time.time()),
              "service_id": server.get("id", 0), "arr_id": series["id"], "target_resolution": lines, "wanted_quality": wanted,
              "upgrade_from": " and ".join(f"{n}p" if n else "SD" for n in sorted({had for _, had in low.values()})),
              "episodes": sorted(low), "upgraded": 0, "searches": [s["id"] for s in searches if s and s.get("id")],
              "mentions": [str(user_id)] if user_id else [], "requested_by": None, "season_label": p.season_label(seasons), "message_id": None,
              "digest": None, "done_at": None}
    record.update(ctx.overseerr.details("tv", details["id"]))
    return record


request = app_commands.Group(name="request", description="Request new content")


async def request_movie(interaction, title, command):
    await interaction.response.defer(ephemeral=True, thinking=True)
    ctx = p.Context()
    categories = ctx.settings["movie_commands"]
    category = categories[command]
    tmdb_id = await resolve(ctx, title, "movie")
    if tmdb_id is None:
        return await say(interaction, f"I couldn't find a movie called **{title}**.")
    details = await asyncio.to_thread(ctx.overseerr.get, f"/movie/{tmdb_id}")
    name = choice_label({**details, "mediaInfo": None})
    media = details.get("mediaInfo") or {}
    action = movie_action(media, bool(category["is_4k"]))
    found = None
    if media.get("status") in (AVAILABLE, PARTIAL):
        try:
            found = await asyncio.to_thread(ctx.overseerr.movie_file, media, False)
        except Exception:
            log.exception("looking up the copy of %s failed", name)
    if action == "request" and found and category["is_4k"] and command not in movie_upgrades(categories, found):
        return await say(interaction, f"**{name}** is already in Plex in 4K ({found[0]}).")
    if action == "request":
        return await create_movie_request(interaction, ctx, tmdb_id, category)
    if action == "have-4k":
        return await say(interaction, f"**{name}** is already in Plex in 4K.")
    if action == "join-4k" and (none := p.not_found(bot_state(interaction), tmdb_id)):
        have = none[1]["instead"]["have"]
        return await say(interaction, f"No such copy of **{name}** in 4K was found yet, but there is a better one than yours ({have}).",
                         view=Instead(tmdb_id, none[1]["instead"]["label"]))
    if action in ("join-hd", "join-4k"):
        return await join(interaction, ctx, "movie", tmdb_id, action == "join-4k")
    options = movie_upgrades(categories, found, p.upgrading(bot_state(interaction), "movie", tmdb_id, 1080))
    have = f" ({found[0]})" if found else ""
    if not options:
        return await say(interaction, f"**{name}** is already in Plex{have}. There is nothing better to get.")
    view = MovieUpgrade(tmdb_id, categories, options, media, found and found[0])
    await say(interaction, f"**{name}** is already in Plex{have}. Want an upgrade? The new copy replaces the old one.",
              view=view)


def movie_command(command, description):
    @request.command(name=command, description=description)
    @app_commands.describe(title="Start typing, then pick from the list")
    @app_commands.autocomplete(title=movie_autocomplete)
    async def handler(interaction: discord.Interaction, title: str):
        await request_movie(interaction, title, command)
    return handler


movie_command("movie", "Request a movie")
movie_command("movie-4k", "Request a movie in 4K")
movie_command("movie-ultra-quality", "Request a movie as a 4K remux")


@request.command(name="tv", description="Request a TV show")
@app_commands.describe(title="Start typing, then pick from the list")
@app_commands.autocomplete(title=tv_autocomplete)
async def request_tv(interaction: discord.Interaction, title: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    ctx = p.Context()
    tmdb_id = await resolve(ctx, title, "tv")
    if tmdb_id is None:
        return await say(interaction, f"I couldn't find a show called **{title}**.")
    details = await asyncio.to_thread(ctx.overseerr.get, f"/tv/{tmdb_id}")
    name = choice_label({**details, "mediaInfo": None})
    action, seasons = tv_action(details)
    # Overseerr calls a season "partial" or even "available" with aired episodes missing (VisionQuest, 2026-11:
    # E7/E8 grabbed as fakes, blocked at import, never searched again). Sonarr knows; offer to close the gap.
    if action in ("join", "offer-upgrade") and await offer_gaps(interaction, ctx, details, name):
        return
    if action == "join":
        await join(interaction, ctx, "tv", tmdb_id, False)
        return await offer_tv_upgrade(interaction, ctx, details, name)
    if action == "offer-upgrade":
        options, have = await asyncio.to_thread(tv_upgrades, ctx, details, bot_state(interaction))
        text = f"**{name}** is already in Plex" + (f": {have}." if have else ".")
        if options:
            return await say(interaction, text + " Want an upgrade? Each new copy replaces the old one.",
                             view=TvUpgrade(details, options))
        if p.upgrading(bot_state(interaction), "tv", tmdb_id, 1080):
            return await say(interaction, text + " Better copies are already being looked for.")
        return await say(interaction, text + " There is nothing better to get.")
    req = await asyncio.to_thread(submit_tv, ctx, tmdb_id, seasons, details.get("mediaInfo"))
    if req is None:
        await join(interaction, ctx, "tv", tmdb_id, False)
        return await offer_tv_upgrade(interaction, ctx, details, name)
    follow_up(ctx, details, seasons)
    message_id = await asyncio.to_thread(p.track_now, bot_state(interaction), ctx, req, [str(interaction.user.id)])
    await done(interaction, ctx, message_id)
    others = [s["seasonNumber"] for s in details.get("seasons") or []
              if s.get("seasonNumber", 0) > 0 and s["seasonNumber"] not in seasons]
    if others and await offer_gaps(interaction, ctx, details, name, others):
        return
    await offer_tv_upgrade(interaction, ctx, details, name)


@app_commands.command(name="issue", description="Report a problem with something in Plex")
@app_commands.describe(kind="Movie or show", title="Start typing, then pick from the list",
                       problem="What's wrong", details="Anything else worth knowing")
@app_commands.choices(kind=[app_commands.Choice(name="Movie", value="movie"),
                            app_commands.Choice(name="TV show", value="tv")],
                      problem=[app_commands.Choice(name=k.title(), value=k) for k in ISSUE_TYPES])
async def issue(interaction: discord.Interaction, kind: str, title: str, problem: str, details: str = ""):
    await interaction.response.defer(ephemeral=True, thinking=True)
    ctx = p.Context()
    tmdb_id = await resolve(ctx, title, kind)
    info = await asyncio.to_thread(ctx.overseerr.get, f"/{kind}/{tmdb_id}") if tmdb_id else {}
    media_id = (info.get("mediaInfo") or {}).get("id")
    if not media_id:
        return await say(interaction, f"I can't find **{title}** in Plex to report it.")
    message = f"{details or problem} (reported in Discord by {interaction.user.display_name})"
    await asyncio.to_thread(ctx.overseerr.post, "/issue",
                            {"issueType": ISSUE_TYPES[problem], "message": message, "mediaId": media_id})
    await say(interaction, "Reported. Thanks!")


@issue.autocomplete("title")
async def issue_title_autocomplete(interaction, current):
    return await autocomplete(interaction.namespace.kind or "movie", current)


@app_commands.command(name="help", description="Get the bot's help message")
async def help_command(interaction: discord.Interaction):
    await say(interaction, "\n".join([
        "**/request movie** - ask for a movie. If it's already in Plex you'll be offered what is better than that "
        "copy: 4K, or 1080p.",
        "**/request movie-4k** / **movie-ultra-quality** - straight to 4K / 4K remux.",
        "**/request tv** - ask for a show. If it's in Plex you'll be offered what is better than those copies: 4K, or 1080p; if aired "
        "episodes are missing you'll be offered to get them.",
        "**/issue** - report a problem with something in Plex.",
        "Each request gets a live status message in the channel that shows its progress and quality.",
    ]))


@app_commands.command(name="ping", description="Pong")
async def ping(interaction: discord.Interaction):
    await say(interaction, "Pong")


def may_pair(interaction):
    """Discord hides these commands from others, but a server can change that, so it is checked again here."""
    return interaction.permissions.administrator


@app_commands.command(name="pair", description="Connect an app such as VibeCast")
@app_commands.default_permissions(administrator=True)
async def pair(interaction: discord.Interaction):
    if not may_pair(interaction):
        return await say(interaction, "Only an administrator of this server can connect an app.")
    code = interaction.client.api.devices.new_code()
    link = interaction.client.api
    reach = link.given if link.anywhere else None
    if not reach:
        where = "The app finds Reelhound on the home network, or through a VPN to it."
    elif reach.opened or reach.given:
        where = "The app finds Reelhound by itself, at home or anywhere else."
    else:
        where = (f"The app finds Reelhound at home, and anywhere else once your router lets it in: if you haven't "
                 f"yet, forward TCP port {API_PORT} on the router to this machine's port {API_PORT}, straight through "
                 f"and not by a web proxy, or turn on UPnP there.")
    await say(interaction, f"Enter this code in the app within 5 minutes: **{code[:4]} {code[4:8]} {code[8:]}**\n"
                           f"It works once. Don't share it. {where}")


@app_commands.command(name="unpair", description="Disconnect every connected app")
@app_commands.default_permissions(administrator=True)
async def unpair(interaction: discord.Interaction):
    if not may_pair(interaction):
        return await say(interaction, "Only an administrator of this server can disconnect apps.")
    await say(interaction, f"Disconnected: {interaction.client.api.devices.forget_all()}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)
    logging.getLogger("discord").setLevel(logging.WARNING)
    settings = p.Context().settings
    for command in list(request.commands):  # only offer the movie commands that are set up
        if command.name != "tv" and command.name not in settings["movie_commands"]:
            request.remove_command(command.name)
    state = p.load_state()
    link = None
    if API_PORT:
        link = api.Api(sys.modules[__name__], state, api.Devices(os.path.join(DATA_DIR, "devices.json")),
                       anywhere=API_ACCESS == "anywhere", public=portmap.Reach(API_PORT, PUBLIC_ADDRESS))
    bot = Bot(state, link)
    for command in (request, issue, help_command, ping) + ((pair, unpair) if link else ()):
        bot.tree.add_command(command)
    bot.run(settings["discord"]["bot_token"], log_handler=None)


if __name__ == "__main__":
    main()
