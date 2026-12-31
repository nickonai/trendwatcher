"""End-to-end check of the search program against a fake Apify server.

Run: python3 -m unittest tests/test_poisk.py
"""
import csv
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / ".agents/skills/trendwatcher/scripts/poisk.py"
KEY = "apify_api_test"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 20_000


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def reel(code, author, plays, followers, likes, days=30, **extra):
    return {"shortCode": code, "authorUsername": author, "plays": plays, "authorFollowers": followers, "likes": likes,
            "postedAt": ago(days), "durationSeconds": 12, "reelUrl": f"https://www.instagram.com/reel/{code}/",
            "caption": "<script>alert(1)</script>", "keyword": "cafe", **extra}


class FakeApify(BaseHTTPRequestHandler):
    calls = []

    def reply(self, data, raw=False):
        body = data if raw else json.dumps(data).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        if self.path == "/video.mp4":
            return self.reply(MP4, raw=True)
        if self.headers["Authorization"] != f"Bearer {KEY}":
            self.send_error(401)
        elif self.path.startswith("/users/me/limits"):
            self.reply({"data": {"limits": {"maxMonthlyUsageUsd": 5}, "current": {"monthlyUsageUsd": 1.5},
                                 "monthlyUsageCycle": {"endAt": "2030-01-26T00:00:00Z"}}})
        elif "/datasets/search/" in self.path:
            self.reply([reel("GOOD", "small", 900_000, 1_000, 40_000, videoUrl=f"{base}/video.mp4"),
                        reel("USUAL", "steady", 500_000, 10_000, 20_000),
                        reel("ADS", "promo", 400_000, 559, 2_000),
                        reel("BIG", "star", 100_000, 900_000, 9_000)])
        elif "/datasets/profiles/" in self.path:
            rows = [("small", n) for n in (300, 400, 500, 600, 700)] + [("steady", n) for n in (3, 4, 4, 5, 5)]
            self.reply([{"inputUrl": f"https://www.instagram.com/{a}/", "authorUsername": a, "shortCode": f"{a}{i}",
                         "plays": n if a == "small" else n * 100_000, "postedAt": ago(20)} for i, (a, n) in enumerate(rows)])
        elif "/datasets/video-breakdown/" in self.path:
            self.reply([{"status": "ok", "videoId": "GOOD", "summary": "Мопс", "shotCount": 1, "hook": {"text": "Мопс"},
                         "shots": [{"start": 0, "end": 5, "action": "Мопс <b>наливает</b> молоко"}]}])
        else:
            self.reply([{"shortCode": "USUAL", "downloadedVideo": f"{base}/video.mp4"}])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append((self.path, body))
        kind = "profiles" if "profiles" in body else "search"
        kind = "video-breakdown" if "urls" in body else "download" if "username" in body else kind
        self.reply({"data": {"id": "r1", "status": "SUCCEEDED", "defaultDatasetId": kind}})

    def log_message(self, *_):
        pass


class UserPath(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), FakeApify)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.key = self.home / "key.txt"
        self.key.write_text(f"\ufeff  {KEY}\n", encoding="utf-8")

    def run_script(self, *args):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args], cwd=self.home, capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "POISK_API": f"http://127.0.0.1:{self.server.server_port}",
                 "POISK_KEY_FILE": str(self.key), "POISK_PAUSE": "0"})
        self.assertNotIn(KEY, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def reels(self):
        return json.loads((self.home / "poiski/p/roliki.json").read_text(encoding="utf-8"))

    def ideas(self):
        with (self.home / "idei.csv").open(encoding="utf-8-sig", newline="") as file:
            return list(csv.reader(file, delimiter=";"))

    def test_whole_path(self):
        self.assertIn("3.50 $", self.run_script("proverka").stdout)
        found = self.run_script("iskat", "poiski/p", "--zapros", "cafe").stdout
        self.assertIn("прошли проверку 2", found)
        self.assertIn("maxTotalChargeUsd=0.023", FakeApify.calls[-1][0])
        self.run_script("iskat", "poiski/cap", "--zapros", "cafe", "--predel", "0,005")
        self.assertIn("maxTotalChargeUsd=0.005", FakeApify.calls[-1][0])
        self.assertIn("больше нуля", self.run_script("iskat", "poiski/cap", "--zapros", "cafe", "--predel", "0").stderr)
        self.assertIn("рекламу", self.reels()["ADS"]["itog"])
        self.assertIn("мало просмотров", self.reels()["BIG"]["itog"])

        self.run_script("obychno", "poiski/p", "--rolik", "GOOD", "USUAL")
        self.assertEqual(self.reels()["GOOD"]["obychno"], 500)
        self.assertEqual(self.reels()["GOOD"]["itog"], "залетел")
        self.assertIn("обычное дело", self.reels()["USUAL"]["itog"])

        rivals = self.run_script("konkurenty", "poiski/r", "--avtor", "https://www.instagram.com/steady/", "@small").stdout
        self.assertIn("@steady: роликов 5, обычно 400 тыс.", rivals)

        self.run_script("sceny", "poiski/p", "--rolik", "GOOD")
        self.assertIn("--cherez-apify", self.run_script("skachat", "poiski/p", "--rolik", "GOOD", "USUAL").stdout)
        self.assertFalse((self.home / "poiski/p/video/USUAL.mp4").exists())
        self.run_script("skachat", "poiski/p", "--rolik", "USUAL", "--cherez-apify")
        self.assertTrue((self.home / "poiski/p/video/USUAL.mp4").exists())

        (self.home / "poiski/p/razbor.json").write_text(json.dumps({
            "biznes": "Кофейня", "vyvod": "Вывод", "nachat_s": ["GOOD"],
            "roliki": [{"id": "GOOD", "nazvanie": "<script>x</script>", "pochemu": "мило", "priyom": "ошибся",
                        "vasha_versiya": "кот", "slozhnost": "просто"}]}), encoding="utf-8")
        self.run_script("stranica", "poiski/p")
        page = (self.home / "poiski/p/stranica.html").read_text(encoding="utf-8")
        self.assertIn('src="video/GOOD.mp4#t=0.1"', page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("<b>наливает", page)

        ideas = self.ideas()
        self.assertEqual(len(ideas), 2)
        self.assertEqual(ideas[1][1:4], ["https://www.instagram.com/reel/GOOD/", "900000", "1000"])
        # The user edits the table; the next page must not lose or repeat rows.
        table = self.home / "idei.csv"
        table.write_text(table.read_text(encoding="utf-8-sig").replace("кот", "мой кот"), encoding="cp1251")
        self.run_script("stranica", "poiski/p")
        self.assertEqual(len(self.ideas()), 2)
        self.assertEqual(self.ideas()[1][6], "мой кот")

    def test_problems_are_explained(self):
        self.assertIn("Нет таких роликов", self.run_script("sceny", "poiski/p", "--rolik", "NOPE").stderr)
        self.key.write_text("apify_api_wrong", encoding="utf-8")
        self.assertIn("не принял ключ", self.run_script("proverka").stderr)
        self.key.write_text("пусто", encoding="utf-8")
        self.assertIn("не найден", self.run_script("proverka").stderr)


if __name__ == "__main__":
    unittest.main()
