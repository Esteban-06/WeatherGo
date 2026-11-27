import http.cookiejar
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import server


class AccountFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_database = os.environ.get("WEATHERGO_DB")
        os.environ["WEATHERGO_DB"] = str(Path(self.temp_dir.name) / "test.sqlite3")
        server.initialize_database()
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.WeatherGoHandler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.url = "http://127.0.0.1:{0}".format(self.httpd.server_port)
        self.codes = []
        self.mail_patch = patch.object(
            server, "send_verification_email",
            side_effect=lambda address, code: self.codes.append((address, code)),
        )
        self.mail_patch.start()

    def tearDown(self):
        self.mail_patch.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        if self.previous_database is None:
            os.environ.pop("WEATHERGO_DB", None)
        else:
            os.environ["WEATHERGO_DB"] = self.previous_database
        self.temp_dir.cleanup()

    def request(self, path, method="GET", payload=None):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(self.url + path, data=body, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def test_account_creation_email_verification_and_saved_wardrobe(self):
        status, created = self.request("/api/register", "POST", {
            "username": "weather_fan",
            "email": "fan@example.com",
            "password": "correct horse battery staple",
        })
        self.assertEqual(status, 201)
        self.assertEqual(len(created["items"]), 4)
        self.assertEqual(created["items"][0]["category"], "Tops")

        updated_items = created["items"][1:]
        updated_items[0]["name"] = "My changed sample jeans"
        updated_location = {
            "name": "Seattle", "country": "United States",
            "latitude": 47.6062, "longitude": -122.3321,
        }
        status, _ = self.request("/api/state", "PUT", {
            "items": updated_items, "location": updated_location, "photo": None,
        })
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/api/logout", "POST", {})[0], 200)
        status, signed_out = self.request("/api/me")
        self.assertEqual(status, 200)
        self.assertFalse(signed_out["authenticated"])

        status, error = self.request("/api/login", "POST", {
            "username": "weather_fan", "password": "incorrect password",
        })
        self.assertEqual(status, 401)
        self.assertIn("incorrect", error["error"])
        self.assertEqual(self.request("/api/login", "POST", {
            "username": "weather_fan", "password": "correct horse battery staple",
        })[0], 202)
        self.assertEqual(self.codes[-1][0], "fan@example.com")

        code = self.codes[-1][1]
        self.assertEqual(self.request("/api/verify", "POST", {"code": "000000"})[0], 401)
        status, signed_in = self.request("/api/verify", "POST", {"code": code})
        self.assertEqual(status, 200)
        self.assertEqual(signed_in["location"], updated_location)
        self.assertEqual(signed_in["items"][0]["name"], "My changed sample jeans")
        self.assertEqual(self.request("/api/login", "POST", {
            "username": "weather_fan", "password": "correct horse battery staple",
        })[0], 429)

    def test_duplicate_account_and_short_password_are_rejected(self):
        status, _ = self.request("/api/register", "POST", {
            "username": "weather_fan", "email": "fan@example.com", "password": "long enough password",
        })
        self.assertEqual(status, 201)
        status, _ = self.request("/api/register", "POST", {
            "username": "WEATHER_FAN", "email": "another@example.com", "password": "long enough password",
        })
        self.assertEqual(status, 409)
        status, error = self.request("/api/register", "POST", {
            "username": "another_fan", "email": "another@example.com", "password": "short",
        })
        self.assertEqual(status, 400)
        self.assertIn("12", error["error"])


if __name__ == "__main__":
    unittest.main()
