import unittest

import bot as b
import progress as p
from test_progress import NOW, dl, movie_req, track


class MovieActionTests(unittest.TestCase):
    def test_new_movie_is_requested(self):
        self.assertEqual(b.movie_action(None, False), "request")
        self.assertEqual(b.movie_action({"status": 1, "status4k": 1}, False), "request")

    def test_hd_in_plex_offers_upgrade(self):
        self.assertEqual(b.movie_action({"status": 5, "status4k": 1}, False), "offer-upgrade")

    def test_4k_already_there(self):
        self.assertEqual(b.movie_action({"status": 5, "status4k": 5}, False), "have-4k")
        self.assertEqual(b.movie_action({"status": 1, "status4k": 5}, True), "have-4k")

    def test_joins_open_requests(self):
        self.assertEqual(b.movie_action({"status": 3, "status4k": 1, "requests": [{"status": 2}]}, False), "join-hd")
        self.assertEqual(b.movie_action({"status": 5, "status4k": 3, "requests": [{"status": 2}]}, False), "join-4k")
        self.assertEqual(b.movie_action({"status": 5, "status4k": 2, "requests": [{"status": 1}]}, True), "join-4k")

    def test_4k_request_when_hd_exists(self):
        self.assertEqual(b.movie_action({"status": 5, "status4k": 1}, True), "request")

    def test_stale_status_without_open_request_requests_again(self):
        self.assertEqual(b.movie_action({"status": 3, "status4k": 1, "requests": []}, False), "request")
        self.assertEqual(b.movie_action({"status": 3, "status4k": 1, "requests": [{"status": 5}]}, False), "request")
        self.assertEqual(b.movie_action({"status": 5, "status4k": 3, "requests": [{"status": 4}]}, True), "request")
        self.assertEqual(b.movie_action({"status": 5, "status4k": 3, "requests": []}, False), "offer-upgrade")


OPEN = [{"status": 2}]


def show(season_status, media_status=None, numbers=(0, 1, 2), requests=OPEN):
    return {"seasons": [{"seasonNumber": n} for n in numbers],
            "mediaInfo": None if season_status is None else
            {"status": media_status, "requests": requests,
             "seasons": [{"seasonNumber": n, "status": s} for n, s in season_status.items()]}}


class TvActionTests(unittest.TestCase):
    def test_unknown_show_requests_all_real_seasons(self):
        self.assertEqual(b.tv_action(show(None)), ("request", [1, 2]))

    def test_missing_seasons_only(self):
        self.assertEqual(b.tv_action(show({1: 5}, 4)), ("request", [2]))

    def test_all_there_offers_upgrade(self):
        self.assertEqual(b.tv_action(show({1: 5, 2: 5}, 5)), ("offer-upgrade", []))

    def test_airing_or_requested_joins(self):
        self.assertEqual(b.tv_action(show({1: 5, 2: 4}, 4)), ("join", []))
        self.assertEqual(b.tv_action(show({1: 3, 2: 3}, 3)), ("join", []))

    def test_stale_seasons_without_open_request_are_requested(self):
        # House of the Dragon, 2026-10-25: S2/S3 "processing" for months, the request long deleted.
        stale = show({1: 5, 2: 3, 3: 3}, 4, numbers=(0, 1, 2, 3), requests=[])
        self.assertTrue(b.is_stale(stale["mediaInfo"]))
        self.assertEqual(b.tv_action(stale), ("request", [2, 3]))
        self.assertEqual(b.tv_action(show({1: 5, 2: 3}, 4, requests=[{"status": 5}])), ("request", [2]))

    def test_requested_seasons_get_their_episodes_monitored(self):
        calls = []

        def fake_http(method, url, headers, body=None):
            calls.append((method, url.rsplit("/api/v3", 1)[1], body))
            if url.endswith("/series?tvdbId=371572"):
                return [{"id": 224, "title": "House of the Dragon"}]
            if "/episode?" in url:
                return [{"id": 1, "seasonNumber": 1, "monitored": False}, {"id": 2, "seasonNumber": 2, "monitored": False},
                        {"id": 3, "seasonNumber": 3, "monitored": True}]
            return {}

        class Ctx:
            class overseerr:
                @staticmethod
                def get(path):
                    return [{"is4k": False, "hostname": "h", "port": 1, "apiKey": "k"}]

        real, p.http = p.http, fake_http
        try:
            b.monitor_requested_episodes(Ctx, {"externalIds": {"tvdbId": 371572}}, [2, 3])
        finally:
            p.http = real
        self.assertIn(("PUT", "/episode/monitor", {"episodeIds": [2], "monitored": True}), calls)
        self.assertIn(("POST", "/command", {"name": "SeasonSearch", "seriesId": 224, "seasonNumber": 2}), calls)
        self.assertEqual([c for c in calls if c[2] and c[2].get("seasonNumber") == 3], [])

    def test_upgrade_offered_for_seasons_already_in_plex(self):
        class Ctx:
            class overseerr:
                @staticmethod
                def get(path):
                    return [{"is4k": False, "hostname": "h", "port": 1, "apiKey": "k"}]

        def check(season_status, profile_id):
            def fake_http(method, url, headers, body=None):
                if "/series?" in url:
                    return [{"id": 224, "qualityProfileId": profile_id}]
                return [{"id": 1, "name": "Any"}, {"id": 4, "name": b.TV_UPGRADE_PROFILE}, {"id": 5, "name": "4K"}]
            real, p.http = p.http, fake_http
            try:
                details = show(season_status, 4)
                details["externalIds"] = {"tvdbId": 371572}
                return b.upgrade_on_offer(Ctx, details)
            finally:
                p.http = real

        self.assertTrue(check({1: 5, 2: 3}, 1))
        self.assertFalse(check({1: 5, 2: 3}, 4))
        self.assertFalse(check({1: 5, 2: 3}, 5))
        self.assertFalse(check({1: 3, 2: 3}, 1))

    def test_nothing_pending_is_not_stale(self):
        self.assertFalse(b.is_stale({"status": 5, "seasons": [{"seasonNumber": 1, "status": 5}], "requests": []}))
        self.assertFalse(b.is_stale(None))


class LabelTests(unittest.TestCase):
    def test_choice_label(self):
        self.assertEqual(b.choice_label({"title": "Shrek", "releaseDate": "2001-05-18"}), "Shrek (2001)")
        self.assertEqual(b.choice_label({"name": "Bluey", "firstAirDate": "2018-10-01", "mediaInfo": {"status": 5}}),
                         "Bluey (2018) · in Plex")


class QualityTests(unittest.TestCase):
    def test_release_quality(self):
        self.assertEqual(p.release_quality("The.Matrix.1999.RERIP.2160p.UHD.BluRay.x265.10bit.HDR.TrueHD.7.1.Atmos"),
                         "2160p BluRay · HDR")
        self.assertEqual(p.release_quality("Shrek 2001 UHD BluRay 2160p HDR10 DV HEVC DTS-HD MA 7.1 x265-E"),
                         "2160p BluRay · HDR · DV")
        self.assertEqual(p.release_quality("Movie.2010.1080p.BluRay.REMUX.AVC"), "1080p BluRay Remux")
        self.assertEqual(p.release_quality("Show.S01E01.720p.WEB-DL.DDP5.1"), "720p WEB-DL")
        self.assertIsNone(p.release_quality("Teenage Mutant Hero Turtles S02E09 SWEDiSH XviD-aka"))

    def test_line_progression(self):
        t = dict(track(), wanted_quality="4K")
        self.assertIn("4K wanted", p.render(t, {"stage": "searching"})["embeds"][0]["description"])
        p.compute(movie_req(downloads=[dict(dl(), title="X.2160p.BluRay.HDR")]), t, NOW)
        self.assertEqual(t["release_quality"], "2160p BluRay · HDR")
        self.assertIn("2160p BluRay · HDR", p.render(t, {"stage": "importing"})["embeds"][0]["description"])
        t["file_quality"] = "Bluray-2160p"
        self.assertIn("Bluray-2160p", p.render(t, {"stage": "available"})["embeds"][0]["description"])


class FakeOverseerr:
    def __init__(self, recent):
        self.recent = recent
        self.live = None
        self.file = None

    def recent_requests(self):
        return self.recent

    def request(self, rid):
        return next(r for r in self.recent if r["id"] == rid)

    def details(self, media_type, tmdb_id):
        return {"title": "Ted", "year": "2012", "poster": None}

    def profile_name(self, *args):
        return "4K"

    def movie_file(self, media, is4k):
        return self.file

    def movie_file_quality(self, media, is4k):
        return self.file[0] if self.file else None

    def live_downloads(self, media, is4k):
        return self.live


class UpgradeTests(unittest.TestCase):
    def record(self):
        return dict(track(), kind="upgrade", service_id=0, arr_id=55, target_resolution=1080,
                    wanted_quality="1080p", upgrade_from="WEBDL-720p", mentions=["42"])

    def test_offer_only_below_1080(self):
        self.assertTrue(b.wants_1080_offer(("WEBDL-720p", 720)))
        self.assertTrue(b.wants_1080_offer(("DVD", 0)))
        self.assertFalse(b.wants_1080_offer(("HDTV-1080p", 1080)))
        self.assertFalse(b.wants_1080_offer(None))

    def test_tracks_from_searching_to_in_plex(self):
        ovs, discord = FakeOverseerr([]), FakeDiscord()
        ovs.file = ("WEBDL-720p", 720)
        rec = self.record()
        p.update_request("upgrade-0-55-1", rec, {}, NOW, ovs, discord, "c")
        text = discord.posts[0]["embeds"][0]["description"]
        self.assertIn("1080p wanted (have WEBDL-720p)", text)
        self.assertIn("Searching", text)
        ovs.live = [dict(dl(), title="Ted.2012.1080p.BluRay.x264")]
        p.update_request("upgrade-0-55-1", rec, {}, NOW + 60, ovs, discord, "c")
        self.assertEqual(rec["release_quality"], "1080p BluRay")
        ovs.live, ovs.file = [], ("Bluray-1080p", 1080)
        p.update_request("upgrade-0-55-1", rec, {}, NOW + 120, ovs, discord, "c")
        self.assertEqual(rec["file_quality"], "Bluray-1080p")
        self.assertTrue(rec["done_at"])

    def test_poll_handles_upgrade_ids(self):
        ovs, discord = FakeOverseerr([]), FakeDiscord()
        ovs.file = ("WEBDL-720p", 720)
        state = {"version": 1, "high_water": 100, "tracked": {"upgrade-0-55-1": self.record()}}
        p.poll(state, NOW, ovs, discord, "c")
        self.assertEqual(len(discord.posts), 1)


class NewVersionTests(unittest.TestCase):
    def test_radarr_file_counts_as_in_plex_before_overseerr_notices(self):
        req = movie_req(rid=101)
        ovs, discord = FakeOverseerr([req]), FakeDiscord()
        rec = p.new_record(req, ovs, NOW, mentions=["42"])
        rec["ever_downloaded"] = True
        ovs.live = []
        p.update_request("101", rec, {}, NOW, ovs, discord, "c")
        self.assertIn("Adding to Plex", discord.posts[0]["embeds"][0]["description"])
        ovs.file = ("Bluray-2160p", 2160)
        p.update_request("101", rec, {}, NOW + 60, ovs, discord, "c")
        self.assertEqual(rec["file_quality"], "Bluray-2160p")
        self.assertTrue(rec["done_at"])


class LiveDownloadTests(unittest.TestCase):
    def test_arr_queue_overrides_stale_overseerr_eta(self):
        req = movie_req(rid=101, downloads=[dl(eta=NOW + 86400)])
        ovs, discord = FakeOverseerr([req]), FakeDiscord()
        ovs.live = [dl(eta=NOW + 600)]
        rec = p.new_record(req, ovs, NOW, mentions=["42"])
        p.update_request("101", rec, {}, NOW, ovs, discord, "c")
        self.assertIn(f"<t:{NOW + 600}:R>", discord.posts[0]["embeds"][0]["description"])

    def test_falls_back_to_overseerr_when_arr_unknown(self):
        req = movie_req(rid=101, downloads=[dl(eta=NOW + 900)])
        ovs, discord = FakeOverseerr([req]), FakeDiscord()
        ovs.live = None
        rec = p.new_record(req, ovs, NOW, mentions=["42"])
        p.update_request("101", rec, {}, NOW, ovs, discord, "c")
        self.assertIn(f"<t:{NOW + 900}:R>", discord.posts[0]["embeds"][0]["description"])


class FakeDiscord:
    def __init__(self):
        self.posts = []

    def post(self, channel, payload):
        self.posts.append(payload)
        return str(len(self.posts))

    def edit(self, channel, message_id, payload):
        return True


class PollTests(unittest.TestCase):
    def test_bot_tracked_request_is_not_reposted(self):
        req = movie_req(rid=101)
        state = {"version": 1, "high_water": 100, "tracked": {}}
        ovs, discord = FakeOverseerr([req]), FakeDiscord()
        rec = p.new_record(req, ovs, NOW, mentions=["42"])
        state["tracked"]["101"] = rec
        p.update_request("101", rec, {}, NOW, ovs, discord, "c")
        self.assertEqual(len(discord.posts), 1)  # posted at once: has a mention, no wait
        self.assertIn("4K wanted", discord.posts[0]["embeds"][0]["description"])
        p.poll(state, NOW + 60, ovs, discord, "c")
        self.assertEqual(len(discord.posts), 1)
        self.assertEqual(state["high_water"], 101)
        self.assertEqual(state["tracked"]["101"]["mentions"], ["42"])



DAY = 86400


def ep(eid, season, number, aired_days_ago, has_file=False, monitored=True):
    from datetime import datetime, timezone
    aired = datetime.fromtimestamp(NOW - aired_days_ago * DAY, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": eid, "seasonNumber": season, "episodeNumber": number, "airDateUtc": aired,
            "hasFile": has_file, "monitored": monitored}


class EpisodeGapTests(unittest.TestCase):
    def visionquest(self):
        # 2026-11-27: E1-6 in Plex, E7/E8 grabbed as an .scr and an .exe, blocked at import, never searched again.
        eps = [ep(i, 1, i, 40 - i * 3, has_file=i <= 6) for i in range(1, 9)]
        queue = [{"id": 101, "episodeId": 7, "status": "completed", "trackedDownloadState": "importBlocked"},
                 {"id": 102, "episodeId": 8, "status": "completed", "trackedDownloadState": "importBlocked"}]
        return eps, queue

    def test_blocked_grabs_are_missing_and_stuck(self):
        missing, stuck = b.episode_gaps(*self.visionquest(), NOW)
        self.assertEqual([e["episodeNumber"] for e in missing], [7, 8])
        self.assertEqual(sorted(r["id"] for r in stuck), [101, 102])

    def test_healthy_download_is_not_missing(self):
        eps, _ = self.visionquest()
        queue = [{"id": 1, "episodeId": 7, "status": "downloading", "trackedDownloadState": "downloading"}]
        missing, stuck = b.episode_gaps(eps, queue, NOW)
        self.assertEqual([e["episodeNumber"] for e in missing], [8])
        self.assertEqual(stuck, [])

    def test_just_aired_unaired_and_specials_ignored(self):
        eps = [ep(1, 1, 1, 0.5), ep(2, 1, 2, -7), ep(3, 0, 1, 100), {"id": 4, "seasonNumber": 1, "episodeNumber": 3,
                                                                       "airDateUtc": None, "hasFile": False}]
        self.assertEqual(b.episode_gaps(eps, [], NOW), ([], []))

    def test_season_filter(self):
        eps = [ep(1, 1, 1, 100), ep(2, 2, 1, 50)]
        missing, _ = b.episode_gaps(eps, [], NOW, seasons=[2])
        self.assertEqual([e["id"] for e in missing], [2])

    def test_episode_list_compacts_runs(self):
        eps = [ep(i, 1, i, 10) for i in (1, 2, 3, 5)] + [ep(9, 2, 1, 10)]
        self.assertEqual(b.episode_list(eps), "S01E01-E03, S01E05, S02E01")

    def test_summary_mentions_junk(self):
        missing, stuck = b.episode_gaps(*self.visionquest(), NOW)
        text = b.gap_summary("VisionQuest (2026)", missing, stuck, 8)
        self.assertIn("6 of 8", text)
        self.assertIn("S01E07-E08", text)
        self.assertIn("junk", text)


def blocked(*messages, title="Show S01E01 1080p WEB H264-MeGusta", state="importBlocked"):
    return {"trackedDownloadState": state, "statusMessages": [{"title": title, "messages": list(messages)}]}


class JunkTests(unittest.TestCase):
    # Real Sonarr messages from the 2026-11-27 queue.
    def test_executables_and_dangerous_files(self):
        self.assertTrue(b.is_junk(blocked("Caution: Found executable file with extension: '.exe'")))
        self.assertTrue(b.is_junk(blocked("Caution: Found potentially dangerous file with extension: .scr")))
        self.assertTrue(b.is_junk(blocked("Caution: Found potentially dangerous file with extension: .zipx")))

    def test_lone_archives(self):
        self.assertTrue(b.is_junk(blocked("Invalid video file, unsupported extension: '.7z'")))

    def test_other_blocks_left_for_a_human(self):
        self.assertFalse(b.is_junk(blocked("Unable to parse file")))
        self.assertFalse(b.is_junk(blocked("Invalid video file, unsupported extension: '.rar'")))
        self.assertFalse(b.is_junk(blocked(title="One or more episodes expected in this release were not imported")))
        self.assertFalse(b.is_junk(blocked("Sample")))

    def test_only_import_blocked(self):
        self.assertFalse(b.is_junk(blocked("Caution: Found executable file with extension: '.exe'", state="downloading")))

    def test_junk_caught_while_downloading(self):
        # Ted Lasso S04E10, 2026-11-27: the re-search grabbed another fake; its outputPath already ends in .exe.
        rec = {"trackedDownloadState": "downloading", "outputPath": "/torrents/Ted Lasso S04E10 1080p WEB H264-MeGusta.exe"}
        self.assertTrue(b.is_junk(rec))
        self.assertFalse(b.is_junk({"trackedDownloadState": "downloading", "outputPath": "/torrents/Show S01E01 1080p.mkv"}))
        self.assertFalse(b.is_junk({"trackedDownloadState": "downloading", "outputPath": "/torrents/Show.S01.1080p.WEB"}))


if __name__ == "__main__":
    unittest.main()
