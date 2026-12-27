#!/usr/bin/env python3
"""Live request status in Discord.

Watches Overseerr and keeps one Discord message per request up to date:

    requested -> approved -> searching -> downloading 43% -> in Plex

Usage:
    progress.py --check    verify the settings, Overseerr and Discord access; posts nothing
    progress.py --preview  print how the most recent requests would render; posts nothing
"""
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime

import config
from config import read_json

STATE_PATH = os.environ.get("STATE_PATH", "/config/state.json")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
# The bot adds who asked just after it makes a request. If a poll gets in between, hold the first post this
# long. A request made in Overseerr itself has nobody to mention and is posted after the same wait.
MENTION_WAIT_SECONDS = int(os.environ.get("MENTION_WAIT_SECONDS", "150"))
STALL_HOURS = float(os.environ.get("STALL_HOURS", "6"))
SEARCH_SECONDS = 180  # a search has begun by then, and what it found is in the queue
LOOK_LOWER_SECONDS = 300  # between two looks for a lesser copy, since each asks every indexer. See look_lower
MOVIE_1080_PROFILE = os.environ.get("MOVIE_1080_PROFILE", "HD")
GIVE_UP_DAYS = float(os.environ.get("GIVE_UP_DAYS", "30"))
KEEP_DONE_DAYS = 7
DRY_RUN = os.environ.get("DRY_RUN") == "1"

DISCORD_API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/channelcat2/overseerr-discord-bot, 1.0)"
TMDB_POSTER = "https://image.tmdb.org/t/p/w342"

# Overseerr enums, from server/constants/media.ts.
REQ_PENDING, REQ_APPROVED, REQ_DECLINED, REQ_FAILED, REQ_COMPLETED = 1, 2, 3, 4, 5
MEDIA_PARTIAL, MEDIA_AVAILABLE = 4, 5

FINAL_STAGES = {"available", "declined", "failed", "removed", "abandoned"}
COLORS = {
    "pending": 0x95A5A6,
    "searching": 0x3498DB,
    "stalled": 0xE67E22,
    "downloading": 0xF1C40F,
    "importing": 0x9B59B6,
    "partial": 0x1ABC9C,
    "available": 0x2ECC71,
    "declined": 0xE74C3C,
    "failed": 0xE74C3C,
    "removed": 0x95A5A6,
    "abandoned": 0x95A5A6,
}

log = logging.getLogger("progress")


def ts(iso):
    """Overseerr ISO timestamp -> unix seconds, or None."""
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Status logic. Pure functions: no I/O, exercised directly by the tests.
# ---------------------------------------------------------------------------

def requested_seasons(req):
    return sorted(s["seasonNumber"] for s in req.get("seasons") or [])


def compute(req, track, now):
    """Work out where a request stands.

    req   - Overseerr MediaRequest, or None if the request has been deleted.
    track - this service's saved record for the request. Updated in place with facts
            that must outlive a single poll (when it was approved, whether a download
            was ever seen).
    """
    if req is None:
        return {"stage": "removed"}

    media = req.get("media") or {}
    is4k = bool(req.get("is4k"))
    status_key = "status4k" if is4k else "status"
    result = {"stage": None, "plex_url": media.get("plexUrl4k" if is4k else "plexUrl")}

    seasons = requested_seasons(req) if media.get("mediaType") == "tv" else []
    if seasons:
        by_number = {s["seasonNumber"]: s.get(status_key) for s in media.get("seasons") or []}
        # A season still airing sits at "partially available" until its last episode lands.
        result["seasons"] = {
            n: "available" if by_number.get(n) == MEDIA_AVAILABLE
            else "partial" if by_number.get(n) == MEDIA_PARTIAL
            else "missing"
            for n in seasons
        }
        available = (all(v == "available" for v in result["seasons"].values())
                     or media.get(status_key) == MEDIA_AVAILABLE)
        some_in_plex = any(v != "missing" for v in result["seasons"].values())
    else:
        available = media.get(status_key) == MEDIA_AVAILABLE
        some_in_plex = False

    status = req.get("status")
    if status == REQ_DECLINED:
        return dict(result, stage="declined")
    if available:
        return dict(result, stage="available")
    if status == REQ_FAILED:
        return dict(result, stage="failed")
    # Give up only on unfinished requests, and only after a month with nothing visibly
    # happening - an airing season can legitimately take ten weeks.
    if now - (track.get("last_change") or track["created"]) > GIVE_UP_DAYS * 86400:
        return dict(result, stage="abandoned", some_in_plex=some_in_plex)
    if status == REQ_PENDING:
        return dict(result, stage="pending")

    # Approved (or completed but not yet showing as available).
    if track.get("approved_at") is None:
        track["approved_at"] = ts(req.get("updatedAt")) or track["created"]

    items = media.get("downloadStatus4k" if is4k else "downloadStatus") or []
    if seasons:
        items = [i for i in items if not i.get("episode") or i["episode"].get("seasonNumber") in seasons]

    if items:
        track["ever_downloaded"] = True
        track["release_quality"] = next(
            (q for q in (release_quality(i.get("title")) for i in items) if q), track.get("release_quality"))
        size = sum(i.get("size") or 0 for i in items)
        left = sum(i.get("sizeLeft") or 0 for i in items)
        states = {str(i.get("status") or "").lower() for i in items}
        etas = [t for t in (ts(i.get("estimatedCompletionTime")) for i in items) if t]
        if states <= {"completed"}:
            return dict(result, stage="importing")
        return dict(
            result,
            stage="downloading",
            percent=0.0 if size <= 0 else max(0.0, min(1.0, (size - left) / size)),
            eta=max(etas) if etas else None,
            episodes=sum(1 for i in items if i.get("episode")),
            queue_state=("problem" if states & {"warning", "failed"}
                         else "paused" if states <= {"paused"}
                         else "queued" if states <= {"queued", "delay"}
                         else "downloading"),
        )

    if some_in_plex:
        return dict(result, stage="partial")
    if track.get("ever_downloaded"):
        return dict(result, stage="importing")
    if now - track["approved_at"] > STALL_HOURS * 3600:
        return dict(result, stage="stalled", hours=int((now - track["approved_at"]) // 3600))
    return dict(result, stage="searching")


def passing(rejection):
    """Radarr only refuses the release because of the profile the movie has now, or of its present file. An upgrade changes both."""
    text = str(rejection.get("reason") if isinstance(rejection, dict) else rejection).lower()
    return "wanted in profile" in text or text.startswith("existing file") or "not monitored" in text


def season_label(numbers):
    if not numbers:
        return ""
    if len(numbers) == 1:
        return f"Season {numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"Seasons {numbers[0]}–{numbers[-1]}"
    return "Seasons " + ", ".join(str(n) for n in numbers)


def release_quality(title):
    """Release name -> short quality label, e.g. '2160p BluRay Remux · HDR · DV'. None if nothing recognisable."""
    t = (title or "").lower().replace("_", ".")
    res = next((label for pattern, label in (
        (r"2160p|\b4k\b|\buhd\b", "2160p"), (r"1080[pi]", "1080p"), (r"720p", "720p"), (r"576p|480p", "SD"),
    ) if re.search(pattern, t)), None)
    source = next((label for pattern, label in (
        (r"remux", "BluRay Remux"), (r"blu-?ray|bdrip|brrip|\bbd\b", "BluRay"), (r"web-?dl", "WEB-DL"),
        (r"webrip|\bweb\b", "WEBRip"), (r"hdtv", "HDTV"), (r"dvd", "DVD"),
    ) if re.search(pattern, t)), None)
    extras = [label for pattern, label in ((r"\bhdr|hdr10", "HDR"), (r"\bdv\b|dovi|dolby.?vision", "DV"))
              if re.search(pattern, t)]
    base = " ".join(x for x in (res, source) if x)
    return " · ".join([base] + extras) if base else None


def quality_line(track, stage):
    s = stage["stage"]
    if track.get("file_quality") and s in ("available", "partial"):
        return f"\U0001f39e️ {track['file_quality']}"
    if track.get("release_quality") and s in ("downloading", "importing", "available", "partial"):
        return f"\U0001f39e️ {track['release_quality']}"
    if track.get("wanted_quality"):
        have = f" (have {track['upgrade_from']})" if track.get("upgrade_from") else ""
        return f"\U0001f39e️ {track['wanted_quality']} wanted{have}"
    return None


def bar(fraction, width=12):
    filled = int(round(fraction * width))
    return "▓" * filled + "░" * (width - filled)


def render(track, stage):
    """Build the Discord message body for a request at a given stage."""
    s = stage["stage"]
    mentions = track.get("mentions") or []
    lines = []

    if mentions:
        lines.append("Requested by " + " ".join(f"<@{u}>" for u in mentions))
    elif track.get("requested_by"):
        lines.append(f"Requested by {track['requested_by']}")
    quality = quality_line(track, stage)
    if quality:
        lines.append(quality)
    lines.append("")

    lines.append(f"✅ Requested <t:{track['created']}:R>")

    if s == "pending":
        lines.append("⏳ Waiting for approval")
    elif s == "declined":
        lines.append("❌ Declined")
    elif s == "removed":
        lines.append("❌ Request was removed")
    else:
        lines.append("✅ Approved")

    if s == "failed":
        lines.append("❌ Couldn't be sent to Sonarr/Radarr - check Overseerr")
    elif s == "searching":
        lines.append("\U0001f50e Searching for a release…")
    elif s == "stalled":
        lines.append("⚠️ No release found yet - still looking" + (f" ({stage['hours']}h)" if stage["hours"] else ""))
    elif s == "downloading":
        label = {"paused": "Paused", "queued": "Queued"}.get(stage["queue_state"], "Downloading")
        line = f"⏳ {label}  {bar(stage['percent'])}  {stage['percent'] * 100:.0f}%"
        if stage.get("episodes"):
            line += f"  ·  {stage['episodes']} episode{'s' if stage['episodes'] != 1 else ''}"
        if stage.get("eta") and stage["queue_state"] == "downloading":
            line += f"  ·  done <t:{stage['eta']}:R>"
        lines.append(line)
        if stage["queue_state"] == "problem":
            lines.append("⚠️ The download client is reporting a problem")
    elif s in ("importing", "available"):
        lines.append("✅ Downloaded")
    elif s == "partial":
        lines.append("✅ Downloaded so far")
    elif s == "abandoned":
        lines.append(f"⬜ Stopped tracking after {GIVE_UP_DAYS:.0f} quiet days")
    else:
        lines.append("⬜ Download")

    if track.get("episodes"):
        lines.append(f"⬆️ {track.get('upgraded', 0)} of {len(track['episodes'])} episodes in {track['wanted_quality']}")

    plex = stage.get("plex_url")

    def linked(text):
        return f"[{text}]({plex})" if plex else text

    if s == "available":
        lines.append("✅ " + linked("In Plex"))
    elif s == "importing":
        lines.append("⏳ Adding to Plex…")
    elif s == "partial":
        lines.append("\U0001f7e1 " + linked("Partly in Plex") + " - more episodes as they air")
    elif s == "abandoned" and stage.get("some_in_plex"):
        lines.append("\U0001f7e1 " + linked("Partly in Plex"))
    else:
        lines.append("⬜ In Plex")

    seasons = stage.get("seasons") or {}
    if len(seasons) > 1 and s != "available" and any(v != "missing" for v in seasons.values()):
        icons = {"available": "✅", "partial": "\U0001f7e1", "missing": "⏳"}
        lines.append("")
        lines.append("  ·  ".join(f"S{n} {icons[v]}" for n, v in seasons.items()))

    icon = "\U0001f4fa" if track["media_type"] == "tv" else "\U0001f3ac"
    title = f"{icon} {track['title']}"
    if track.get("year"):
        title += f" ({track['year']})"
    if track.get("season_label"):
        title += f" — {track['season_label']}"

    embed = {"title": title[:256], "description": "\n".join(lines), "color": COLORS[s]}
    if track.get("poster"):
        embed["thumbnail"] = {"url": TMDB_POSTER + track["poster"]}
    return {
        # Mentions in content ping once, on the first post; edits never re-ping.
        "content": " ".join(f"<@{u}>" for u in mentions),
        "embeds": [embed],
        "allowed_mentions": {"parse": [], "users": mentions[:100]},
    }


def digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


def http(method, url, headers, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode(errors="replace")) from None


def episode_copies(base, headers, series_id):
    """{episode id: (season, lines of its copy)} for the episodes that Sonarr has files of, without specials."""
    lines = {f["id"]: ((f.get("quality") or {}).get("quality") or {}).get("resolution") or 0
             for f in http("GET", f"{base}/episodefile?seriesId={series_id}", headers)}
    return {e["id"]: (e["seasonNumber"], lines[e["episodeFileId"]])
            for e in http("GET", f"{base}/episode?seriesId={series_id}", headers)
            if e["seasonNumber"] > 0 and e.get("episodeFileId") in lines}


class Overseerr:
    def __init__(self, cfg):
        self.base = cfg["url"].rstrip("/") + "/api/v1"
        self.headers = {"X-Api-Key": cfg["api_key"], "Accept": "application/json"}

    def get(self, path):
        return http("GET", self.base + path, self.headers)

    def recent_requests(self, take=50):
        return self.get(f"/request?take={take}&skip=0&sort=added&filter=all")["results"]

    def request(self, request_id):
        try:
            return self.get(f"/request/{request_id}")
        except HttpError as e:
            if e.status == 404:
                return None
            raise

    def post(self, path, body):
        return http("POST", self.base + path, self.headers, body)

    def delete(self, path):
        return http("DELETE", self.base + path, self.headers)

    def details(self, media_type, tmdb_id):
        d = self.get(f"/{media_type}/{tmdb_id}")
        date = d.get("releaseDate") or d.get("firstAirDate") or ""
        return {"title": d.get("title") or d.get("name") or f"TMDB {tmdb_id}",
                "year": date[:4] or None, "poster": d.get("posterPath")}

    def search(self, query):
        # Overseerr rejects '+' for spaces and some unescaped punctuation; encode everything.
        return self.get("/search?page=1&query=" + urllib.parse.quote(query, safe=""))["results"]

    def profile_name(self, kind, server_id, profile_id):
        """Arr quality profile name for a request, e.g. '4K Remux'. kind is 'radarr' or 'sonarr'."""
        if server_id is None:
            server_id = next((s["id"] for s in self.get(f"/settings/{kind}") if s.get("isDefault") and not s.get("is4k")), 0)
        svc = self.get(f"/service/{kind}/{server_id}")
        if profile_id is None:
            profile_id = (svc.get("server") or {}).get("activeProfileId")
        return next((p["name"] for p in svc.get("profiles") or [] if p["id"] == profile_id), None)

    def arr(self, kind, media, is4k):
        """(base url, headers, arr's id for this title) for the Radarr/Sonarr that holds it, or None."""
        service_id = media.get("serviceId4k" if is4k else "serviceId")
        item_id = media.get("externalServiceId4k" if is4k else "externalServiceId")
        if service_id is None or item_id is None:
            return None
        cfg = next((s for s in self.get(f"/settings/{kind}") if s["id"] == service_id), None)
        if not cfg:
            return None
        base = f"{'https' if cfg.get('useSsl') else 'http'}://{cfg['hostname']}:{cfg['port']}{cfg.get('baseUrl') or ''}/api/v3"
        return base, {"X-Api-Key": cfg["apiKey"]}, item_id

    def movie_file(self, media, is4k):
        """(quality name, resolution) of the file Radarr has, e.g. ('WEBDL-720p', 720); None if Radarr has
        no file or doesn't know the movie."""
        found = self.arr("radarr", media, is4k)
        if not found:
            return None
        base, headers, movie_id = found
        quality = ((http("GET", f"{base}/movie/{movie_id}", headers).get("movieFile") or {}).get("quality") or {}).get("quality")
        return (quality["name"], quality.get("resolution") or 0) if quality else None

    def episode_copies(self, media):
        """See episode_copies; {} if Sonarr can't be asked about the show."""
        found = self.arr("sonarr", media, False)
        return episode_copies(*found) if found else {}

    def still_searching(self, media, commands):
        """Whether Sonarr still works on one of these searches. It forgets old ones, which are over then."""
        found = self.arr("sonarr", media, False)
        for number in commands if found else ():
            try:
                if http("GET", f"{found[0]}/command/{number}", found[1]).get("status") in ("queued", "started"):
                    return True
            except HttpError as e:
                if e.status != 404:
                    raise
        return False

    def movie_searching(self, media, is4k):
        """Whether Radarr is searching for this movie right now. True as well when Radarr can't say yet."""
        found = self.arr("radarr", media, is4k)
        if not found:
            return True
        base, headers, movie_id = found
        return any(c.get("name") == "MoviesSearch" and c.get("status") in ("queued", "started")
                   and movie_id in ((c.get("body") or {}).get("movieIds") or []) for c in http("GET", f"{base}/command", headers))

    def lines_on_offer(self, media, have):
        """The resolutions above have, such as {1080, 2160}, that the indexers have releases of which Radarr would take for this
        movie. It asks all of them, which can take a minute. At 1080p only what MOVIE_1080_PROFILE allows counts."""
        base, headers, movie_id = self.arr("radarr", media, False)
        profile = next((q for q in http("GET", f"{base}/qualityprofile", headers) if q["name"] == MOVIE_1080_PROFILE), {"items": []})
        allowed = {q["quality"]["id"] for item in profile["items"] if item.get("allowed") for q in item.get("items") or [item]}
        out = set()
        for r in http("GET", f"{base}/release?movieId={movie_id}", headers, timeout=150) or []:
            quality = (r.get("quality") or {}).get("quality") or {}
            lines = quality.get("resolution") or 0
            if lines > have and (lines != 1080 or quality.get("id") in allowed) and all(map(passing, r.get("rejections") or [])):
                out.add(lines)
        return out

    def movie_file_quality(self, media, is4k):
        """Quality of the file Radarr has for this movie, e.g. 'Bluray-2160p', or None."""
        found = self.movie_file(media, is4k)
        return found[0] if found else None

    def live_downloads(self, media, is4k):
        """Download items straight from the Radarr/Sonarr queue, shaped like Overseerr's downloadStatus.

        Overseerr's own copy lags badly (an ETA of 1.5 days for a torrent qBittorrent says is 20 minutes
        from done), so this is preferred. None if the arr can't be asked; [] if nothing is queued.
        """
        kind = "sonarr" if media.get("mediaType") == "tv" else "radarr"
        found = self.arr(kind, media, is4k)
        if not found:
            return None
        base, headers, item_id = found
        query = f"seriesIds={item_id}&includeEpisode=true" if kind == "sonarr" else f"movieIds={item_id}"
        records = http("GET", f"{base}/queue?pageSize=500&{query}", headers).get("records") or []
        return [{"size": r.get("size"), "sizeLeft": r.get("sizeleft"), "status": r.get("status"),
                 "estimatedCompletionTime": r.get("estimatedCompletionTime"), "title": r.get("title"),
                 "episode": r.get("episode")} for r in records]


class Discord:
    def __init__(self, token):
        self.headers = {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}

    def call(self, method, path, body=None):
        for _ in range(4):
            try:
                return http(method, DISCORD_API + path, self.headers, body)
            except HttpError as e:
                if e.status != 429:
                    raise
                time.sleep(2)
        raise HttpError(429, "still rate limited after retries")

    def post(self, channel_id, payload):
        return self.call("POST", f"/channels/{channel_id}/messages", payload)["id"]

    def edit(self, channel_id, message_id, payload):
        """Returns False if the message is gone (deleted in Discord)."""
        try:
            self.call("PATCH", f"/channels/{channel_id}/messages/{message_id}", payload)
            return True
        except HttpError as e:
            if e.status in (403, 404):
                return False
            raise


class DryRunDiscord:
    def post(self, channel_id, payload):
        log.info("DRY RUN post -> %s\n%s", channel_id, json.dumps(payload, indent=1, ensure_ascii=False))
        return f"dry-{int(time.time() * 1000)}"

    def edit(self, channel_id, message_id, payload):
        log.info("DRY RUN edit %s\n%s", message_id, json.dumps(payload, indent=1, ensure_ascii=False))
        return True


# ---------------------------------------------------------------------------
# Poll loop
# ---------------------------------------------------------------------------

def load_state():
    try:
        return read_json(STATE_PATH)
    except FileNotFoundError:
        return {"version": 1, "high_water": None, "tracked": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_PATH)


def new_record(r, overseerr, now, mentions=()):
    """Tracking record for an Overseerr request."""
    media = r.get("media") or {}
    media_type = media.get("mediaType") or r.get("type")
    record = {
        "media_type": media_type,
        "tmdb_id": media.get("tmdbId"),
        "is4k": bool(r.get("is4k")),
        "profile_id": r.get("profileId"),
        "created": ts(r.get("createdAt")) or now,
        "requested_by": (r.get("requestedBy") or {}).get("displayName"),
        "season_label": season_label(requested_seasons(r)) if media_type == "tv" else "",
        "mentions": sorted(mentions),
        "message_id": None,
        "digest": None,
        "done_at": None,
    }
    try:
        record.update(overseerr.details(media_type, record["tmdb_id"]))
    except Exception as e:  # a missing poster is not worth dropping the request over
        log.warning("details lookup failed for request #%s: %s", r["id"], e)
        record.update(title=f"TMDB {record['tmdb_id']}", year=None, poster=None)
    try:
        name = overseerr.profile_name("radarr" if media_type == "movie" else "sonarr",
                                      r.get("serverId"), r.get("profileId"))
        record["wanted_quality"] = {"Any": "Best available", "Best Available": "Best available"}.get(name, name)
    except Exception as e:
        log.warning("profile lookup failed for request #%s: %s", r["id"], e)
    log.info("tracking request #%s: %s %s", r["id"], record["title"], record["season_label"])
    return record


def poll(state, now, overseerr, discord, channel_id):
    recent = overseerr.recent_requests()
    tracked = state["tracked"]

    # First run: remember where the request history ends and announce nothing old.
    if state["high_water"] is None:
        state["high_water"] = max((r["id"] for r in recent), default=0)
        log.info("baseline set at request #%s; only newer requests will be tracked", state["high_water"])
        return

    for r in sorted(recent, key=lambda r: r["id"]):
        if r["id"] <= state["high_water"]:
            continue
        state["high_water"] = r["id"]
        if str(r["id"]) in tracked:  # made through the bot, which tracked it already
            continue
        tracked[str(r["id"])] = new_record(r, overseerr, now)

    by_id = {r["id"]: r for r in recent}
    for rid, track in list(tracked.items()):
        if track["done_at"]:
            if now - track["done_at"] > KEEP_DONE_DAYS * 86400:
                del tracked[rid]
            continue
        # One bad request must not abort the rest: a message posted earlier in this
        # poll has to have its ID saved, or it gets posted again next cycle.
        try:
            update_request(rid, track, by_id, now, overseerr, discord, channel_id)
        except Exception:
            log.exception("request #%s: update failed; retrying next cycle", rid)


def upgrade_request(track, overseerr):
    """An in-place upgrade has no Overseerr request; stand one in so compute() can track it.

    It counts as in Plex once Radarr's file, or Sonarr's of every episode, reaches the target resolution.
    """
    if track["media_type"] == "tv":
        media = {"mediaType": "tv", "serviceId": track["service_id"], "externalServiceId": track["arr_id"], "downloadStatus": []}
        copies = overseerr.episode_copies(media)
        track["upgraded"] = sum(copies.get(e, (0, 0))[1] >= track["target_resolution"] for e in track["episodes"])
        if track["upgraded"] == len(track["episodes"]):
            media["status"] = MEDIA_AVAILABLE
            track["file_quality"] = track["wanted_quality"]
        return {"status": REQ_APPROVED, "is4k": False, "media": media}
    media = {"mediaType": "movie", "serviceId": track["service_id"], "externalServiceId": track["arr_id"],
             "downloadStatus": []}
    found = overseerr.movie_file(media, False)
    if found and found[1] >= track["target_resolution"]:
        media["status"] = MEDIA_AVAILABLE
        track["file_quality"] = found[0]
    return {"status": REQ_APPROVED, "is4k": False, "media": media}


def stage_of(rid, track, by_id, now, overseerr):
    """(request, stage): where a request stands now. Updates the record with what it learns."""
    if track.get("kind") == "upgrade":
        req = upgrade_request(track, overseerr)
    else:
        # Overseerr's request list omits media.seasons, so TV needs the full record to see
        # which seasons are in Plex. Movies are complete in the list.
        req = by_id.get(int(rid))
        if req is None or track["media_type"] == "tv":
            req = overseerr.request(int(rid))

    if req is not None and req.get("media"):
        is4k = bool(req.get("is4k"))
        try:
            live = overseerr.live_downloads(req["media"], is4k)
        except Exception as e:
            live = None
            log.warning("request #%s: arr queue lookup failed, using Overseerr's: %s", rid, e)
        if live is not None:
            if track.get("target_resolution") == 2160:  # what else comes for the show is not the upgrade
                live = [i for i in live if (release_quality(i.get("title")) or "").startswith("2160p")]
            req = dict(req, media=dict(req["media"], **{"downloadStatus4k" if is4k else "downloadStatus": live}))

    stage = compute(req, track, now)
    if track.get("episodes") and stage["stage"] in ("searching", "importing", "stalled") and not req["media"]["downloadStatus"]:
        # Nothing is coming in. Once the searches are over, and what they found had time to get into the queue, there is no better copy yet of what is left. Sonarr keeps looking.
        looking = now - track["created"] < 180 or overseerr.still_searching(req["media"], track.get("searches") or [])
        stage = dict(stage, stage="searching" if looking else "stalled", hours=int((now - track["created"]) // 3600))
    if stage["stage"] == "searching" and track["media_type"] == "movie" and track.get("is4k") and now - track["created"] >= SEARCH_SECONDS:
        try:
            if not overseerr.movie_searching(req["media"], True):  # it is over and brought nothing, so there is no need to wait for hours to say so
                stage = dict(stage, stage="stalled", hours=int((now - track["created"]) // 3600))
        except Exception as e:
            log.warning("request #%s: radarr command lookup failed: %s", rid, e)
    if stage["stage"] == "importing" and track["media_type"] == "movie" and req is not None:
        # Overseerr only notices a new *version* of a movie Plex already had (4K beside HD) in its nightly
        # full scan. Radarr having the file is enough: the remux-fix hook has Plex scan it within a minute.
        try:
            found = overseerr.movie_file(req.get("media") or {}, bool(req.get("is4k")))
        except Exception as e:
            found = None
            log.warning("request #%s: radarr file lookup failed: %s", rid, e)
        if found:
            track["file_quality"] = found[0]
            stage = dict(stage, stage="available")
    return req, stage


def update_request(rid, track, by_id, now, overseerr, discord, channel_id):
    req, stage = stage_of(rid, track, by_id, now, overseerr)
    final = stage["stage"] in FINAL_STAGES
    track["stage"] = stage["stage"]
    if stage["stage"] != "stalled" and open_question(track):  # a 4K copy came after all, or nobody wants one any more
        close_question(track, discord, channel_id, "This is settled: " + (
            "a 4K copy was found after all." if stage["stage"] in ("downloading", "importing", "available") else "the request is no longer open."))
    if stage["stage"] == "available" and track["media_type"] == "movie" and not track.get("file_quality"):
        try:
            track["file_quality"] = overseerr.movie_file_quality(req.get("media") or {}, bool(req.get("is4k")))
        except Exception as e:
            log.warning("request #%s: file quality lookup failed: %s", rid, e)

    if track["message_id"] is None:
        if stage["stage"] in ("available", "removed", "abandoned"):
            track["done_at"], track["ended"] = now, stage["stage"]  # finished before we ever spoke up
            return
        if not track["mentions"] and now - track["created"] < MENTION_WAIT_SECONDS:
            return
        payload = render(track, stage)
        track["message_id"] = discord.post(channel_id, payload)
        track["digest"] = digest(payload)
        track["last_change"] = now
        log.info("request #%s: posted (%s)", rid, stage["stage"])
    else:
        payload = render(track, stage)
        d = digest(payload)
        if d != track["digest"]:
            if discord.edit(channel_id, track["message_id"], payload):
                track["digest"] = d
                track["last_change"] = now
                log.info("request #%s: updated (%s)", rid, stage["stage"])
            else:
                log.info("request #%s: message deleted in Discord; no longer tracking", rid)
                final = True

    if final:
        track["done_at"], track["ended"] = now, stage["stage"]


# ---- No 4K copy found: a lesser one instead? ----
#
# track["instead"] is {"option", "label", "have", "question", "answer"} once there is something to ask, and None when there is not.
# option: "1080p", or "movie-4k" when only the remux is missing. answer: None until somebody says yes or no.

def open_question(track):
    return bool(track.get("instead")) and track["instead"]["answer"] is None


def question(rid, track):
    """The message that asks, with its two buttons, which bot.py answers."""
    i = track["instead"]
    title = track["title"] + (f" ({track['year']})" if track.get("year") else "")
    pings = " ".join(f"<@{u}>" for u in track["mentions"])
    missing, there = ("4K Remux", "a regular 4K copy") if i["option"] == "movie-4k" else ("4K", "one in 1080p")
    payload = {
        "content": f"{pings} No {missing} copy of **{title}** was found, but there is {there}. The one in Plex is {i['have']}. "
                   f"Upgrade to that instead?".strip(),
        "components": [{"type": 1, "components": [
            {"type": 2, "style": 1, "label": i["label"], "custom_id": f"instead:yes:{rid}"},
            {"type": 2, "style": 2, "label": f"Keep looking for {missing}", "custom_id": f"instead:no:{rid}"}]}],
        "allowed_mentions": {"parse": [], "users": track["mentions"][:100]}}
    if track.get("message_id"):
        payload["message_reference"] = {"message_id": track["message_id"], "fail_if_not_exists": False}
    return payload


def close_question(track, discord, channel_id, text):
    """Takes the buttons away and says what came of it."""
    i = track["instead"]
    i["answer"] = i["answer"] or "over"
    if i.get("question"):
        try:
            discord.edit(channel_id, i["question"], {"content": f"**{track['title']}**: {text}", "components": [], "allowed_mentions": {"parse": []}})
        except Exception as e:
            log.warning("couldn't close the question about %s: %s", track["title"], e)


def lesser(ctx, track):
    """What to offer for a 4K movie that wasn't found, as track["instead"], or None. Only what is better than the copy in Plex."""
    media = ctx.overseerr.get(f"/movie/{track['tmdb_id']}").get("mediaInfo") or {}
    have = ctx.overseerr.movie_file(media, False)
    commands = ctx.settings["movie_commands"]
    remux = "movie-4k" in commands and track.get("profile_id") is not None \
        and track["profile_id"] == (commands.get("movie-ultra-quality") or {}).get("profile_id")
    if not have or have[1] >= (2160 if remux else 1080):
        return None  # nothing there to upgrade, or it is as good already
    lines = ctx.overseerr.lines_on_offer(media, have[1])
    option = "movie-4k" if remux and 2160 in lines else "1080p" if 1080 in lines else None
    return option and {"option": option, "label": f"Upgrade to {'4K' if option == 'movie-4k' else option} instead", "have": have[0], "question": None, "answer": None}


def look_lower(state, ctx, now):
    """Looks once for each 4K movie that wasn't found whether there is a lesser copy, and asks about it. One at a time, the
    newest first, and without STATE_LOCK while the indexers are asked."""
    with STATE_LOCK:
        if now - state.get("looked_lower", 0) < LOOK_LOWER_SECONDS:
            return
        waiting = [(t["created"], rid) for rid, t in state["tracked"].items()
                   if t["media_type"] == "movie" and t.get("is4k") and not t["done_at"] and t.get("stage") == "stalled"
                   and "instead" not in t and t.get("lower_tries", 0) < 3]
        if not waiting:
            return
        rid = max(waiting)[1]
        track = state["tracked"][rid]
        state["looked_lower"], track["lower_tries"] = now, track.get("lower_tries", 0) + 1
    try:
        found = lesser(ctx, track)
    except Exception as e:
        return log.warning("request #%s: looking for a lesser copy failed: %s", rid, e)
    with STATE_LOCK:
        if track["done_at"] or track.get("stage") != "stalled":
            return
        track["instead"] = found
        log.info("request #%s: no 4K, %s", rid, f"asking about {found['option']}" if found else "and nothing else that is better")
        if found:
            found["question"] = ctx.discord.post(ctx.channel_id, question(rid, track))


def not_found(state, tmdb_id):
    """(rid, record) of the 4K request of a movie that found nothing while something lesser is there, or None."""
    with STATE_LOCK:
        return next(((rid, t) for rid, t in state["tracked"].items() if (t["media_type"], t["tmdb_id"]) == ("movie", tmdb_id)
                     and not t["done_at"] and t.get("instead") and t.get("stage") == "stalled"), None)


# The bot thread and the poll loop both change the state; hold this around any change.
STATE_LOCK = threading.Lock()


class Context:
    """Clients built from config.json, re-read on every use so config edits apply."""
    def __init__(self):
        self.settings = settings = config.load()
        self.overseerr = Overseerr(settings["overseerr"])
        self.discord = DryRunDiscord() if DRY_RUN else Discord(settings["discord"]["bot_token"])
        self.channel_id = settings["discord"]["channel_id"]


def poll_once(state):
    with STATE_LOCK:
        try:
            ctx = Context()
            poll(state, int(time.time()), ctx.overseerr, ctx.discord, ctx.channel_id)
        except Exception:
            log.exception("poll failed; retrying next cycle")
        finally:
            try:
                save_state(state)
            except OSError:
                log.exception("could not save state")
    try:
        look_lower(state, Context(), int(time.time()))
        with STATE_LOCK:
            save_state(state)
    except Exception:
        log.exception("looking for lesser copies failed")


def track_now(state, ctx, req, mentions, message_id=None):
    """Track a request the bot just made and post its status message straight away, or go on with that message."""
    with STATE_LOCK:
        rid = str(req["id"])
        now = int(time.time())
        if rid not in state["tracked"]:
            state["tracked"][rid] = new_record(req, ctx.overseerr, now, mentions)
        track = state["tracked"][rid]
        track["mentions"] = sorted(set(track["mentions"]) | set(mentions))
        track["message_id"] = track["message_id"] or message_id
        update_request(rid, track, {}, now, ctx.overseerr, ctx.discord, ctx.channel_id)
        save_state(state)
        return track.get("message_id")


def track_upgrade(state, ctx, record):
    """Track an in-place upgrade the bot just started and post its status message straight away. It takes the place of an
    earlier one of the same title."""
    with STATE_LOCK:
        for old in state["tracked"].values():
            if old.get("kind") == "upgrade" and not old["done_at"] \
                    and (old["media_type"], old["tmdb_id"]) == (record["media_type"], record["tmdb_id"]):
                old["done_at"], old["ended"] = int(time.time()), "replaced"
        rid = f"upgrade-{record['service_id']}-{record['arr_id']}-{int(time.time())}"
        state["tracked"][rid] = record
        update_request(rid, record, {}, int(time.time()), ctx.overseerr, ctx.discord, ctx.channel_id)
        save_state(state)
        return record.get("message_id")


def upgrading(state, media_type, tmdb_id, lines):
    """Whether better copies of the title, of at least that many lines, are being looked for or fetched in place."""
    with STATE_LOCK:
        return any(t.get("kind") == "upgrade" and (t["media_type"], t["tmdb_id"]) == (media_type, tmdb_id)
                   and not t["done_at"] and t["target_resolution"] >= lines for t in state["tracked"].values())


def add_mention(state, ctx, media_type, tmdb_id, is4k, user_id):
    """Add someone to the open status message for this title. Returns its message id, or None."""
    with STATE_LOCK:
        for rid, track in state["tracked"].items():
            if (track["media_type"], track["tmdb_id"], bool(track.get("is4k"))) == (media_type, tmdb_id, is4k) \
                    and not track["done_at"] and track["message_id"]:
                track["mentions"] = sorted(set(track["mentions"]) | {str(user_id)})
                update_request(rid, track, {}, int(time.time()), ctx.overseerr, ctx.discord, ctx.channel_id)
                save_state(state)
                return track["message_id"]
    return None


def run_forever(state=None):
    state = state if state is not None else load_state()
    log.info("starting; state=%s poll=%ss dry_run=%s", STATE_PATH, POLL_SECONDS, DRY_RUN)
    while True:
        poll_once(state)
        time.sleep(POLL_SECONDS)


def check():
    ctx = Context()
    channel, ovs, d = ctx.channel_id, ctx.overseerr, Discord(ctx.settings["discord"]["bot_token"])
    print("Overseerr:", ovs.get("/status").get("version"), "| requests visible:", len(ovs.recent_requests(5)))
    me = d.call("GET", "/users/@me")
    ch = d.call("GET", f"/channels/{channel}")
    print(f"Discord bot: {me['username']} | channel: #{ch.get('name')} ({channel})")
    print("state path writable:", os.access(os.path.dirname(STATE_PATH) or ".", os.W_OK))


def preview(count=5):
    ovs = Context().overseerr
    now = int(time.time())
    for r in ovs.recent_requests(count):
        if r["media"]["mediaType"] == "tv":
            r = ovs.request(r["id"])
        media = r["media"]
        track = {"media_type": media["mediaType"], "tmdb_id": media["tmdbId"],
                 "created": ts(r["createdAt"]), "last_change": now, "mentions": [],
                 "requested_by": (r.get("requestedBy") or {}).get("displayName"),
                 "season_label": season_label(requested_seasons(r)) if media["mediaType"] == "tv" else ""}
        track.update(ovs.details(media["mediaType"], media["tmdbId"]))
        stage = compute(r, track, now)
        embed = render(track, stage)["embeds"][0]
        print(f"--- request #{r['id']}  [{stage['stage']}] ---\n{embed['title']}\n{embed['description']}\n")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if "--check" in sys.argv:
        check()
    elif "--preview" in sys.argv:
        preview()
    else:
        run_forever()
