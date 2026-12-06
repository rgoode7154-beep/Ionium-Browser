import io
import os
import tempfile
import unittest
from unittest.mock import patch


_test_data = tempfile.TemporaryDirectory()
os.environ["BROWSER_DATA"] = _test_data.name

import Main


class BrowserWebTests(unittest.TestCase):
    def setUp(self):
        Main.app.config.update(TESTING=True, SECRET_KEY="test-session-secret")
        self.client = Main.app.test_client()

    def test_normalize_url_and_search_query(self):
        self.assertEqual(Main._normalize_url("example.org"), "https://example.org")
        self.assertEqual(
            Main._normalize_url("cute dog"),
            "https://www.google.com/search?q=cute+dog",
        )
        with self.assertRaises(ValueError):
            Main._normalize_url("javascript:alert(1)")
        with self.assertRaises(ValueError):
            Main._normalize_url("ftp://example.org")
        with self.assertRaises(ValueError):
            Main._normalize_url("https://user:pass@example.org")
        self.assertEqual(Main._normalize_url("example.org:8443"), "https://example.org:8443")

    def test_login_requires_token_and_blocks_cross_origin_mutations(self):
        wrong = self.client.post(
            "/login",
            data={"token": "wrong"},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(wrong.status_code, 401)

        padded = self.client.post(
            "/login",
            data={"token": f" \t{Main.ACCESS_TOKEN}\r\n"},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(padded.status_code, 200)

        login = self.client.post(
            "/login",
            data={"token": Main.ACCESS_TOKEN},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(login.status_code, 200)

        cross_origin = self.client.post(
            "/logout",
            headers={"Origin": "http://attacker.example"},
        )
        self.assertEqual(cross_origin.status_code, 403)
        cross_origin_read = self.client.get(
            "/api/history",
            headers={"Sec-Fetch-Site": "same-site"},
        )
        self.assertEqual(cross_origin_read.status_code, 403)

    def test_password_vault_encrypts_and_checks_passphrase(self):
        Main.VAULT_FILE = Main.DATA_DIR / "test-passwords.enc"
        Main.VAULT_FILE.unlink(missing_ok=True)
        Main._write_vault(
            "correct horse battery",
            [{"url": "https://example.org", "username": "alice", "password": "secret-value"}],
        )
        self.assertNotIn(b"secret-value", Main.VAULT_FILE.read_bytes())
        self.assertEqual(
            Main._read_vault("correct horse battery")[0]["password"],
            "secret-value",
        )
        with self.assertRaisesRegex(ValueError, "Incorrect vault passphrase"):
            Main._read_vault("incorrect passphrase")

    def test_csv_import_stores_encrypted_password_data(self):
        Main.VAULT_FILE = Main.DATA_DIR / "route-passwords.enc"
        Main.VAULT_FILE.unlink(missing_ok=True)
        self.client.post(
            "/login",
            data={"token": Main.ACCESS_TOKEN},
            headers={"Origin": "http://localhost"},
        )
        response = self.client.post(
            "/api/passwords/import",
            data={
                "passphrase": "correct horse battery",
                "file": (
                    io.BytesIO(b"url,username,password\nhttps://example.org,alice,secret-value\n"),
                    "passwords.csv",
                ),
            },
            headers={"Origin": "http://localhost"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["imported"], 1)
        self.assertNotIn(b"secret-value", Main.VAULT_FILE.read_bytes())

    def test_tab_refresh_configures_download_directory(self):
        with patch.object(Main, "_targets", return_value=[]), patch.object(
            Main,
            "_browser_websocket_url",
            return_value="ws://chromium/devtools/browser/test",
        ), patch.object(Main, "_cdp_send", return_value={}) as send:
            self.client.post(
                "/login",
                data={"token": Main.ACCESS_TOKEN},
                headers={"Origin": "http://localhost"},
            )
            response = self.client.get("/api/tabs")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(send.call_args.args[1], "Browser.setDownloadBehavior")
        self.assertEqual(send.call_args.args[2]["downloadPath"], "/downloads")

    def test_tab_api_does_not_expose_debug_websocket_urls(self):
        target = {
            "id": "test-tab",
            "title": "Blank",
            "url": "about:blank",
            "type": "page",
            "webSocketDebuggerUrl": "ws://localhost:9222/devtools/page/test-tab",
        }
        with patch.object(Main, "_targets", return_value=[target]), patch.object(
            Main, "_configure_downloads"
        ):
            self.client.post(
                "/login",
                data={"token": Main.ACCESS_TOKEN},
                headers={"Origin": "http://localhost"},
            )
            response = self.client.get("/api/tabs")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("webSocketDebuggerUrl", response.json["tabs"][0])

    def test_cannot_close_the_last_browser_tab(self):
        with patch.object(
            Main,
            "_targets",
            return_value=[{"id": "only-tab", "type": "page"}],
        ), patch.object(Main, "_cdp_send") as send:
            self.client.post(
                "/login",
                data={"token": Main.ACCESS_TOKEN},
                headers={"Origin": "http://localhost"},
            )
            response = self.client.delete(
                "/api/tabs/only-tab",
                headers={"Origin": "http://localhost"},
            )
        self.assertEqual(response.status_code, 409)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
