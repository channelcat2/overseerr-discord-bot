"""A small API that lets an app such as VibeCast browse, request and follow downloads.

Off unless API_PORT is set. Only the home network may use it, unless API_ACCESS=anywhere. Always encrypted, with a
certificate made on first use. An app pairs once with the code that /pair shows in Discord, and gets a token of its own.
The last four digits of that code come from the certificate, so the app knows it found this bot and nothing in between
before it sends the rest. Wrong codes from one address soon stop it from pairing for a while; tokens are too long to guess.
An app paired like that can let the people of its VibeCast server in, each with a pass for one device, and take it back from
one person. Those who came with a pass can do all the rest, but let nobody else in.
The keys of Overseerr, Sonarr and Radarr never leave the bot.
"""
import asyncio
import datetime
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import ssl
import time
import urllib.parse

from aiohttp import web

import progress as p

log = logging.getLogger("api")
CODE_SECONDS, CODE_TRIES = 300, 5
PASS_SECONDS, MOST_PASSES = 300, 50
FAIL_LIMIT, FAIL_SECONDS = 10, 900  # wrong codes from one address before it may not pair for a while, and how long
CACHE_SECONDS = 600
LABELS = {"movie": "Download", "movie-4k": "Download in 4K", "movie-ultra-quality": "Download 4K Remux"}


def nearby(address):
    """Only the home network, also if a router forwards the port by mistake. Docker's own network counts too."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_private or ip.is_loopback or ip.is_link_local


def hashed(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Devices:
    """The apps that were paired. Only hashes of their tokens are kept."""
    def __init__(self, path):
        self.path = path
        try:
            self.known = p.read_json(path)
        except FileNotFoundError:
            self.known = {}
        self.code = None  # (code, expires, tries left)
        self.check = ""  # four digits from the certificate, see check_digits
        self.passes = {}  # hash: {person, device, name, until}. Only in memory: a restart makes them worthless.

    def save(self):
        with os.fdopen(os.open(self.path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.known, f, indent=1)
        os.replace(self.path + ".tmp", self.path)

    def new_code(self, now=None):
        """The code to show: eight digits that are secret, then the four of the certificate."""
        code = f"{secrets.randbelow(10 ** 8):08}"
        self.code = (code, (now or time.time()) + CODE_SECONDS, CODE_TRIES)
        return code + self.check

    def pair(self, code, name, now=None):
        """A token for the app, or None. A code works once, for a short time and a few tries.
        Apps that know about the certificate's digits send all of them, older ones only the secret eight."""
        if not self.code:
            return None
        right, expires, tries = self.code
        if (now or time.time()) > expires:
            self.code = None
            return None
        code = "".join(c for c in code if c.isdigit())
        if len(code) == 12 and code[8:] == self.check:
            code = code[:8]
        if not hmac.compare_digest(right.encode(), code.encode()):
            self.code = (right, expires, tries - 1) if tries > 1 else None
            return None
        self.code = None
        token = secrets.token_urlsafe(32)
        self.known[hashed(token)] = {"name": name[:60], "paired": int(now or time.time())}
        self.save()
        return token

    def who(self, header):
        """What is known of the app that asks, or None."""
        scheme, _, token = header.partition(" ")
        return self.known.get(hashed(token)) if scheme == "Bearer" else None

    def new_pass(self, person, device, name, now=None):
        """Lets one device of one person in, once and for a short time. A new one for the same device replaces the last.
        None when too many wait."""
        now = now or time.time()
        self.passes = {h: w for h, w in self.passes.items()
                       if w["until"] > now and (w["person"], w["device"]) != (person, device)}
        if len(self.passes) >= MOST_PASSES:
            return None
        made = secrets.token_urlsafe(32)
        self.passes[hashed(made)] = {"person": person, "device": device, "name": name[:60], "until": now + PASS_SECONDS}
        return made

    def enter(self, given, now=None):
        """A token for whoever brings a pass, or None. The device's token from before is worth nothing then."""
        now = now or time.time()
        found = self.passes.pop(hashed(given), None)
        if not found or found["until"] < now:
            return None
        token = secrets.token_urlsafe(32)
        self.known = {h: d for h, d in self.known.items()
                      if (d.get("person"), d.get("device")) != (found["person"], found["device"])}
        self.known[hashed(token)] = {"name": found["name"], "paired": int(now), "person": found["person"],
                                     "device": found["device"]}
        self.save()
        return token

    def remove(self, person, device=None):
        """Takes everything back from a person, or from one device of theirs. Gives how many apps that were."""
        def theirs(d):
            return d.get("person") == person and device in (None, d.get("device"))
        self.passes = {h: w for h, w in self.passes.items() if not theirs(w)}
        left = {h: d for h, d in self.known.items() if not theirs(d)}
        count, self.known = len(self.known) - len(left), left
        if count:
            self.save()
        return count

    def forget_all(self):
        count, self.known, self.passes = len(self.known), {}, {}
        self.save()
        return count


def check_digits(path):
    """Four digits from the SHA-256 of the certificate, the same that the app sees when it connects."""
    import base64
    with open(path) as f:
        pem = f.read()
    body = pem[pem.index("-----BEGIN CERTIFICATE-----"):pem.index("-----END CERTIFICATE-----")]
    der = base64.b64decode("".join(body.splitlines()[1:]))
    return f"{int.from_bytes(hashlib.sha256(der).digest()[:4], 'big') % 10000:04}"


def certificate(path):
    """An ssl context with the bot's own certificate, made the first time."""
    if not os.path.exists(path):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "overseerr-discord-bot")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=365 * 20)).sign(key, hashes.SHA256()))
        with os.fdopen(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        os.replace(path + ".tmp", path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(path)
    return context


def state_of(media):
    """'available', 'partial', 'requested' or 'none', the best of the HD and the 4K copy."""
    found = {(media or {}).get(k) for k in ("status", "status4k")}
    return ("available" if p.MEDIA_AVAILABLE in found else "partial" if p.MEDIA_PARTIAL in found
            else "requested" if found & {2, 3} else "none")


def listed(r, genres):
    """A title as the app shows it, from one of Overseerr's results."""
    media = r.get("mediaInfo") or {}
    date = r.get("releaseDate") or r.get("firstAirDate") or ""
    names = [g["name"] for g in r.get("genres") or []] or [genres[i] for i in r.get("genreIds") or [] if i in genres]
    return {"type": r["mediaType"], "id": r["id"], "title": r.get("title") or r.get("name") or "", "year": date[:4],
            "overview": r.get("overview") or "", "poster": r.get("posterPath"), "backdrop": r.get("backdropPath"),
            "rating": round(r.get("voteAverage") or 0, 1), "genres": names[:3], "state": state_of(media),
            "plexKey": media.get("ratingKey") or media.get("ratingKey4k")}


class Api:
    def __init__(self, bot, state, devices, anywhere=False, public=()):
        """bot: the bot module, whose decisions and actions are the same for Discord and for apps.
        anywhere: answer apps outside the home network too. public: where they reach it from outside, such as
        "reelhound.example.com:30052", which a paired app is told so it can still connect away from home."""
        self.bot, self.state, self.devices = bot, state, devices
        self.anywhere, self.given = anywhere, public

        self.failed = {}  # address: times of wrong codes
        self.cache = {}
        self.busy = {}

    @property
    def public(self):
        """public: a list, or anything with addresses that change, such as portmap.Reach."""
        found = getattr(self.given, "addresses", self.given)
        return [a for a in found if a] if self.anywhere else []

    def app(self):
        @web.middleware
        async def guard(request, handler):
            if not self.anywhere and not nearby(request.remote):
                return web.json_response({"error": "Only for the home network"}, status=403)
            if request.path == "/v1/pair" and self.locked(request.remote):
                return web.json_response({"error": "Too many wrong codes. Try again later."}, status=429)
            if request.path not in ("/v1/hello", "/v1/pair"):
                who = self.devices.who(request.headers.get("Authorization", ""))
                if who is None:
                    return web.json_response({"error": "Not paired"}, status=401)
                if request.path.startswith("/v1/people") and "person" in who:
                    return web.json_response({"error": "Only an app that was paired with /pair can do this"}, status=403)
            try:
                return await handler(request)
            except (p.HttpError, OSError) as e:
                log.warning("%s failed: %s", request.path, e)
                return web.json_response({"error": "Overseerr, Sonarr or Radarr did not answer as expected"}, status=502)

        app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
        app.add_routes([
            web.get("/v1/hello", self.hello), web.post("/v1/pair", self.pair), web.get("/v1/home", self.home),
            web.post("/v1/recommend", self.recommend), web.get("/v1/progress", self.progress),
            web.get(r"/v1/title/{type:movie|tv}/{id:\d+}", self.title),
            web.post(r"/v1/title/{type:movie|tv}/{id:\d+}", self.act), web.get("/v1/info", self.info),
            web.post("/v1/people/pass", self.let_in), web.post("/v1/people/remove", self.let_go),
        ])
        return app

    async def start(self, port, context):
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, port=port, ssl_context=context).start()
        log.info("listening on port %s, %d paired", port, len(self.devices.known))

    # ---- Pairing ----

    def fail(self, address, now=None):
        now = now or time.time()
        self.failed[address] = [t for t in self.failed.get(address, []) if now - t < FAIL_SECONDS] + [now]
        if len(self.failed) > 1000:  # forget the oldest addresses, so the list can't grow without end
            for gone in sorted(self.failed, key=lambda a: self.failed[a][-1])[:500]:
                del self.failed[gone]

    def locked(self, address, now=None):
        now = now or time.time()
        return sum(now - t < FAIL_SECONDS for t in self.failed.get(address, [])) >= FAIL_LIMIT

    async def hello(self, request):
        # The name stays as it was, which apps already look for.
        return web.json_response({"name": "overseerr-discord-bot", "product": "Reelhound", "api": 3})

    async def info(self, request):
        """Where a paired app can reach the bot from outside the home network, and whether it can let people in."""
        who = self.devices.who(request.headers.get("Authorization", ""))
        return web.json_response({"addresses": self.public, "gives": "person" not in who})

    async def pair(self, request):
        body = await self.body(request)
        token = (self.devices.enter(str(body["pass"])) if body.get("pass")
                 else self.devices.pair(str(body.get("code") or ""), str(body.get("name") or "App")))
        if not token:
            self.fail(request.remote)
            return web.json_response({"error": "Wrong or expired code"}, status=403)
        log.info("paired with a new app")
        return web.json_response({"token": token, "addresses": self.public})

    # ---- People of a VibeCast server, whom its owner lets in ----

    @staticmethod
    def called(body, name, needed=True):
        said = body.get(name)
        if said is None and not needed:
            return None
        if not isinstance(said, str) or not 0 < len(said) <= 100:
            raise web.HTTPBadRequest()
        return said

    async def let_in(self, request):
        body = await self.body(request)
        made = self.devices.new_pass(self.called(body, "person"), self.called(body, "device"), str(body.get("name") or "App"))
        if not made:
            return web.json_response({"error": "Too many passes are waiting"}, status=409)
        return web.json_response({"pass": made, "seconds": PASS_SECONDS, "addresses": self.public})

    async def let_go(self, request):
        body = await self.body(request)
        count = self.devices.remove(self.called(body, "person"), self.called(body, "device", False))
        log.info("disconnected %d apps of one person", count)
        return web.json_response({"removed": count})

    @staticmethod
    async def body(request):
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        return body

    # ---- Browsing ----

    async def get(self, path, keep=CACHE_SECONDS):
        """From Overseerr, kept for a while: these pages are the same for everyone and change slowly."""
        known = self.cache.get(path)
        if known and time.time() - known[0] < keep:
            return known[1]
        if len(self.cache) > 500:
            self.cache.clear()
        answer = await asyncio.to_thread(lambda: p.Context().overseerr.get(path))
        self.cache[path] = (time.time(), answer)
        return answer

    async def genres(self):
        both = await asyncio.gather(self.get("/genres/movie", 86400), self.get("/genres/tv", 86400))
        return {g["id"]: g["name"] for side in both for g in side}

    async def home(self, request):
        today = datetime.date.today()
        since = (today - datetime.timedelta(days=120)).isoformat()
        rows = [("trending", "Trending", "/discover/trending?page=1"),
                ("movies", "New movies", f"/discover/movies?page=1&primaryReleaseDateGte={since}&primaryReleaseDateLte={today}"),
                ("shows", "New shows", f"/discover/tv?page=1&firstAirDateGte={since}&firstAirDateLte={today}"),
                ("soon", "Coming soon", "/discover/movies/upcoming?page=1")]
        genres, plex, *pages = await asyncio.gather(self.genres(), self.get("/settings/plex", 86400),
                                                    *(self.get(path) for _, _, path in rows))
        return web.json_response({"plexServer": plex.get("machineId"), "rows": [
            {"id": i, "title": title,
             "items": [listed(r, genres) for r in page["results"] if r.get("mediaType") in ("movie", "tv")]}
            for (i, title, _), page in zip(rows, pages)]})

    async def find(self, seed):
        """(type, TMDB id) of a seed, or None. One of another service only has a title, which must match exactly."""
        kind, number = seed.get("type"), seed.get("id")
        if kind in ("movie", "tv") and isinstance(number, int):
            return kind, number
        name = str(seed.get("title") or "")[:200].strip()
        if not name:
            return None
        found = (await self.get("/search?page=1&query=" + urllib.parse.quote(name, safe=""), 86400))["results"]
        return next(((r["mediaType"], r["id"]) for r in found if r.get("mediaType") in ("movie", "tv")
                     and (r.get("title") or r.get("name") or "").casefold() == name.casefold()), None)

    async def recommend(self, request):
        """What goes with the titles that were watched. Each is {type, id} from TMDB, or a {title} of another service."""
        seeds = (await self.body(request)).get("seeds")
        seeds = [s for s in seeds if isinstance(s, dict)][:16] if isinstance(seeds, list) else []
        limit = asyncio.Semaphore(4)

        async def like(seed):
            async with limit:
                try:
                    key = await self.find(seed)
                    return (key, (await self.get(f"/{key[0]}/{key[1]}/recommendations?page=1", 3600))["results"]) if key else (None, [])
                except p.HttpError:
                    return None, []  # one title that Overseerr does not know spoils nothing

        answers = await asyncio.gather(*(like(s) for s in seeds))
        seen, score, best = {key for key, _ in answers}, {}, {}
        for _, results in answers:
            for place, r in enumerate(results):
                key = (r.get("mediaType"), r.get("id"))
                if key in seen or key[0] not in ("movie", "tv") or state_of(r.get("mediaInfo")) in ("available", "partial"):
                    continue
                score[key] = score.get(key, 0) + 1 / (1 + place / 10) + (r.get("voteAverage") or 0) / 20
                best[key] = r
        genres = await self.genres()
        top = sorted(score, key=score.get, reverse=True)[:30]
        return web.json_response({"items": [listed(best[k], genres) for k in top]})

    # ---- One title ----

    def look(self, ctx, kind, number):
        """(Overseerr's details, {option id: label}, state) - what can be done with a title now."""
        bot = self.bot
        details = ctx.overseerr.get(f"/{kind}/{number}")
        media = details.get("mediaInfo") or {}
        options = {}
        if kind == "movie":
            commands = ctx.settings["movie_commands"]
            action = bot.movie_action(media, False)
            if action == "request":
                options = {n: LABELS.get(n, n) for n in commands}
            elif action == "offer-upgrade":
                try:
                    found = ctx.overseerr.movie_file(media, False)
                except (p.HttpError, OSError):
                    found = None
                options = bot.movie_upgrades(commands, found, p.upgrading(self.state, kind, number, 1080))
            elif action == "join-4k" and (none := p.not_found(self.state, number)):
                options = {"instead": none[1]["instead"]["label"]}
                if p.open_question(none[1]):
                    options["keep"] = "No, keep looking"
        else:
            action, seasons = bot.tv_action(details)
            if action == "request":
                real = [s for s in details.get("seasons") or [] if s.get("seasonNumber", 0) > 0]
                options["tv"] = "Download" if len(seasons) == len(real) else "Download " + p.season_label(seasons).lower()
            elif bot.find_gaps(ctx, details)[0]:
                options["missing"] = "Get missing episodes"
            options.update(bot.tv_upgrades(ctx, details, self.state)[0])
        state = state_of(media)
        if state == "requested" and bot.is_stale(media):
            state = "none"
        return details, options, state

    async def title(self, request):
        kind, number = request.match_info["type"], int(request.match_info["id"])
        ctx = p.Context()
        details, options, state = await asyncio.to_thread(self.look, ctx, kind, number)
        answer = listed({**details, "mediaType": kind}, {})
        active = await asyncio.to_thread(self.active, ctx, (kind, number))
        answer.update(state=state, options=[{"id": i, "label": label} for i, label in options.items()],
                      tagline=details.get("tagline") or "", minutes=details.get("runtime") or 0,
                      seasons=details.get("numberOfSeasons") or 0, progress=active[0] if active else None)
        return web.json_response(answer)

    async def act(self, request):
        kind, number = request.match_info["type"], int(request.match_info["id"])
        option = (await self.body(request)).get("option")
        # One at a time for each title, so that a second press does not order it twice.
        async with self.busy.setdefault((kind, number), asyncio.Lock()):
            ctx = p.Context()
            details, options, _ = await asyncio.to_thread(self.look, ctx, kind, number)
            if option not in options:
                return web.json_response({"error": "That is no longer on offer"}, status=409)
            await asyncio.to_thread(self.run, ctx, kind, number, option, details)
            log.info("app asked for %s of %s %s", option, kind, number)
            if option == "tv":
                self.bot.follow_up(ctx, details, self.bot.tv_action(details)[1])
        return web.json_response({"ok": True})

    def run(self, ctx, kind, number, option, details):
        bot, media = self.bot, details.get("mediaInfo")
        if option in ("instead", "keep"):
            bot.answer_instead(ctx, self.state, number, option == "instead")
        elif option == "1080p":
            have = ctx.overseerr.movie_file(media, False)[0]
            p.track_upgrade(self.state, ctx, bot.radarr_upgrade(ctx, number, media, have, None))
        elif kind == "movie":
            if req := bot.submit_movie(ctx, number, ctx.settings["movie_commands"][option]):
                p.track_now(self.state, ctx, req, [])
        elif option == "tv":
            if req := bot.submit_tv(ctx, number, bot.tv_action(details)[1], media):
                p.track_now(self.state, ctx, req, [])
        elif option == "missing":
            bot.fetch_missing(ctx, details)
        elif option in bot.TV_UPGRADES:
            p.track_upgrade(self.state, ctx, bot.sonarr_upgrade_to(ctx, details, bot.TV_UPGRADES[option]))

    # ---- Progress ----

    @staticmethod
    def quality(track):
        """Such as "2160p WEB-DL · DV", and for the episodes of a show how many have it by now."""
        found = track.get("release_quality") or track.get("wanted_quality")
        return f"{found} · {track['upgraded']} of {len(track['episodes'])} episodes done" if track.get("upgraded") else found

    def active(self, ctx, only=None):
        """Where every open request stands now, or those of one title."""
        with p.STATE_LOCK:
            tracked = [(rid, dict(t)) for rid, t in self.state["tracked"].items()
                       if not t["done_at"] and only in (None, (t["media_type"], t["tmdb_id"]))]
        out = []
        for rid, track in tracked:
            try:
                _, stage = p.stage_of(rid, track, {}, int(time.time()), ctx.overseerr)
            except (p.HttpError, OSError) as e:
                log.warning("progress of %s failed: %s", rid, e)
                continue
            if stage["stage"] in p.FINAL_STAGES:
                continue
            out.append({"type": track["media_type"], "id": track["tmdb_id"], "title": track["title"],
                        "year": track.get("year") or "", "poster": track.get("poster"), "stage": stage["stage"],
                        "queue": stage.get("queue_state"), "percent": stage.get("percent"), "eta": stage.get("eta"),
                        "quality": self.quality(track)})
        return out

    def finished(self, ctx, now=None):
        """What came into Plex in the last days, newest first. Older records, from before "ended" was kept, are asked once."""
        now = now or int(time.time())
        with p.STATE_LOCK:
            done = [(rid, dict(t)) for rid, t in self.state["tracked"].items()
                    if t.get("done_at") and now - t["done_at"] < p.KEEP_DONE_DAYS * 86400]
        out = []
        for rid, track in sorted(done, key=lambda x: -x[1]["done_at"]):
            ended = track.get("ended")
            if ended is None:
                try:
                    _, stage = p.stage_of(rid, track, {}, now, ctx.overseerr)
                except (p.HttpError, OSError) as e:
                    log.warning("progress of %s failed: %s", rid, e)
                    continue
                ended = stage["stage"]
                with p.STATE_LOCK:
                    if rid in self.state["tracked"]:
                        self.state["tracked"][rid]["ended"] = ended
            if ended != "available" or any((o["type"], o["id"]) == (track["media_type"], track["tmdb_id"]) for o in out):
                continue
            out.append({"type": track["media_type"], "id": track["tmdb_id"], "title": track["title"],
                        "year": track.get("year") or "", "poster": track.get("poster"), "stage": "available",
                        "quality": track.get("file_quality") or track.get("release_quality") or track.get("wanted_quality"),
                        "at": track["done_at"]})
        return out[:20]

    async def progress(self, request):
        ctx = p.Context()
        items = await asyncio.to_thread(self.active, ctx)
        return web.json_response({"items": items, "recent": await asyncio.to_thread(self.finished, ctx)})
