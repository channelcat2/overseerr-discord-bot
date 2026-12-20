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
                    self.assertEqual(info, {"addresses": ["reelhound.example.com:30052"]})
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
                         ("available", "88", ["1080p", "movie-4k"]))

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
            self.assertEqual((await r.json())["api"], 2)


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
