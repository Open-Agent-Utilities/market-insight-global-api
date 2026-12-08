import xml.etree.ElementTree as ET
from unittest import TestCase

from fastapi.testclient import TestClient

from main import app


CLIENT = TestClient(app, follow_redirects=False)
ORIGIN = "https://market-insight-global.com"
QUERY = "?utm_source=directory&next=%2Fdocs%3Fx%3D1"
PAGES = ("/", "/docs", "/pricing", "/bundle", "/privacy", "/terms")


class PublicUrlTests(TestCase):
    def test_public_aliases_redirect_directly(self):
        for origin in (
            "http://market-insight-global.com", "http://www.market-insight-global.com",
            "https://www.market-insight-global.com",
        ):
            for path in (*PAGES, "/docs-page"):
                with self.subTest(origin=origin, path=path):
                    target_path = "/docs" if path == "/docs-page" else path
                    response = CLIENT.get(origin + path + QUERY)
                    self.assertEqual(response.status_code, 308)
                    self.assertEqual(response.headers["location"], ORIGIN + target_path + QUERY)
                    self.assertEqual(CLIENT.get(response.headers["location"]).status_code, 200)

    def test_old_docs_path_and_canonical_head(self):
        for path in ("/docs-page", "/docs-page/", "/docs/"):
            with self.subTest(path=path):
                response = CLIENT.head(ORIGIN + path)
                self.assertEqual(response.status_code, 308)
                self.assertEqual(response.headers["location"], ORIGIN + "/docs")
        for path in PAGES:
            with self.subTest(path=path):
                response = CLIENT.head(ORIGIN + path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"")
                self.assertTrue(response.headers["content-type"].startswith("text/html"))

    def test_legacy_hosts_stop_before_app_routes(self):
        for host in ("py-lib-repository.dev", "www.py-lib-repository.dev"):
            for method, path in (
                ("GET", "/"), ("HEAD", "/docs"), ("GET", "/bundle"),
                ("GET", "/success.html"), ("POST", "/keys/self-serve"), ("POST", "/mcp"),
            ):
                with self.subTest(host=host, method=method, path=path):
                    response = CLIENT.request(method, f"https://{host}{path}")
                    self.assertEqual(response.status_code, 410)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertNotIn("location", response.headers)

    def test_internal_navigation_and_sitemap_use_the_docs_canonical(self):
        for path in ("/", "/pricing", "/privacy", "/terms"):
            with self.subTest(path=path):
                self.assertIn('href="/docs"', CLIENT.get(ORIGIN + path).text)
        docs = CLIENT.get(ORIGIN + "/docs")
        self.assertIn(f'rel="canonical" href="{ORIGIN}/docs"', docs.text)
        self.assertIn('id="get-access"', docs.text)
        sitemap = ET.fromstring(CLIENT.get(ORIGIN + "/sitemap.xml").content)
        urls = {entry.text for entry in sitemap.findall(".//{*}loc")}
        self.assertEqual(urls, {ORIGIN + "/", ORIGIN + "/docs", ORIGIN + "/bundle"})

    def test_api_discovery_and_unauthenticated_rest_on_www_do_not_redirect(self):
        alias = "https://www.market-insight-global.com"
        self.assertEqual(CLIENT.get(alias + "/v1/analytics/yield-curve").status_code, 401)
        for path in ("/mcp", "/v1/mcp"):
            with self.subTest(path=path):
                response = CLIENT.post(alias + path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["result"]["tools"])

    def test_double_slash_does_not_redirect_to_home(self):
        response = CLIENT.get("https://www.market-insight-global.com//")
        self.assertNotEqual(response.headers.get("location"), ORIGIN + "/")
