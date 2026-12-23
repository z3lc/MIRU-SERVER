import http.client
import importlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path


_TEMP = tempfile.TemporaryDirectory()
os.environ["MIRU_DATA_DIR"] = _TEMP.name
os.environ["MIRU_SETUP_TOKEN"] = "test-setup-secret-with-enough-entropy"
os.environ["MIRU_PUBLIC_URL"] = "https://miru.example.test"

import server


class ServerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        status, data, _ = cls.request(
            "POST", "/api/v1/admin/setup",
            {"username": "admin", "password": "correct-horse-battery", "setupToken": os.environ["MIRU_SETUP_TOKEN"]},
            headers={"Content-Type": "application/json"},
        )
        if status != 201:
            raise RuntimeError(f"Could not create test administrator: {status} {data}")
        cls.admin_token = data["token"]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=3)
        _TEMP.cleanup()

    @classmethod
    def request(cls, method, path, payload=None, token=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        request_headers = dict(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            request_headers["Content-Type"] = "application/json"
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        response_headers = dict(response.getheaders())
        connection.close()
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = raw
        return response.status, data, response_headers

    @classmethod
    def pair_device(cls, name="Integration test"):
        status, pairing, _ = cls.request(
            "POST", "/api/v1/admin/pairings", {}, cls.admin_token
        )
        if status != 201:
            raise AssertionError(f"Pairing creation failed: {status} {pairing}")
        code = pairing["code"]
        status, paired, _ = cls.request(
            "POST", "/api/v1/pair", {"code": code, "deviceName": name}
        )
        if status != 201:
            raise AssertionError(f"Pairing failed: {status} {paired}")
        return paired

    def test_setup_requires_the_secret(self):
        status, _, _ = self.request(
            "POST", "/api/v1/admin/setup",
            {"username": "attacker", "password": "correct-horse-battery", "setupToken": "wrong"},
        )
        self.assertEqual(status, 403)

    def test_login_and_rate_limit(self):
        status, data, _ = self.request(
            "POST", "/api/v1/admin/login",
            {"username": "admin", "password": "correct-horse-battery"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["token"])
        for _ in range(9):
            status, _, _ = self.request(
                "POST", "/api/v1/admin/login",
                {"username": "admin", "password": "incorrect-password"},
            )
            self.assertEqual(status, 401)
        status, _, _ = self.request(
            "POST", "/api/v1/admin/login",
            {"username": "admin", "password": "incorrect-password"},
        )
        self.assertEqual(status, 429)

    def test_pairing_uses_canonical_https_url_and_code_is_single_use(self):
        status, pairing, _ = self.request(
            "POST", "/api/v1/admin/pairings", {}, self.admin_token
        )
        self.assertEqual(status, 201)
        code = pairing["code"]
        status, details, _ = self.request(
            "GET", f"/api/v1/admin/pairings/{code}", token=self.admin_token
        )
        self.assertEqual(status, 200)
        self.assertTrue(details["pairUrl"].startswith("https://miru.example.test/pair?code="))
        status, paired, _ = self.request(
            "POST", "/api/v1/pair", {"code": code, "deviceName": "Pair test"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(paired["server"], "https://miru.example.test")
        status, _, _ = self.request(
            "POST", "/api/v1/pair", {"code": code, "deviceName": "Replay"}
        )
        self.assertEqual(status, 400)

    def test_sync_and_unpair_preserve_shared_history(self):
        paired = self.pair_device("Sync test")
        with server.database() as db:
            initial_cursor = db.execute("SELECT COALESCE(MAX(revision),0) FROM changes").fetchone()[0]
        status, result, _ = self.request(
            "POST", "/api/v1/sync",
            {"changes": [
                {"namespace": "localstorage", "key": "miru-settings", "value": {"theme": "dark"}},
                {"namespace": "localstorage", "key": "miru-favourites/test", "deleted": True},
            ]},
            paired["token"],
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["accepted"], 2)
        status, result, _ = self.request("GET", f"/api/v1/sync?since={initial_cursor}", token=paired["token"])
        self.assertEqual(status, 200)
        self.assertEqual(result["changes"][0]["value"], {"theme": "dark"})
        self.assertTrue(result["changes"][1]["deleted"])
        self.assertEqual(result["cursor"], result["changes"][-1]["revision"])
        status, _, _ = self.request("DELETE", "/api/v1/device", token=paired["token"])
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/api/v1/sync?since=0", token=paired["token"])
        self.assertEqual(status, 401)
        with server.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM changes WHERE device_id=?", (paired["deviceId"],)).fetchone()[0], 2)

    def test_sync_activity_includes_source_and_image_details(self):
        paired = self.pair_device("Detailed sync test")
        post = {"id": 12345, "source": "Danbooru", "title": "Test artwork",
                "postUrl": "https://danbooru.donmai.us/posts/12345",
                "imageUrl": "https://cdn.example.test/test.jpg"}
        status, result, _ = self.request(
            "POST", "/api/v1/sync",
            {"changes": [
                {"namespace": "localstorage", "key": "miru-settings",
                 "value": json.dumps({"sources": {"Danbooru": True, "TBIB": True}})},
                {"namespace": "localstorage", "key": "miru-favourite-posts/Danbooru%3A12345", "value": json.dumps(post)},
            ]},
            paired["token"],
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["accepted"], 2)
        status, result, _ = self.request(
            "POST", "/api/v1/sync",
            {"changes": [{"namespace": "localstorage", "key": "miru-settings",
                          "value": json.dumps({"sources": {"Danbooru": True, "TBIB": False}})}]},
            paired["token"],
        )
        self.assertEqual(status, 200)
        status, dashboard, _ = self.request("GET", "/api/v1/admin/devices", token=self.admin_token)
        self.assertEqual(status, 200)
        device = next(item for item in dashboard["devices"] if item["id"] == paired["deviceId"])
        source_details = [detail for item in device["logs"] if "source setting" in item["message"]
                          for detail in json.loads(item["details_json"])]
        self.assertEqual({item["source"] for item in source_details}, {"Danbooru", "TBIB"})
        self.assertTrue(any(item["enabled"] for item in source_details))
        self.assertTrue(any(not item["enabled"] for item in source_details))

        receiver = self.pair_device("Receiving device")
        status, received, _ = self.request("GET", "/api/v1/sync?since=0", token=receiver["token"])
        self.assertEqual(status, 200)
        status, dashboard, _ = self.request("GET", "/api/v1/admin/devices", token=self.admin_token)
        receiving_device = next(item for item in dashboard["devices"] if item["id"] == receiver["deviceId"])
        received_source_details = [detail for item in receiving_device["logs"] if "source setting" in item["message"]
                                   for detail in json.loads(item["details_json"])]
        self.assertTrue(any(item["source"] == "TBIB" and not item["enabled"] for item in received_source_details))
        image_log = next(item for item in device["logs"] if "favourite metadata" in item["message"])
        image_details = json.loads(image_log["details_json"])
        self.assertEqual(image_details[0]["name"], "Test artwork")
        self.assertEqual(image_details[0]["id"], "12345")
        self.assertEqual(image_details[0]["url"], "https://danbooru.donmai.us/posts/12345")

    def test_admin_revocation_blocks_device_but_keeps_sync_history(self):
        paired = self.pair_device("Admin revoke test")
        status, result, _ = self.request(
            "POST", "/api/v1/sync",
            {"changes": [{"namespace": "localstorage", "key": "miru-settings", "value": {"accent": "blue"}}]},
            paired["token"],
        )
        self.assertEqual(status, 200)
        status, _, _ = self.request(
            "DELETE", f"/api/v1/admin/devices/{paired['deviceId']}", token=self.admin_token
        )
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/api/v1/sync?since=0", token=paired["token"])
        self.assertEqual(status, 401)
        with server.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM changes").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT revoked FROM devices WHERE id=?", (paired["deviceId"],)).fetchone()[0], 1)

    def test_sync_response_is_bounded_and_paginated(self):
        paired = self.pair_device("Large sync test")
        with server.database() as db:
            for index in range(6):
                db.execute(
                    "INSERT INTO changes(namespace,item_key,value_json,deleted,updated_at,device_id) "
                    "VALUES(?,?,?,?,?,?)",
                    ("test", f"large-{index}", json.dumps("x" * 900_000), 0, 1, paired["deviceId"]),
                )
        status, result, _ = self.request("GET", "/api/v1/sync?since=0", token=paired["token"])
        self.assertEqual(status, 200)
        self.assertTrue(result["hasMore"])
        self.assertLessEqual(len(json.dumps(result).encode()), server.MAX_SYNC_RESPONSE + 512)
        self.assertGreater(result["cursor"], 0)
        first_cursor = result["cursor"]
        status, next_page, _ = self.request(
            "GET", f"/api/v1/sync?since={first_cursor}", token=paired["token"]
        )
        self.assertEqual(status, 200)
        self.assertFalse(next_page["hasMore"])
        self.assertGreater(next_page["cursor"], first_cursor)

    def test_dashboard_has_csp_and_security_headers(self):
        status, html, headers = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("script-src 'nonce-", headers["Content-Security-Policy"])
        self.assertIn(b'script nonce="', html)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")

    def test_public_url_rejects_malformed_urls(self):
        self.assertTrue(server.valid_public_url("https://sync.example.test"))
        self.assertTrue(server.valid_public_url("http://localhost:8787"))
        self.assertTrue(server.valid_public_url("http://192.168.1.10:8787"))
        self.assertFalse(server.valid_public_url("not-a-url"))
        self.assertFalse(server.valid_public_url("https://sync.example.test/?unsafe=1"))

    def test_z_pair_rate_limit(self):
        with server.RATE_LIMIT_LOCK:
            server.RATE_LIMITS.pop("pair:127.0.0.1", None)
        for _ in range(20):
            status, _, _ = self.request("POST", "/api/v1/pair", {"code": "00000000"})
            self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/v1/pair", {"code": "00000000"})
        self.assertEqual(status, 429)


if __name__ == "__main__":
    unittest.main()
