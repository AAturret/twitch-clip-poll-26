import base64
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import app


def assignments(session):
    return {clip["id"]: tier["code"] for clip, tier in zip(session["clips"], session["tiers"])}


class PollTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict("os.environ", {}, clear=True):
            cfg = app.Config()
        cfg.data_dir = Path(tmp.name)
        cfg.poll_html = Path("poll.html")
        cfg.tiers_file = Path("tiers.json")
        cfg.clips_csv = cfg.data_dir / "clips.csv"
        cfg.clips_csv.write_text("url,title\n" + "".join(
            f"https://clips.twitch.tv/Example{i},=1+1\n" for i in range(9)
        ))
        self.cfg = cfg
        self.store = app.PollStore(cfg)

    def test_resume_and_final_round(self):
        first = self.store.allocate_session("v")
        restarted = app.PollStore(self.cfg)
        self.assertEqual(first, restarted.allocate_session("v"))
        restarted.submit_vote("v", first["token"], assignments(first))
        last = self.store.allocate_session("v")
        self.assertEqual(len(last["clips"]), 2)
        self.assertTrue(assignments(first).keys().isdisjoint(assignments(last)))
        self.store.submit_vote("v", last["token"], assignments(last))
        self.assertEqual(self.store.allocate_session("v"), {"finished": True})
        self.assertEqual(restarted.get_dashboard_data()["completed_min"], 1)
        for export in (restarted.export_votes_csv(), restarted.export_ranking_csv()):
            self.assertIn("'=1+1", export)

    def test_configuration(self):
        self.cfg.items_per_round = 10
        with self.cfg.clips_csv.open("a") as out:
            out.write("https://clips.twitch.tv/Example9,extra\n")
        with self.assertRaises(ValueError):
            app.PollStore(self.cfg).get_mode_and_tiers()
        with self.cfg.clips_csv.open("a") as out:
            out.write("https://clips.twitch.tv/Example9,duplicate\n")
        with self.assertRaises(ValueError):
            app.PollStore(self.cfg)

    def test_continuous_rounds(self):
        self.cfg.allow_repeats = True
        first = self.store.allocate_session("v")
        self.store.submit_vote("v", first["token"], assignments(first))
        second = self.store.allocate_session("v")
        self.assertEqual(len(assignments(second)), 7)
        self.assertEqual(len(assignments(first).keys() | assignments(second).keys()), 9)
        self.assertEqual(second, self.store.allocate_session("v"))
        self.store.submit_vote("v", second["token"], assignments(second))
        with self.assertRaises(ValueError):
            self.store.submit_vote("v", second["token"], assignments(second))

    def test_expiry(self):
        first = self.store.allocate_session("v")
        with self.store._connect() as db:
            db.execute("UPDATE sessions SET created_at=0")
        with self.assertRaises(ValueError):
            self.store.submit_vote("v", first["token"], assignments(first))
        self.assertNotEqual(first["token"], self.store.allocate_session("v")["token"])
        for _ in range(2):
            self.assertEqual(self.store.get_dashboard_data()["sessions"]["expired"], 1)

    def test_capacity(self):
        session = self.store.allocate_session("v")
        votes = assignments(session)
        votes.update(dict.fromkeys(list(votes)[:2], "F"))
        with self.assertRaises(ValueError):
            self.store.submit_vote("v", session["token"], votes)
        self.cfg.poll_mode = "double_af"
        self.assertEqual(self.store.submit_vote("v", session["token"], votes)["saved"], 7)

    def test_concurrent_starts_and_legacy_overlap(self):
        other = app.PollStore(self.cfg)
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda store: store.allocate_session("v"), [self.store, other])
            self.assertEqual(first, second)
            with self.store._connect() as db:
                db.execute("INSERT INTO sessions SELECT 'legacy', voter_id, clip_ids_json, "
                           "created_at, completed_at, status FROM sessions")
            def submit(store, token):
                try:
                    store.submit_vote("v", token, assignments(first))
                    return True
                except ValueError:
                    return False
            results = pool.map(submit, [self.store, other], [first["token"], "legacy"])
            self.assertEqual(sum(results), 1)
        self.assertEqual(self.store.get_dashboard_data()["completed_max"], 1)

    def start_server(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(self.store))
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.address = server.server_address

    def request(self, path, body=None, method=None, **headers):
        client = HTTPConnection(*self.address, timeout=5)
        try:
            client.request(method or ("GET" if body is None else "POST"), path, body, headers)
            response = client.getresponse()
            return response.status, response.read(), response.headers
        finally:
            client.close()

    def test_admin_and_health(self):
        self.start_server()
        self.assertEqual(self.request("/health")[0], 200)
        for path in ("/", "/drafts.js"):
            self.assertEqual(self.request(path)[0], 200)
        for path in ("/stats", "/export/ranking.csv", "/export/votes.csv"):
            self.cfg.admin_password = ""
            self.assertEqual(self.request(path)[0], 403)
            self.cfg.admin_password = "test"
            self.assertEqual(self.request(path)[0], 401)
            auth = "Basic " + base64.b64encode(b"admin:test").decode()
            self.assertEqual(self.request(path, Authorization=auth)[0], 200)
        with self.store._connect() as db:
            db.execute("DROP TABLE votes")
        self.assertEqual(self.request("/health")[0], 503)
        self.store = app.PollStore(self.cfg)
        self.cfg.poll_html = self.cfg.data_dir / "missing"
        self.assertEqual(self.request("/health")[0], 503)

    def test_preview(self):
        with patch.dict("os.environ", {
            "POLL_PUBLIC_URL": "https://poll.example.org/",
            "POLL_TITLE": 'Klipy <2026> & "więcej"',
            "POLL_DESCRIPTION": 'Głosuj!"><script>bad()</script>',
            "POLL_THEME_COLOR": "#123456",
        }, clear=True):
            cfg = app.Config()
        cfg.poll_html = self.cfg.poll_html
        self.store.cfg = cfg
        self.start_server()
        status, body, _ = self.request("/", Host="untrusted.example")
        self.assertEqual(status, 200)
        head = body.decode().split("</head>")[0]
        self.assertIn('content="Klipy &lt;2026&gt; &amp; &quot;więcej&quot;"', head)
        self.assertNotIn("<script>bad()", head)
        self.assertNotIn("untrusted.example", head)
        self.assertIn('name="theme-color" content="#123456"', head)
        self.assertIn('property="og:url" content="https://poll.example.org/"', head)
        self.assertEqual(head.count("https://poll.example.org/preview.png"), 2)
        self.assertIn('name="twitter:card" content="summary_large_image"', head)
        for path, mime in (("/preview.png", "image/png"), ("/favicon.jpg", "image/jpeg")):
            status, data, headers = self.request(path)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], mime)
            status, empty, head_headers = self.request(path, method="HEAD")
            self.assertEqual((status, empty), (200, b""))
            self.assertEqual(int(head_headers["Content-Length"]), len(data))
            if mime == "image/png":
                self.assertEqual(data[16:24], bytes.fromhex("000004b000000276"))
        self.assertEqual(self.request("/static/../app.py")[0], 404)

    def test_preview_origin(self):
        self.assertNotIn(b'property="og:image"', app.render_poll(self.cfg))
        for url in ("file:///tmp", "https://user@site.org", "https://site.org/path"):
            with patch.dict("os.environ", {"POLL_PUBLIC_URL": url}, clear=True):
                with self.assertRaises(ValueError):
                    app.Config()

    def test_http_vote(self):
        self.start_server()
        self.cfg.starts_per_minute = 1
        cross_site = {"Sec-Fetch-Site": "cross-site"}
        self.assertEqual(self.request("/api/start", "", **cross_site)[0], 403)
        status, data, headers = self.request("/api/start", "")
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/api/start", "")[0], 429)
        cookie = headers["Set-Cookie"].split(";")[0]
        session = json.loads(data)
        self.assertLess(session["server_time"], session["expires_at"])
        self.assertLessEqual(session["expires_at"] - session["server_time"], self.cfg.session_ttl_seconds)
        body = json.dumps(dict(token=session["token"], assignments=assignments(session)))
        for invalid in ("[]", "null", body):
            self.assertEqual(self.request("/api/submit", invalid)[0], 400)
        self.assertEqual(self.request("/api/submit", body, Cookie=cookie)[0], 200)
        self.assertEqual(self.request("/api/submit", body, Cookie=cookie)[0], 400)


if __name__ == "__main__":
    unittest.main()
