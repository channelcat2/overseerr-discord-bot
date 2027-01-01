import os
import ssl
import tempfile
import time
import unittest
from unittest import mock

from aiohttp import ClientSession, TCPConnector, web
from aiohttp.test_utils import TestClient, TestServer

import api
import bot
import progress as p

COMMANDS = {"movie": {"is_4k": False, "server_id": 0, "profile_id": 1},
            "movie-4k": {"is_4k": True, "server_id": 1, "profile_id": 2}}


class FakeOverseerr:
    def __init__(self):
        self.media, self.posts = {}, []

    def get(self, path):
        if path.startswith("/genres/"):
            return [{"id": 1, "name": "Drama"}]
        if path == "/settings/plex":
            return {"machineId": "m", "ip": "never sent"}
        if path.startswith("/search"):
            return {"results": [{"mediaType": "tv", "id": 9, "name": "Quiet Town"}]}
        if "/recommendations" in path:
            return {"results": [self.result(5), self.result(6), {**self.result(7), "mediaInfo": {"status": 5}}]}
        if path.startswith("/discover"):
            return {"results": [self.result(5), {"mediaType": "person", "id": 3}]}
        _, number = path.strip("/").split("/")
        return {**self.result(int(number)), "mediaInfo": self.media.get(int(number))}

    @staticmethod
    def result(i):
        return {"mediaType": "movie", "id": i, "title": f"Film {i}", "releaseDate": "2026-01-01", "genreIds": [1],
                "voteAverage": 7}

    def post(self, path, body):
        self.posts.append(body)
        self.media[body["mediaId"]] = {"status": 3, "requests": [{"status": 2}]}
        return {"id": 70 + len(self.posts)}

    def movie_file(self, media, is4k):
        return "WEBDL-720p", 720


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.devices = api.Devices(os.path.join(self.dir.name, "devices.json"))
        self.ovs = FakeOverseerr()
        ctx = mock.Mock(overseerr=self.ovs, settings={"movie_commands": COMMANDS})
        patch = mock.patch.multiple(p, Context=lambda: ctx, track_now=mock.Mock())
        patch.start()
        self.addCleanup(patch.stop)
        self.state = {"tracked": {}}
        self.client = TestClient(TestServer(api.Api(bot, self.state, self.devices).app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer " + self.devices.pair(self.devices.new_code(), "Test")}

    async def title(self, number):
        return await (await self.client.get(f"/v1/title/movie/{number}", headers=self.auth)).json()

    async def order(self, number, option):
        return (await self.client.post(f"/v1/title/movie/{number}", headers=self.auth, json={"option": option})).status

    async def test_everything_but_hello_and_pair_needs_a_token(self):
        self.assertEqual((await self.client.get("/v1/hello")).status, 200)
        for method, path in (("GET", "/v1/home"), ("GET", "/v1/progress"), ("POST", "/v1/recommend"),
                             ("GET", "/v1/title/movie/5"), ("POST", "/v1/title/movie/5"), ("GET", "/v1/nothing")):
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                self.assertEqual((await self.client.request(method, path, headers=headers)).status, 401, path)
        self.assertEqual(self.ovs.posts, [])

    def test_only_the_home_network(self):
        for address in ("192.168.1.20", "10.0.0.5", "172.17.0.1", "127.0.0.1", "::1", "::ffff:192.168.1.20", "fe80::1"):
            self.assertTrue(api.nearby(address), address)
        for address in ("8.8.8.8", "::ffff:8.8.8.8", "2001:4860:4860::8888", "", None, "nonsense"):
            self.assertFalse(api.nearby(address), address)

    async def test_pairing_over_the_api(self):
        code = self.devices.new_code()
        self.assertEqual((await self.client.post("/v1/pair", json={"code": "x"})).status, 403)
        r = await self.client.post("/v1/pair", json={"code": code, "name": "TV"})
        token = (await r.json())["token"]
        self.assertEqual((await self.client.get("/v1/home", headers={"Authorization": "Bearer " + token})).status, 200)
        self.assertEqual((await self.client.post("/v1/pair", json={"code": code})).status, 403, "works once")
        with open(self.devices.path) as f:
            self.assertNotIn(token, f.read())

    async def let_in(self, person="s/1", device="d1", auth=None):
        r = await self.client.post("/v1/people/pass", headers=auth or self.auth,
                                   json={"person": person, "device": device, "name": "Living room"})
        return r.status, await r.json()

    async def enter(self, given):
        r = await self.client.post("/v1/pair", json={"pass": given})
        return {"Authorization": "Bearer " + (await r.json())["token"]} if r.status == 200 else r.status

    async def home(self, auth):
        return (await self.client.get("/v1/home", headers=auth)).status

    async def test_a_pass_lets_one_device_in_once(self):
        status, answer = await self.let_in()
        self.assertEqual((status, answer["seconds"]), (200, api.PASS_SECONDS))
        theirs = await self.enter(answer["pass"])
        self.assertEqual(await self.home(theirs), 200)
        self.assertEqual(await self.enter(answer["pass"]), 403, "works once")
        with open(self.devices.path) as f:
            kept = f.read()
        self.assertNotIn(answer["pass"], kept)
        self.assertNotIn(theirs["Authorization"][7:], kept)

    async def test_a_pass_runs_out(self):
        late = self.devices.new_pass("s/1", "d1", "x", now=1000)
        self.assertIsNone(self.devices.enter(late, now=1000 + api.PASS_SECONDS + 1))
        self.assertIsNone(self.devices.enter(late, now=1001), "and is gone after that")

    async def test_whoever_came_with_a_pass_lets_nobody_in(self):
        theirs = await self.enter((await self.let_in())[1]["pass"])
        self.assertEqual((await self.let_in("s/2", "d2", theirs))[0], 403)
        r = await self.client.post("/v1/people/remove", headers=theirs, json={"person": "s/1"})
        self.assertEqual(r.status, 403)
        self.assertEqual((await self.client.post("/v1/people/pass", json={"person": "a", "device": "b"})).status, 401)
        for auth, gives in ((self.auth, True), (theirs, False)):
            self.assertEqual((await (await self.client.get("/v1/info", headers=auth)).json())["gives"], gives)

    async def test_access_is_taken_back_from_one_person_or_device(self):
        one, two = await self.enter((await self.let_in())[1]["pass"]), await self.enter((await self.let_in(device="d2"))[1]["pass"])
        other = await self.enter((await self.let_in("s/2", "d3"))[1]["pass"])
        waiting = (await self.let_in(device="d4"))[1]["pass"]

        async def remove(**who):
            r = await self.client.post("/v1/people/remove", headers=self.auth, json=who)
            return r.status, (await r.json()).get("removed") if r.status == 200 else None
        self.assertEqual(await remove(person="s/1", device="d1"), (200, 1))
        self.assertEqual([await self.home(a) for a in (one, two, other)], [401, 200, 200])
        self.assertEqual(await remove(person="s/1"), (200, 1))
        self.assertEqual([await self.home(a) for a in (two, other, self.auth)], [401, 200, 200])
        self.assertEqual(await self.enter(waiting), 403, "a pass that waits is taken back too")
        self.assertEqual(await remove(person="s/1"), (200, 0))
        self.assertEqual((await remove(person=None))[0], 400, "never everybody, and never those of /pair")
        self.assertEqual(await self.home(self.auth), 200)

    async def test_a_device_that_comes_again_has_one_token(self):
        first = await self.enter((await self.let_in())[1]["pass"])
        second = await self.enter((await self.let_in())[1]["pass"])
        self.assertEqual([await self.home(a) for a in (first, second)], [401, 200])

    async def test_wrong_passes_stop_an_address_too(self):
        for _ in range(api.FAIL_LIMIT):
            self.assertEqual(await self.enter("x"), 403)
        self.assertEqual(await self.enter((await self.let_in())[1]["pass"]), 429)

    async def test_only_so_many_passes_wait(self):
        for i in range(api.MOST_PASSES):
            self.assertEqual((await self.let_in(device=str(i)))[0], 200)
        self.assertEqual((await self.let_in(device="more"))[0], 409)
        self.assertEqual((await self.let_in(device="1"))[0], 200, "another one for the same device takes its place")

    async def test_code_expires_and_runs_out_of_tries(self):
        code = self.devices.new_code(now=1000)
        self.assertIsNone(self.devices.pair(code, "a", now=1000 + api.CODE_SECONDS + 1))
        code = self.devices.new_code()
        for _ in range(api.CODE_TRIES):
            self.assertIsNone(self.devices.pair("wrong", "a"))
        self.assertIsNone(self.devices.pair(code, "a"))

    async def test_code_ends_in_digits_of_the_certificate(self):
        self.devices.check = "4321"
        code = self.devices.new_code()
        self.assertEqual((len(code), code[8:]), (12, "4321"))
        self.assertIsNone(self.devices.pair(code[:8] + "0000", "a"), "a bot with another certificate")
        code = self.devices.new_code()
        self.assertIsNotNone(self.devices.pair(f"{code[:4]} {code[4:8]} {code[8:]}", "a"))
        code = self.devices.new_code()
        self.assertIsNotNone(self.devices.pair(code[:8], "older app"), "apps from before send only the secret part")

    def test_check_digits_are_those_of_the_certificate_the_app_sees(self):
        path = os.path.join(self.dir.name, "api.pem")
        api.certificate(path)
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding
        import hashlib
        with open(path, "rb") as f:
            der = x509.load_pem_x509_certificate(f.read()).public_bytes(Encoding.DER)
        self.assertEqual(api.check_digits(path), f"{int.from_bytes(hashlib.sha256(der).digest()[:4], 'big') % 10000:04}")

    async def test_wrong_codes_stop_an_address_from_pairing_for_a_while(self):
        for _ in range(api.FAIL_LIMIT):
            self.devices.new_code()
            self.assertEqual((await self.client.post("/v1/pair", json={"code": "00000000"})).status, 403)
        code = self.devices.new_code()
        self.assertEqual((await self.client.post("/v1/pair", json={"code": code})).status, 429)
        self.assertEqual((await self.client.get("/v1/home", headers=self.auth)).status, 200, "paired apps go on")
        link = api.Api(bot, self.state, self.devices)
        link.fail("1.2.3.4", now=1000)
        self.assertFalse(link.locked("1.2.3.4", now=1000 + api.FAIL_SECONDS))

    async def test_outside_the_home_only_when_asked(self):
        home = api.Api(bot, self.state, self.devices)
        anywhere = api.Api(bot, self.state, self.devices, anywhere=True, public=["reelhound.example.com:30052", ""])
        for link, status in ((home, 403), (anywhere, 200)):
            client = TestClient(TestServer(link.app()))
            await client.start_server()
            with mock.patch.object(api, "nearby", return_value=False):
                self.assertEqual((await client.get("/v1/hello")).status, status)
                if status == 200:
                    info = await (await client.get("/v1/info", headers=self.auth)).json()
                    self.assertEqual(info, {"addresses": ["reelhound.example.com:30052"], "gives": True})
                    self.assertEqual((await client.get("/v1/info")).status, 401)
            await client.close()

    async def test_unpair(self):
        self.devices.forget_all()
        self.assertEqual((await self.client.get("/v1/home", headers=self.auth)).status, 401)

    async def test_home_rows_hold_titles_only(self):
        text = await (await self.client.get("/v1/home", headers=self.auth)).text()
        self.assertNotIn("never sent", text)
        self.assertNotIn('"person"', text)
        self.assertIn("Film 5", text)

    async def test_recommendations_leave_out_what_is_there(self):
        seeds = [{"type": "movie", "id": 6}, {"title": "quiet town"}, {"type": "x", "id": "../y"}, "junk"]
        r = await self.client.post("/v1/recommend", headers=self.auth, json={"seeds": seeds})
        self.assertEqual([i["id"] for i in (await r.json())["items"]], [5])

    async def test_request_once_and_only_what_is_offered(self):
        self.assertEqual([o["id"] for o in (await self.title(5))["options"]], ["movie", "movie-4k"])
        self.assertEqual(await self.order(5, "1080p"), 409)
        self.assertEqual(await self.order(5, "movie"), 200)
        self.assertEqual(await self.order(5, "movie"), 409)
        self.assertEqual(len(self.ovs.posts), 1)

    async def test_upgrades_offered_for_what_is_in_plex(self):
        self.ovs.media[5] = {"status": 5, "ratingKey": "88"}
        t = await self.title(5)
        self.assertEqual((t["state"], t["plexKey"], [o["id"] for o in t["options"]]),
                         ("available", "88", ["movie-4k", "1080p"]))

    async def test_a_film_that_is_4k_already_is_not_offered_it_again(self):
        self.ovs.media[5] = {"status": 5, "ratingKey": "88"}
        self.ovs.movie_file = lambda media, is4k: ("WEBDL-2160p", 2160)
        self.assertEqual((await self.title(5))["options"], [])

    async def test_progress(self):
        self.state["tracked"]["71"] = {"media_type": "movie", "tmdb_id": 5, "title": "Film 5",
                                       "created": int(time.time()), "done_at": None, "mentions": []}
        self.ovs.request = lambda rid: {"status": 2, "media": {"mediaType": "movie", "status": 3}}
        self.ovs.live_downloads = lambda media, is4k: [
            {"size": 100, "sizeLeft": 25, "status": "downloading", "title": "Film.5.1080p.WEB-DL"}]
        x = (await (await self.client.get("/v1/progress", headers=self.auth)).json())["items"][0]
        self.assertEqual((x["stage"], x["percent"], x["quality"]), ("downloading", 0.75, "1080p WEB-DL"))
        self.assertEqual((await self.title(5))["progress"]["percent"], 0.75)
        self.assertIsNone((await self.title(6))["progress"])

    async def test_recently_finished(self):
        now = int(time.time())
        t = self.state["tracked"]
        t["80"] = {"media_type": "movie", "tmdb_id": 7, "title": "Old", "done_at": now - 3600, "ended": "available", "mentions": []}
        t["81"] = {"media_type": "tv", "tmdb_id": 8, "title": "New", "done_at": now - 60, "ended": "available", "mentions": [],
                   "file_quality": "4K"}
        t["82"] = {"media_type": "movie", "tmdb_id": 9, "title": "Declined", "done_at": now, "ended": "declined", "mentions": []}
        t["83"] = {"media_type": "movie", "tmdb_id": 10, "title": "Long ago", "done_at": now - 30 * 86400, "ended": "available",
                   "mentions": []}
        t["84"] = {"media_type": "movie", "tmdb_id": 11, "title": "Asked", "done_at": now - 120, "mentions": [], "created": now}
        self.ovs.request = lambda rid: {"status": 2, "media": {"mediaType": "movie", "status": 5}}
        self.ovs.live_downloads = lambda media, is4k: []
        r = (await (await self.client.get("/v1/progress", headers=self.auth)).json())["recent"]
        self.assertEqual([(x["title"], x["quality"]) for x in r], [("New", "4K"), ("Asked", None), ("Old", None)])
        self.assertEqual(t["84"]["ended"], "available")  # asked once, then kept

    async def test_certificate_encrypts_and_is_kept(self):
        path = os.path.join(self.dir.name, "api.pem")
        context = api.certificate(path)
        with open(path, "rb") as f:
            before = f.read()
        api.certificate(path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)
        runner = web.AppRunner(api.Api(bot, self.state, self.devices).app())
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context).start()
        trusted = ssl.create_default_context(cafile=path)
        trusted.check_hostname = False
        url = f"https://127.0.0.1:{runner.addresses[0][1]}/v1/hello"
        async with ClientSession(connector=TCPConnector(ssl=trusted)) as s, s.get(url) as r:
            self.assertEqual((await r.json())["api"], 3)


class FakeSonarr:
    """A show with a season in 480p, one in 1080p and one in 4K, and a special in 480p. Its episodes aren't monitored."""
    PROFILES = [{"id": 1, "name": "Any", "items": []}, {"id": 4, "name": "HD-1080p", "upgradeAllowed": True, "cutoff": 9, "items": [
        {"quality": {"id": 2, "name": "DVD", "source": "dvd", "resolution": 480}, "allowed": False},
        {"id": 1002, "name": "WEB 1080p", "allowed": True, "items": [
            {"quality": {"id": 3, "name": "WEBDL-1080p", "source": "web", "resolution": 1080}, "allowed": True}]},
        {"quality": {"id": 16, "name": "HDTV-2160p", "source": "television", "resolution": 2160}, "allowed": False},
        {"id": 1003, "name": "WEB 2160p", "allowed": False, "items": [
            {"quality": {"id": 18, "name": "WEBDL-2160p", "source": "web", "resolution": 2160}, "allowed": False}]},
        {"quality": {"id": 21, "name": "Bluray-2160p Remux", "source": "blurayRaw", "resolution": 2160}, "allowed": False}]}]

    def __init__(self):
        self.aired = None  # the day of the one episode without a file
        self.lines = {1: 480, 2: 1080, 3: 2160, 9: 480}
        self.series = {"id": 7, "title": "Quiet Town", "qualityProfileId": 1, "monitored": False}
        self.profiles, self.queue, self.sent, self.status = list(self.PROFILES), [], [], "started"

    def http(self, method, url, headers, body=None, timeout=20):
        path = url.split("/api/v3", 1)[1]
        if method != "GET":
            self.sent.append((method, path, body))
            if path == "/qualityprofile":
                self.profiles.append(dict(body, id=8))
                return self.profiles[-1]
            return {"id": 500 + len(self.sent)}
        if path.startswith("/series?"):
            return [dict(self.series)]
        if path == "/qualityprofile":
            return self.profiles
        if path.startswith("/episodefile?"):
            return [{"id": 10 + e, "quality": {"quality": {"resolution": n}}} for e, n in self.lines.items()]
        if path.startswith("/episode?"):
            return [{"id": e, "seasonNumber": 0 if e == 9 else e, "episodeNumber": 1, "episodeFileId": 10 + e, "hasFile": True, "monitored": False}
                    for e in self.lines] + [{"id": 4, "seasonNumber": 3, "episodeNumber": 2, "episodeFileId": 0, "monitored": True, "airDateUtc": self.aired}]
        if path.startswith("/queue?"):
            return {"records": self.queue}
        if path.startswith("/command/"):
            return {"status": self.status}
        raise AssertionError(path)


class ShowUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sonarr, self.state, self.posts = FakeSonarr(), {"tracked": {}}, []
        details = {"id": 9, "name": "Quiet Town", "firstAirDate": "2011-01-01", "externalIds": {"tvdbId": 70},
                   "seasons": [{"seasonNumber": n} for n in range(4)],
                   "mediaInfo": {"status": 5, "serviceId": 0, "externalServiceId": 7,
                                 "seasons": [{"seasonNumber": n, "status": 5} for n in (1, 2, 3)]}}
        overseerr = p.Overseerr({"url": "http://x", "api_key": "k"})
        overseerr.get = lambda path: ([{"id": 0, "is4k": False, "hostname": "h", "port": 1, "apiKey": "k"}]
                                      if path == "/settings/sonarr" else details)
        talk = mock.Mock(post=lambda channel, payload: self.posts.append(payload) or "1", edit=lambda *a: self.posts.append(a[2]) or True)
        ctx = mock.Mock(overseerr=overseerr, discord=talk, channel_id="c", settings={"movie_commands": COMMANDS})
        for patch in (mock.patch.multiple(p, Context=lambda: ctx, http=self.sonarr.http, save_state=mock.Mock()),):
            patch.start()
            self.addCleanup(patch.stop)
        self.api = api.Api(bot, self.state, mock.Mock(allows=lambda header: True))
        self.client = TestClient(TestServer(self.api.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def title(self):
        return await (await self.client.get("/v1/title/tv/9")).json()

    async def order(self, option):
        return (await self.client.post("/v1/title/tv/9", json={"option": option})).status

    async def test_offers_what_is_better_than_the_copies(self):
        labels = lambda t: [o["label"] for o in t["options"]]
        self.assertEqual(labels(await self.title()), ["Upgrade to 4K", "Upgrade to 1080p"])
        self.sonarr.series["qualityProfileId"] = 4  # looked for in 1080p already, which leaves 4K
        self.assertEqual(labels(await self.title()), ["Upgrade to 4K"])
        self.sonarr.lines = {1: 2160, 2: 2160, 3: 2160, 9: 480}
        self.assertEqual(labels(await self.title()), [])

    async def test_4k_is_asked_for_only_where_it_is_missing(self):
        self.assertEqual(await self.order("tv-4k"), 200)
        sent = {(m, path): body for m, path, body in self.sonarr.sent}
        made = sent["POST", "/qualityprofile"]
        self.assertEqual([i.get("name") or i["quality"]["name"] for i in made["items"] if i["allowed"]], ["WEB 1080p", "HDTV-2160p", "WEB 2160p"])
        self.assertEqual((made["cutoff"], made["upgradeAllowed"], "id" in made), (16, True, False))
        self.assertFalse(self.sonarr.PROFILES[1]["items"][2]["allowed"], "the profile it was made from stays as it is")
        self.assertEqual((sent["PUT", "/series/7"]["qualityProfileId"], sent["PUT", "/series/7"]["monitored"]), (8, True))
        self.assertEqual(sent["PUT", "/episode/monitor"], {"episodeIds": [1, 2], "monitored": True})
        self.assertEqual([b["seasonNumber"] for _, path, b in self.sonarr.sent if path == "/command"], [1, 2])
        t = await self.title()
        self.assertEqual((t["options"], t["progress"]["stage"], t["progress"]["quality"]), ([], "searching", "4K"))
        self.assertEqual(await self.order("tv-4k"), 409, "it is on its way")

    async def test_progress_until_every_episode_is_4k(self):
        await self.order("tv-4k")
        track = next(iter(self.state["tracked"].values()))
        track["created"] -= 3600
        poll = lambda: p.update_request("upgrade-0-7-1", track, {}, int(time.time()), p.Context().overseerr, p.Context().discord, "c")
        poll()
        self.assertIn("4K wanted (have 480p and 1080p)", self.posts[-1]["embeds"][0]["description"])
        self.sonarr.queue = [{"size": 100, "sizeleft": 100, "status": "downloading", "title": "Quiet.Town.S01.1080p.WEB"},
                             {"size": 100, "sizeleft": 25, "status": "downloading", "title": "Quiet.Town.S01.2160p.WEB-DL.DV"}]
        x = (await self.title())["progress"]
        self.assertEqual((x["stage"], x["percent"], x["quality"]), ("downloading", 0.75, "2160p WEB-DL · DV"))
        self.sonarr.queue, self.sonarr.lines[1] = [], 2160
        x = (await self.title())["progress"]
        self.assertEqual((x["stage"], x["quality"]), ("searching", "4K · 1 of 2 episodes done"))
        self.sonarr.status = "completed"  # and nothing found for the other one
        self.assertEqual((await self.title())["progress"]["stage"], "stalled")
        self.sonarr.lines[2] = 2160
        t = await self.title()
        self.assertEqual((t["progress"], t["options"]), (None, []))
        poll()
        self.assertEqual((track["ended"], track["file_quality"]), ("available", "4K"))
        self.assertIn("2 of 2 episodes in 4K", self.posts[-1]["embeds"][0]["description"])

    async def discord(self, command, *args):
        """What the bot says to somebody who runs a command, and its buttons."""
        self.someone = mock.Mock(user=mock.Mock(id=42), channel_id="c", delete_original_response=mock.AsyncMock())
        self.someone.client.state, self.someone.response.defer = self.state, mock.AsyncMock()
        with mock.patch.object(bot, "say", mock.AsyncMock()) as said, mock.patch.object(bot, "resolve", mock.AsyncMock(return_value=9)):
            await command(self.someone, *args)
        self.view = said.call_args.kwargs.get("view")
        return said.call_args.args[1], [b.label for b in self.view.children] if self.view else []

    async def test_discord_offers_the_same_for_a_show(self):
        with mock.patch.object(bot, "find_gaps", return_value=([], [], 3)):
            text, buttons = await self.discord(bot.request_tv.callback, "Quiet Town")
            self.assertIn("season 1 in 480p, season 2 in 1080p, season 3 in 4K.", text)
            self.assertEqual(buttons, ["Upgrade to 4K", "Upgrade to 1080p", "No thanks"])
            await self.view.children[0].callback(self.someone)
            track = next(iter(self.state["tracked"].values()))
            self.assertEqual((track["target_resolution"], track["mentions"], len(self.posts)), (2160, ["42"], 1))
            self.assertIn("4K wanted", self.posts[0]["embeds"][0]["description"])
            self.someone.delete_original_response.assert_awaited()
            text, buttons = await self.discord(bot.request_tv.callback, "Quiet Town")
            self.assertIn("already being looked for", text)
            self.assertEqual(buttons, [])
            self.state["tracked"].clear()
            self.sonarr.lines = {1: 2160, 2: 2160, 3: 2160}
            self.assertIn("in Plex: in 4K. There is nothing better", (await self.discord(bot.request_tv.callback, "Quiet Town"))[0])

    async def test_discord_fills_gaps_and_upgrades_in_one_go(self):
        self.sonarr.aired = "2011-01-01T00:00:00Z"
        text, buttons = await self.discord(bot.request_tv.callback, "Quiet Town")
        self.assertIn("only partly in Plex", text)
        self.assertEqual(buttons, ["Get the missing episodes", "Missing + upgrade to 4K", "Missing + upgrade to 1080p", "No thanks"])
        await self.view.children[1].callback(self.someone)
        searches = [b for _, path, b in self.sonarr.sent if path == "/command"]
        self.assertEqual([s["name"] for s in searches], ["SeasonSearch", "SeasonSearch", "EpisodeSearch"])
        self.assertEqual(searches[-1]["episodeIds"], [4])

    async def test_discord_offers_a_film_only_what_is_better(self):
        film = {"id": 9, "title": "Film", "releaseDate": "2001-01-01", "mediaInfo": {"status": 5}}
        overseerr = p.Context().overseerr
        overseerr.get = lambda path: film
        for copy, command, buttons in ((("DVD", 480), "movie", ["Upgrade to 4K", "Upgrade to 1080p", "No thanks"]),
                                       (("Bluray-1080p", 1080), "movie", ["Upgrade to 4K", "No thanks"]),
                                       (("WEBDL-2160p", 2160), "movie", []), (("WEBDL-2160p", 2160), "movie-4k", [])):
            overseerr.movie_file = lambda media, is4k: copy
            text, shown = await self.discord(bot.request_movie, "Film", command)
            self.assertEqual(shown, buttons, (copy, command))
            self.assertIn(copy[0], text)

    async def test_4k_takes_the_place_of_a_1080p_upgrade(self):
        self.assertEqual(await self.order("upgrade"), 200)
        self.assertEqual([o["id"] for o in (await self.title())["options"]], ["tv-4k"])
        self.assertEqual(await self.order("tv-4k"), 200)
        self.assertEqual([t.get("ended") for t in self.state["tracked"].values()][-1], None)
        self.assertEqual(sum(not t["done_at"] for t in self.state["tracked"].values()), 1)


class PairCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_administrators_get_a_code(self):
        for admin in (False, True):
            interaction = mock.Mock()
            interaction.permissions.administrator = admin
            interaction.client.api.devices.new_code.return_value = "12345678"
            with mock.patch.object(bot, "say", mock.AsyncMock()) as said:
                await bot.pair.callback(interaction)
            self.assertEqual("1234 5678" in said.call_args.args[1], admin)
            self.assertEqual(interaction.client.api.devices.new_code.called, admin)


if __name__ == "__main__":
    unittest.main()
