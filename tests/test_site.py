import unittest

from fastapi.testclient import TestClient

from pr_review_agent.main import app


class ShowcaseSiteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_root_serves_json_for_api_clients_and_html_for_browsers(self):
        api_resp = self.client.get("/", headers={"accept": "application/json"})
        self.assertEqual(api_resp.status_code, 200)
        self.assertIn("application/json", api_resp.headers["content-type"])
        self.assertEqual(api_resp.json()["status"], "running")

        html_resp = self.client.get("/", headers={"accept": "text/html,application/xhtml+xml"})
        self.assertEqual(html_resp.status_code, 200)
        self.assertIn("text/html", html_resp.headers["content-type"])
        for needle in (
            "StaffReview",
            "https://kuldeep-pal.in",
            "https://github.com/apps/staffreview",
            "https://github.com/kuldeep27396/pr-review-agent",
            "CodeRabbit",
            "PUBLICATION_MODE=off",
        ):
            self.assertIn(needle, html_resp.text)

    def test_showcase_and_static_assets_serve_200(self):
        for path, ctype in (
            ("/showcase", "text/html"),
            ("/static/styles.css", "text/css"),
            ("/static/app.js", "javascript"),
            ("/assets/staffreview-logo.png", "image/png"),
            ("/assets/hero-studio.jpg", "image/jpeg"),
            ("/assets/architecture-flow.jpg", "image/jpeg"),
            ("/assets/privacy-vault.jpg", "image/jpeg"),
        ):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"{path} failed: {resp.status_code}")
            self.assertIn(ctype, resp.headers["content-type"], f"{path} bad content-type")


if __name__ == "__main__":
    unittest.main()
