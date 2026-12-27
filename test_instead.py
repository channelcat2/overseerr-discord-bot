import copy
import unittest
from unittest import mock

import api
import bot
import progress as p

NOW = 1_800_000_000
COMMANDS = {"movie": {"is_4k": False, "server_id": 0, "profile_id": 1}, "movie-4k": {"is_4k": True, "server_id": 1, "profile_id": 2},
            "movie-ultra-quality": {"is_4k": True, "server_id": 1, "profile_id": 3}}
HD = {"id": 5, "name": "HD", "items": [{"quality": {"id": 7, "name": "Bluray-1080p"}, "allowed": True}, {"quality": {"id": 30, "name": "Remux-1080p"}, "allowed": False}]}


def release(lines, *rejections, quality=7):
    return {"quality": {"quality": {"id": quality, "resolution": lines}}, "rejected": bool(rejections), "rejections": list(rejections)}


NOT_WANTED = "Bluray-1080p is not wanted in profile"


class World:
    """An Overseerr with a film in 720p whose 4K request is open, both Radarrs and Discord. It keeps what is changed."""
    def __init__(self, profile=2):
        self.request = {"id": 65, "status": 2, "is4k": True, "profileId": profile, "createdAt": None, "media": None}
        self.media = {"id": 1, "mediaType": "movie", "tmdbId": 603, "status": 5, "status4k": 3, "serviceId": 0, "externalServiceId": 11,
                      "serviceId4k": 1, "externalServiceId4k": 21, "requests": [self.request]}
        self.file, self.queue4k, self.commands = ("WEBDL-720p", 720), [], []
        self.releases, self.searches = [release(1080, NOT_WANTED)], 0
        self.sent, self.posts, self.edits, self.fail = [], [], [], None

    def http(self, method, url, headers, body=None, timeout=20):
        path = url.split("//", 1)[1]
        if method != "GET":
            if self.fail and self.fail in path:
                raise p.HttpError(500, "boom")
            self.sent.append((method, path, body))
            if path == "ovs/api/v1/request/65":
                self.media.update(status4k=1, requests=[])
            if method == "POST" and path == "ovs/api/v1/request":
                self.media.update(status4k=3)
                return dict(self.request, id=66, profileId=body["profileId"], media=self.media)
            return {"id": 1}
        if path.startswith("ovs/api/v1/movie/"):
            return {"id": 603, "title": "Quiet Film", "releaseDate": "1999-01-01", "mediaInfo": copy.deepcopy(self.media)}
        if path == "ovs/api/v1/settings/radarr":
            return [{"id": i, "is4k": bool(i), "hostname": f"radarr{i}", "port": 1, "apiKey": "k"} for i in (0, 1)]
        if path.startswith("ovs/api/v1/request/"):
            return dict(self.request, id=int(path.rsplit("/", 1)[1]), media=self.media)
        if path.startswith("ovs/api/v1/service/"):
            return {"profiles": [{"id": 2, "name": "4K"}, {"id": 3, "name": "4K Remux"}]}
        server, path = path.split(":1/api/v3")
        if path.startswith("/release?"):
            self.searches += 1
            return self.releases
        if path == "/command":
            return self.commands
        if path == "/qualityprofile":
            return [HD]
        if path.startswith("/queue?"):
            return {"records": self.queue4k if server == "radarr1" else []}
        if path == "/movie/11":
            return {"id": 11, "title": "Quiet Film", "qualityProfileId": 1, "monitored": False,
                    "movieFile": {"quality": {"quality": {"name": self.file[0], "resolution": self.file[1]}}}}
        if path == "/movie/21":
            return {"id": 21, "title": "Quiet Film", "monitored": True, "hasFile": False}
        raise AssertionError(path)

    def post(self, channel, payload):
        self.posts.append(payload)
        return f"m{len(self.posts)}"

    def edit(self, channel, message, payload):
        self.edits.append((message, payload))
        return True


class InsteadTests(unittest.TestCase):
    def setUp(self):
        self.start(World())

    def start(self, world):
        self.w, self.now = world, NOW
        ovs = p.Overseerr({"url": "http://ovs", "api_key": "k"})
        self.ctx = mock.Mock(overseerr=ovs, discord=world, channel_id="c", settings={"movie_commands": COMMANDS})
        for patch in (mock.patch.multiple(p, http=world.http, Context=lambda: self.ctx, save_state=lambda s: None),
                      mock.patch.object(p.time, "time", lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)
        self.state = {"tracked": {}}
        p.track_now(self.state, self.ctx, dict(world.request, media=world.media), ["9"])
        self.link = api.Api(bot, self.state, None)

    @property
    def track(self):
        return self.state["tracked"]["65"]

    def poll(self, later=600):
        """One round of the poll loop, which also looks for a lesser copy."""
        self.now += later
        with p.STATE_LOCK:
            p.update_request("65", self.track, {}, self.now, self.ctx.overseerr, self.w, "c")
        p.look_lower(self.state, self.ctx, self.now)

    def offered(self):
        return self.link.look(self.ctx, "movie", 603)[1]

    def test_asks_once_when_the_search_brought_nothing(self):
        self.poll()
        self.poll()
        self.assertEqual((len(self.w.posts), self.w.searches), (2, 1))
        asked = self.w.posts[1]
        self.assertIn("<@9> No 4K copy of **Quiet Film (1999)** was found, but there is one in 1080p. The one in Plex is WEBDL-720p.", asked["content"])
        self.assertEqual([b["custom_id"] for b in asked["components"][0]["components"]], ["instead:yes:65", "instead:no:65"])
        self.assertEqual(asked["message_reference"]["message_id"], "m1")
        self.assertEqual(self.offered(), {"instead": "Upgrade to 1080p instead", "keep": "No, keep looking"})
        self.assertEqual(self.w.sent, [], "nothing changes before somebody says yes")

    def test_waits_for_the_search(self):
        self.poll(60)
        self.w.commands = [{"name": "MoviesSearch", "status": "started", "body": {"movieIds": [21]}}]
        self.poll()
        self.assertEqual((self.w.searches, self.offered()), (0, {}))
        self.w.commands[0]["status"] = "completed"
        self.poll()
        self.assertEqual(self.w.searches, 1)

    def test_a_4k_copy_on_its_way_asks_nothing(self):
        self.w.queue4k = [{"size": 100, "sizeleft": 50, "status": "downloading", "title": "Quiet.Film.2160p"}]
        self.poll()
        self.assertEqual((self.w.searches, self.offered()), (0, {}))

    def test_only_what_is_better_and_can_be_had(self):
        for file, releases in ((("WEBDL-1080p", 1080), [release(1080)]), (("WEBDL-720p", 720), []), (("WEBDL-720p", 720), [release(720)]),
                               (("WEBDL-720p", 720), [release(1080, NOT_WANTED, "Not enough seeders: 0")]),
                               (("WEBDL-720p", 720), [release(1080, NOT_WANTED, quality=30)]), (("WEBDL-720p", 720), [release(2160)])):
            world = World()
            world.file, world.releases = file, releases
            self.start(world)
            self.poll()
            self.poll()
            self.assertEqual((len(world.posts), self.offered()), (1, {}), (file, releases))
            self.assertLessEqual(world.searches, 1)

    def test_reasons_that_an_upgrade_changes_do_not_count(self):
        self.assertTrue(all(map(p.passing, [NOT_WANTED, "Existing file meets cutoff: WEBDL-720p", "Movie is not monitored", {"reason": NOT_WANTED}])))
        self.assertFalse(p.passing("Release in queue already meets cutoff"))

    def test_yes_gets_the_other_copy_and_gives_up_4k(self):
        self.poll()
        self.link.run(self.ctx, "movie", 603, "instead", {"mediaInfo": self.w.media})
        self.assertIn(("POST", "radarr0:1/api/v3/command", {"name": "MoviesSearch", "movieIds": [11]}), self.w.sent)
        self.assertEqual([(m, u, (b or {}).get("monitored")) for m, u, b in self.w.sent if "radarr1" in u], [("PUT", "radarr1:1/api/v3/movie/21", False)])
        self.assertIn(("DELETE", "ovs/api/v1/request/65", None), self.w.sent)
        new = next(t for t in self.state["tracked"].values() if t.get("kind") == "upgrade")
        self.assertEqual((new["message_id"], new["mentions"], new["target_resolution"]), ("m1", ["9"], 1080))
        self.assertEqual((self.track["ended"], len(self.w.posts)), ("replaced", 2))
        closed = [e for m, e in self.w.edits if m == "m2"]
        self.assertEqual((len(closed), closed[0]["components"]), (1, []))
        self.assertIsNone(bot.answer_instead(self.ctx, self.state, 603, True), "a second press does nothing")
        self.assertEqual(self.offered(), {"movie-4k": "Upgrade to 4K", "movie-ultra-quality": "Upgrade to 4K Remux"})

    def test_no_keeps_looking_and_still_offers_it(self):
        self.poll()
        self.assertIn("Still looking for 4K", bot.answer_instead(self.ctx, self.state, 603, False))
        self.poll()
        self.assertEqual((self.w.sent, self.w.searches, len(self.w.posts)), ([], 1, 2))
        self.assertEqual(self.offered(), {"instead": "Upgrade to 1080p instead"})
        self.assertIn("1080p", bot.answer_instead(self.ctx, self.state, 603, True))

    def test_question_closes_when_4k_comes_after_all(self):
        self.poll()
        self.w.queue4k = [{"size": 100, "sizeleft": 50, "status": "downloading", "title": "Quiet.Film.2160p"}]
        self.assertIn("just found", bot.answer_instead(self.ctx, self.state, 603, True), "it came in since the last look")
        self.assertEqual(self.w.sent, [])
        self.poll()
        self.assertEqual([e["components"] for m, e in self.w.edits if m == "m2"], [[]])
        self.assertEqual(self.offered(), {})

    def test_nothing_is_given_up_when_the_other_copy_cannot_be_asked_for(self):
        self.poll()
        self.w.fail = "radarr0"
        with self.assertRaises(p.HttpError):
            bot.answer_instead(self.ctx, self.state, 603, True)
        self.assertEqual((self.w.sent, self.track["done_at"], self.track["instead"]["answer"]), ([], None, None))

    def test_a_missing_remux_offers_plain_4k(self):
        world = World(profile=3)
        world.releases = [release(1080, NOT_WANTED), release(2160, "WEBDL-2160p is not wanted in profile")]
        self.start(world)
        self.poll()
        self.assertEqual(self.offered()["instead"], "Upgrade to 4K instead")
        self.assertIn("No 4K Remux copy", world.posts[1]["content"])
        bot.answer_instead(self.ctx, self.state, 603, True)
        self.assertEqual([b["profileId"] for m, u, b in world.sent if u == "ovs/api/v1/request"], [2])
        self.assertEqual(self.state["tracked"]["66"]["message_id"], "m1")

    def test_many_at_once_are_looked_up_one_by_one(self):
        self.poll()
        self.state["tracked"]["64"] = dict(copy.deepcopy(self.track), created=NOW - 9000)
        del self.state["tracked"]["64"]["instead"]
        p.look_lower(self.state, self.ctx, self.now + 60)
        self.assertEqual(self.w.searches, 1)
        p.look_lower(self.state, self.ctx, self.now + p.LOOK_LOWER_SECONDS)
        self.assertEqual(self.w.searches, 2)

    def test_a_failed_look_is_tried_again_but_not_for_ever(self):
        self.w.releases = None
        with mock.patch.object(self.ctx.overseerr, "lines_on_offer", side_effect=OSError("timed out")) as look:
            for _ in range(6):
                self.poll()
        self.assertEqual(look.call_count, 3)


class ButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_buttons_in_the_channel_answer(self):
        interaction = mock.Mock(type=bot.discord.InteractionType.component, data={"custom_id": "instead:yes:65"})
        interaction.response.defer, interaction.followup.send = mock.AsyncMock(), mock.AsyncMock()
        client = mock.Mock(state={"tracked": {"65": {"tmdb_id": 603}}})
        with mock.patch.object(bot, "answer_instead", return_value="Looking") as answer, mock.patch.object(p, "Context"):
            await bot.Bot.on_interaction(client, interaction)
            self.assertEqual(answer.call_args.args[2:4], (603, True))
            interaction.followup.send.assert_awaited_once_with("Looking", ephemeral=True)
            interaction.data = {"custom_id": "something else"}
            await bot.Bot.on_interaction(client, interaction)
        self.assertEqual(answer.call_count, 1)


if __name__ == "__main__":
    unittest.main()
