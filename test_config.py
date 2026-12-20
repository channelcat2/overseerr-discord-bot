import json
import os
import subprocess
import sys
import tempfile
import unittest

import config
from import_requestrr import convert

OLD = {"ChatClients": {"Discord": {"BotToken": "t", "NotificationChannels": ["5"], "MonitoredChannels": ["6"]}},
       "DownloadClients": {"Overseerr": {"Hostname": "h", "Port": 5055, "UseSSL": False, "ApiKey": "k", "Movies": {
           "Categories": [{"Name": "Movie-4K", "Is4K": True, "ServiceId": 1, "ProfileId": 7, "RootFolder": "/m"}]}}}}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def write(self, data, name="config.json"):
        path = os.path.join(self.dir.name, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_imported_settings_load(self):
        cfg = config.load(self.write(convert(OLD)), {})
        self.assertEqual(cfg["overseerr"], {"url": "http://h:5055", "api_key": "k"})
        self.assertEqual(cfg["discord"], {"bot_token": "t", "channel_id": "5"})
        self.assertEqual(cfg["movie_commands"]["movie-4k"],
                         {"is_4k": True, "server_id": 1, "profile_id": 7, "root_folder": "/m"})

    def test_environment_supplies_secrets(self):
        path = self.write({"discord": {"channel_id": 5}, "overseerr": {"url": "http://h"}})
        cfg = config.load(path, {"DISCORD_BOT_TOKEN": "a", "OVERSEERR_API_KEY": "b"})
        self.assertEqual((cfg["discord"]["bot_token"], cfg["overseerr"]["api_key"]), ("a", "b"))

    def test_error_names_what_is_missing_but_no_value(self):
        with self.assertRaises(SystemExit) as e:
            config.load(self.write({"discord": {"bot_token": "hidden"}}), {})
        self.assertIn("overseerr.api_key", str(e.exception))
        self.assertNotIn("hidden", str(e.exception))

    def test_importer_never_overwrites(self):
        old, new = self.write(OLD, "settings.json"), os.path.join(self.dir.name, "new.json")
        run = lambda: subprocess.run([sys.executable, "import_requestrr.py", old, new], capture_output=True).returncode
        self.assertEqual(run(), 0)
        self.assertNotEqual(run(), 0)


if __name__ == "__main__":
    unittest.main()
