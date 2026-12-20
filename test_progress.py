import unittest

import progress as p

NOW = 1_800_000_000
HOUR = 3600


def iso(unix):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(unix, timezone.utc).isoformat().replace("+00:00", "Z")


def movie_req(rid=100, status=p.REQ_APPROVED, media_status=3, downloads=None, created=NOW - 60, **extra):
    r = {"id": rid, "status": status, "is4k": False, "createdAt": iso(created), "updatedAt": iso(created),
         "requestedBy": {"displayName": "requester"},
         "media": {"mediaType": "movie", "tmdbId": 72105, "status": media_status, "status4k": 1,
                   "downloadStatus": downloads or [], "downloadStatus4k": [], "plexUrl": None}}
    r.update(extra)
    return r


def tv_req(rid=200, seasons=(5,), season_status=None, downloads=None, created=NOW - 60, status=p.REQ_APPROVED):
    season_status = season_status or {}
    return {"id": rid, "status": status, "is4k": False, "createdAt": iso(created), "updatedAt": iso(created),
            "requestedBy": {"displayName": "requester"},
            "seasons": [{"seasonNumber": n, "status": 2} for n in seasons],
            "media": {"mediaType": "tv", "tmdbId": 97546, "status": 4, "status4k": 1,
                      "seasons": [{"seasonNumber": n, "status": s, "status4k": 1} for n, s in season_status.items()],
                      "downloadStatus": downloads or [], "downloadStatus4k": []}}


def dl(size=1000, left=570, status="downloading", eta=NOW + 720, episode=None):
    item = {"size": size, "sizeLeft": left, "status": status, "estimatedCompletionTime": iso(eta), "title": "x"}
    if episode:
        item["episode"] = {"seasonNumber": episode[0], "episodeNumber": episode[1]}
    return item


def track(created=NOW - 60, media_type="movie"):
    return {"media_type": media_type, "tmdb_id": 72105, "created": created, "title": "Ted", "year": "2012",
            "poster": "/p.jpg", "season_label": "", "requested_by": "requester", "mentions": [],
            "message_id": None, "digest": None, "done_at": None}


class ComputeTests(unittest.TestCase):
    def test_pending(self):
        self.assertEqual(p.compute(movie_req(status=p.REQ_PENDING), track(), NOW)["stage"], "pending")

    def test_declined_and_failed(self):
        self.assertEqual(p.compute(movie_req(status=p.REQ_DECLINED), track(), NOW)["stage"], "declined")
        self.assertEqual(p.compute(movie_req(status=p.REQ_FAILED), track(), NOW)["stage"], "failed")

    def test_searching_then_stalled(self):
        t = track(created=NOW - 7 * HOUR)
        req = movie_req(created=NOW - 7 * HOUR)
        self.assertEqual(p.compute(req, t, NOW - 6 * HOUR)["stage"], "searching")
        stage = p.compute(req, t, NOW)
        self.assertEqual(stage["stage"], "stalled")
        self.assertEqual(stage["hours"], 7)

    def test_downloading_movie(self):
        stage = p.compute(movie_req(downloads=[dl()]), track(), NOW)
        self.assertEqual(stage["stage"], "downloading")
        self.assertAlmostEqual(stage["percent"], 0.43)
        self.assertEqual(stage["eta"], NOW + 720)
        self.assertEqual(stage["queue_state"], "downloading")
        self.assertEqual(stage["episodes"], 0)

    def test_queue_states(self):
        self.assertEqual(p.compute(movie_req(downloads=[dl(status="paused")]), track(), NOW)["queue_state"], "paused")
        self.assertEqual(p.compute(movie_req(downloads=[dl(status="queued"), dl(status="delay")]), track(), NOW)["queue_state"], "queued")
        self.assertEqual(p.compute(movie_req(downloads=[dl(), dl(status="warning")]), track(), NOW)["queue_state"], "problem")

    def test_download_finished_means_importing_not_searching(self):
        t = track()
        p.compute(movie_req(downloads=[dl()]), t, NOW)
        self.assertEqual(p.compute(movie_req(downloads=[dl(status="completed", left=0)]), t, NOW)["stage"], "importing")
        # Queue item gone but Plex hasn't picked it up yet: still importing, not back to searching.
        self.assertEqual(p.compute(movie_req(), t, NOW + 60)["stage"], "importing")

    def test_movie_available(self):
        stage = p.compute(movie_req(media_status=5), track(), NOW)
        self.assertEqual(stage["stage"], "available")

    def test_tv_ignores_downloads_for_unrequested_seasons(self):
        req = tv_req(seasons=(5,), downloads=[dl(episode=(4, 1))])
        self.assertEqual(p.compute(req, track(media_type="tv"), NOW)["stage"], "searching")

    def test_tv_partial_progress_per_season(self):
        req = tv_req(seasons=(3, 4, 5), season_status={3: 5, 4: 5, 5: 3},
                     downloads=[dl(1000, 500, episode=(5, 1)), dl(1000, 0, "completed", episode=(5, 2))])
        stage = p.compute(req, track(media_type="tv"), NOW)
        self.assertEqual(stage["stage"], "downloading")
        self.assertEqual(stage["seasons"], {3: "available", 4: "available", 5: "missing"})
        self.assertAlmostEqual(stage["percent"], 0.75)
        self.assertEqual(stage["episodes"], 2)

    def test_tv_available_when_requested_seasons_are_even_if_show_is_partial(self):
        # The Ted Lasso case: seasons 1-4 all in Plex, show "partial" because more exist.
        req = tv_req(seasons=(1, 2, 3, 4), season_status={1: 5, 2: 5, 3: 5, 4: 5, 5: 1})
        self.assertEqual(p.compute(req, track(media_type="tv"), NOW)["stage"], "available")

    def test_4k_request_uses_4k_fields(self):
        req = movie_req(is4k=True, media_status=5)
        self.assertNotEqual(p.compute(req, track(), NOW)["stage"], "available")
        req["media"]["downloadStatus4k"] = [dl()]
        self.assertEqual(p.compute(req, track(), NOW)["stage"], "downloading")

    def test_removed_and_abandoned(self):
        self.assertEqual(p.compute(None, track(), NOW)["stage"], "removed")
        self.assertEqual(p.compute(movie_req(), track(created=NOW - 31 * 86400), NOW)["stage"], "abandoned")

    def test_old_request_that_finished_is_available_not_abandoned(self):
        old = track(created=NOW - 60 * 86400, media_type="tv")
        req = tv_req(seasons=(1, 2, 3, 4), season_status={1: 5, 2: 5, 3: 5, 4: 5, 5: 1})
        self.assertEqual(p.compute(req, old, NOW)["stage"], "available")

    def test_airing_season_is_partial_not_stalled(self):
        # The real Ted Lasso record: S4 still airing, so Overseerr marks it partially available.
        req = tv_req(seasons=(1, 2, 3, 4), season_status={0: 1, 1: 5, 2: 5, 3: 5, 4: 4},
                     created=NOW - 10 * 86400)
        stage = p.compute(req, track(created=NOW - 10 * 86400, media_type="tv"), NOW)
        self.assertEqual(stage["stage"], "partial")
        self.assertEqual(stage["seasons"], {1: "available", 2: "available", 3: "available", 4: "partial"})
        desc = p.render(track(media_type="tv"), stage)["embeds"][0]["description"]
        self.assertIn("\U0001f7e1 Partly in Plex - more episodes as they air", desc)
        self.assertIn("S4 \U0001f7e1", desc)

    def test_downloading_next_episode_beats_partial(self):
        req = tv_req(seasons=(4,), season_status={4: 4}, downloads=[dl(episode=(4, 7))])
        self.assertEqual(p.compute(req, track(media_type="tv"), NOW)["stage"], "downloading")

    def test_partial_link_text(self):
        req = tv_req(seasons=(4,), season_status={4: 4})
        req["media"]["plexUrl"] = "https://app.plex.tv/x"
        desc = p.render(track(media_type="tv"), p.compute(req, track(media_type="tv"), NOW))["embeds"][0]["description"]
        self.assertIn("[Partly in Plex](https://app.plex.tv/x) - more episodes", desc)

    def test_give_up_clock_runs_from_last_visible_change(self):
        t = track(created=NOW - 45 * 86400, media_type="tv")
        t["last_change"] = NOW - 10 * 86400  # an episode downloaded ten days ago
        req = tv_req(seasons=(4,), season_status={4: 4}, created=NOW - 45 * 86400)
        self.assertEqual(p.compute(req, t, NOW)["stage"], "partial")
        t["last_change"] = NOW - 31 * 86400
        stage = p.compute(req, t, NOW)
        self.assertEqual(stage["stage"], "abandoned")
        self.assertIn("Partly in Plex", p.render(t, stage)["embeds"][0]["description"])


class RenderTests(unittest.TestCase):
    def test_downloading_message(self):
        t = track()
        t["mentions"] = ["111", "222"]
        out = p.render(t, p.compute(movie_req(downloads=[dl()]), t, NOW))
        embed = out["embeds"][0]
        self.assertEqual(embed["title"], "\U0001f3ac Ted (2012)")
        self.assertIn("Requested by <@111> <@222>", embed["description"])
        self.assertIn("43%", embed["description"])
        self.assertIn(f"done <t:{NOW + 720}:R>", embed["description"])
        self.assertEqual(out["content"], "<@111> <@222>")
        self.assertEqual(out["allowed_mentions"], {"parse": [], "users": ["111", "222"]})

    def test_no_mentions_falls_back_to_overseerr_name_and_pings_nobody(self):
        out = p.render(track(), p.compute(movie_req(status=p.REQ_PENDING), track(), NOW))
        self.assertIn("Requested by requester", out["embeds"][0]["description"])
        self.assertEqual(out["content"], "")
        self.assertEqual(out["allowed_mentions"]["users"], [])

    def test_available_links_plex_when_known(self):
        req = movie_req(media_status=5)
        req["media"]["plexUrl"] = "https://app.plex.tv/x"
        desc = p.render(track(), p.compute(req, track(), NOW))["embeds"][0]["description"]
        self.assertIn("[In Plex](https://app.plex.tv/x)", desc)

    def test_tv_title_and_season_strip(self):
        t = track(media_type="tv")
        t.update(title="Ted Lasso", year="2020", season_label=p.season_label([3, 4, 5]))
        req = tv_req(seasons=(3, 4, 5), season_status={3: 5, 4: 3, 5: 3})
        embed = p.render(t, p.compute(req, t, NOW))["embeds"][0]
        self.assertEqual(embed["title"], "\U0001f4fa Ted Lasso (2020) — Seasons 3–5")
        self.assertIn("S3 ✅  ·  S4 ⏳  ·  S5 ⏳", embed["description"])

    def test_season_label(self):
        self.assertEqual(p.season_label([5]), "Season 5")
        self.assertEqual(p.season_label([1, 2, 3]), "Seasons 1–3")
        self.assertEqual(p.season_label([1, 3]), "Seasons 1, 3")


class FakeOverseerr:
    def __init__(self, requests):
        self.requests = {r["id"]: r for r in requests}
        self.fail_details = False

    def recent_requests(self, take=50):
        # Like the real /request list: media comes back without its seasons.
        out = []
        for r in sorted(self.requests.values(), key=lambda r: -r["id"])[:take]:
            r = dict(r, media={k: v for k, v in r["media"].items() if k != "seasons"})
            out.append(r)
        return out

    def request(self, rid):
        return self.requests.get(rid)

    def details(self, media_type, tmdb_id):
        return {"title": "Ted", "year": "2012", "poster": "/p.jpg"}


class FakeDiscord:
    def __init__(self):
        self.posts, self.edits, self.deleted, self.fail_on_post = [], [], set(), set()

    def post(self, channel, payload):
        if payload["embeds"][0]["title"] in self.fail_on_post:
            raise p.HttpError(500, "boom")
        mid = f"m{len(self.posts) + 1}"
        self.posts.append((mid, payload))
        return mid

    def edit(self, channel, mid, payload):
        if mid in self.deleted:
            return False
        self.edits.append((mid, payload))
        return True


def fresh_state():
    return {"version": 1, "high_water": None, "tracked": {}}


class PollTests(unittest.TestCase):
    def setUp(self):
        self.old = movie_req(rid=64, media_status=3, created=NOW - 86400)
        self.ovs = FakeOverseerr([self.old])
        self.discord = FakeDiscord()
        self.state = fresh_state()
        p.poll(self.state, NOW, self.ovs, self.discord, "chan")

    def run_poll(self, now, mention=None):
        if mention:
            self.state["tracked"]["65"]["mentions"] = [mention]
        p.poll(self.state, now, self.ovs, self.discord, "chan")

    def test_first_run_baselines_without_posting_history(self):
        self.assertEqual(self.state["high_water"], 64)
        self.run_poll(NOW + 60)
        self.assertEqual(self.discord.posts, [])
        self.assertEqual(self.state["tracked"], {})

    def test_new_request_waits_for_requester_then_pings_them(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.run_poll(NOW + 30)
        self.assertEqual(self.discord.posts, [], "should hold the first post for the mention")
        self.run_poll(NOW + 90, mention="999")
        self.assertEqual(len(self.discord.posts), 1)
        self.assertEqual(self.discord.posts[0][1]["content"], "<@999>")

    def test_new_request_posts_without_mention_after_wait(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.run_poll(NOW + p.MENTION_WAIT_SECONDS + 1)
        self.assertEqual(len(self.discord.posts), 1)
        self.assertEqual(self.discord.posts[0][1]["content"], "")

    def test_keeps_mentions_and_edits_only_on_change(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.run_poll(NOW + 30)
        self.run_poll(NOW + 60, mention="999")
        self.run_poll(NOW + 120)  # nothing changed
        self.assertEqual(self.discord.edits, [])
        self.ovs.requests[65] = movie_req(rid=65, created=NOW, downloads=[dl()])
        self.run_poll(NOW + 180)
        self.assertEqual(len(self.discord.edits), 1)
        self.assertIn("<@999>", self.discord.edits[0][1]["content"])
        self.assertEqual(self.state["tracked"]["65"]["last_change"], NOW + 180)

    def test_completion_finalizes_and_stops_editing(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.run_poll(NOW + 200)
        self.ovs.requests[65] = movie_req(rid=65, created=NOW, media_status=5)
        self.run_poll(NOW + 260)
        self.assertIn("✅ In Plex", self.discord.edits[-1][1]["embeds"][0]["description"])
        self.assertIsNotNone(self.state["tracked"]["65"]["done_at"])
        edits = len(self.discord.edits)
        self.run_poll(NOW + 320)
        self.assertEqual(len(self.discord.edits), edits)

    def test_already_available_before_first_post_stays_silent(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW, media_status=5)
        self.run_poll(NOW + 200)
        self.assertEqual(self.discord.posts, [])
        self.assertIsNotNone(self.state["tracked"]["65"]["done_at"])

    def test_declined_is_still_announced(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW, status=p.REQ_DECLINED)
        self.run_poll(NOW + 200)
        self.assertEqual(len(self.discord.posts), 1)
        self.assertIn("❌ Declined", self.discord.posts[0][1]["embeds"][0]["description"])

    def test_message_deleted_in_discord_stops_tracking(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.run_poll(NOW + 200)
        self.discord.deleted.add("m1")
        self.ovs.requests[65] = movie_req(rid=65, created=NOW, downloads=[dl()])
        self.run_poll(NOW + 260)
        self.assertIsNotNone(self.state["tracked"]["65"]["done_at"])

    def test_one_failing_request_does_not_cause_duplicate_posts(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.ovs.requests[66] = tv_req(rid=66, created=NOW)
        self.discord.fail_on_post.add("\U0001f4fa Ted (2012) — Season 5")
        self.run_poll(NOW + 200)
        self.assertEqual(len(self.discord.posts), 1)
        self.discord.fail_on_post.clear()
        self.run_poll(NOW + 260)
        self.assertEqual(len(self.discord.posts), 2, "65 must not be posted twice")

    def test_deleted_request_is_marked_removed(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW)
        self.run_poll(NOW + 200)
        del self.ovs.requests[65]
        self.run_poll(NOW + 260)
        self.assertIn("removed", self.discord.edits[-1][1]["embeds"][0]["description"])

    def test_tv_request_completes_even_though_list_omits_seasons(self):
        self.ovs.requests[66] = tv_req(rid=66, seasons=(5,), season_status={5: 3}, created=NOW)
        self.run_poll(NOW + 200)
        self.assertEqual(len(self.discord.posts), 1)
        self.ovs.requests[66] = tv_req(rid=66, seasons=(5,), season_status={5: 4}, created=NOW)
        self.run_poll(NOW + 260)
        self.assertIn("Partly in Plex", self.discord.edits[-1][1]["embeds"][0]["description"])
        self.ovs.requests[66] = tv_req(rid=66, seasons=(5,), season_status={5: 5}, created=NOW)
        self.run_poll(NOW + 320)
        self.assertIn("✅ In Plex", self.discord.edits[-1][1]["embeds"][0]["description"])
        self.assertIsNotNone(self.state["tracked"]["66"]["done_at"])

    def test_done_records_are_pruned_after_a_week(self):
        self.ovs.requests[65] = movie_req(rid=65, created=NOW, media_status=5)
        self.run_poll(NOW + 200)
        self.run_poll(NOW + 200 + 8 * 86400)
        self.assertNotIn("65", self.state["tracked"])


if __name__ == "__main__":
    unittest.main()
