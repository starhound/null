from __future__ import annotations

import unittest

from null.ui.assets import Assets


class OperatorAssetsTests(unittest.TestCase):
    def test_launcher_assets_are_public_and_no_store(self) -> None:
        assets = Assets("http://127.0.0.1:18124")

        response = assets.get("/launch", authenticated=False)

        self.assertIsNotNone(response)
        headers, body = response
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn(b"launch.js", body)

    def test_review_assets_require_a_session(self) -> None:
        assets = Assets("http://127.0.0.1:18124")

        with self.assertRaises(PermissionError):
            assets.get("/review", authenticated=False)

        response = assets.get("/review", authenticated=True)
        self.assertIsNotNone(response)
        self.assertIn("connect-src 'self'", response[0]["Content-Security-Policy"])

    def test_api_and_unknown_paths_are_not_shadowed(self) -> None:
        assets = Assets("http://127.0.0.1:18124")

        self.assertIsNone(assets.get("/review/queue", authenticated=True))
        self.assertIsNone(assets.get("/not-a-static-asset", authenticated=True))

    def test_websocket_csp_uses_configured_origin_not_request_input(self) -> None:
        assets = Assets("https://factory.example:8443")

        self.assertIn("wss://factory.example:8443", assets.csp)
        self.assertNotIn("ws://factory.example:8443", assets.csp)

    def test_invalid_configured_origins_are_rejected(self) -> None:
        for origin in ("/relative", "http://example.test/path", "http://x:99999"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                Assets(origin)


if __name__ == "__main__":
    unittest.main()
