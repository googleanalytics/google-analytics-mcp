"""Offline integration tests using only synthetic data and authentication."""
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from starlette.testclient import TestClient
from analytics_mcp.vercel_app import app, allowed_hosts

# Deliberately public, non-secret fixture; never used outside these tests.
TOKEN = "mock-test-token-not-a-real-secret-000"
HOST = "google-analytics-mcp-fixture-abc123.vercel.app"
PREVIEW = {
    "VERCEL": "1",
    "VERCEL_ENV": "preview",
    "VERCEL_TARGET_ENV": "preview",
    "VERCEL_URL": HOST,
    "VERCEL_PROJECT_PRODUCTION_URL": "google-analytics-mcp-gold.vercel.app",
    "VERCEL_BRANCH_URL": "google-analytics-mcp-git-fixture.vercel.app",
    "MCP_DATA_MODE": "mock",
    "MCP_API_TOKEN": TOKEN,
}
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}
TOOL_ARGS = {
    "get_account_summaries": {},
    "list_google_ads_links": {"property_id": 123},
    "get_property_details": {"property_id": 123},
    "list_property_annotations": {"property_id": 123},
    "get_custom_dimensions_and_metrics": {"property_id": 123},
    "run_report": {"property_id": 123, "date_ranges": [], "dimensions": [], "metrics": []},
    "run_realtime_report": {"property_id": 123, "dimensions": [], "metrics": []},
    "run_funnel_report": {"property_id": 123, "funnel_steps": []},
    "run_conversions_report": {
        "property_id": 123, "date_ranges": [], "dimensions": [],
        "metrics": [], "conversion_spec": {},
    },
}


def rpc(client, method="tools/list", params=None, headers=HEADERS):
    return client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


class OfflinePreviewTests(unittest.TestCase):
    def setUp(self):
        # Any network or ADC lookup is a test failure, not a mocked API result.
        for target in (
            "socket.socket.connect", "socket.socket.connect_ex",
            "socket.getaddrinfo", "socket.create_connection",
            "google.auth.default",
            "analytics_mcp.tools.client.create_admin_api_client",
            "analytics_mcp.tools.client.create_data_api_client",
            "analytics_mcp.tools.client.create_admin_alpha_api_client",
            "analytics_mcp.tools.client.create_data_api_alpha_client",
        ):
            p = patch(target, side_effect=AssertionError(f"Forbidden: {target}"))
            p.start()
            self.addCleanup(p.stop)

    def request(self, env=PREVIEW, headers=HEADERS, host=HOST, method="tools/list"):
        with patch.dict(os.environ, env, clear=True):
            with TestClient(app, base_url=f"https://{host}") as c:
                return rpc(c, method, headers=headers)

    def test_exact_preview_host(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            self.assertEqual(allowed_hosts(), {HOST})

    def test_initialize(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                r = rpc(c, "initialize", {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "offline-test", "version": "1"},
                })
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIn("MOCK PREVIEW", r.json()["result"]["serverInfo"]["name"])

    def test_tool_discovery(self):
        r = self.request()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["cache-control"], "no-store")
        tools = r.json()["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, set(TOOL_ARGS))
        self.assertTrue(all("MOCK ONLY" in t["description"] for t in tools))

    def test_all_nine_calls(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                for name, arguments in TOOL_ARGS.items():
                    with self.subTest(tool=name):
                        r = rpc(c, "tools/call", {"name": name, "arguments": arguments})
                        self.assertEqual(r.status_code, 200, r.text)
                        result = r.json()["result"]
                        self.assertFalse(result.get("isError"), result)
                        payload = json.loads(result["content"][0]["text"])
                        self.assertTrue(payload["synthetic"])
                        self.assertEqual(payload["data_mode"], "mock")
                        self.assertEqual(payload["tool"], name)
                        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_invalid_schema(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                r = rpc(c, "tools/call", {"name": "run_report", "arguments": {}})
                self.assertTrue(r.json()["result"]["isError"])

    def test_unknown_tool(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                r = rpc(c, "tools/call", {"name": "nonexistent", "arguments": {}})
                self.assertTrue(r.json()["result"]["isError"])

    def test_missing_auth(self):
        r = self.request(headers={"Accept": HEADERS["Accept"]})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.headers["www-authenticate"], "Bearer")
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_wrong_auth(self):
        r = self.request(headers={**HEADERS, "Authorization": "Bearer wrong"})
        self.assertEqual(r.status_code, 401)

    def test_duplicate_auth(self):
        r = self.request(headers=[*HEADERS.items(), ("Authorization", f"Bearer {TOKEN}")])
        self.assertEqual(r.status_code, 401)

    def test_bad_token_configuration(self):
        for token in ("", "short", "x" * 31, "é" * 40, " " * 40, "x" * 257):
            with self.subTest(token_length=len(token)):
                r = self.request(env={**PREVIEW, "MCP_API_TOKEN": token})
                self.assertEqual(r.status_code, 503)

    def test_origin_rejected(self):
        for origin in ("null", f"https://{HOST}", "https://vacatravel.xyz"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request(headers={**HEADERS, "Origin": origin}).status_code, 403)

    def test_other_hosts_rejected(self):
        for host in (
            "vacatravel.xyz", "www.vacatravel.xyz", "localhost", "127.0.0.1",
            "google-analytics-mcp-gold.vercel.app",
            PREVIEW["VERCEL_BRANCH_URL"], "other.vercel.app", f"{HOST}.evil.test",
        ):
            with self.subTest(host=host):
                self.assertEqual(self.request(host=host).status_code, 400)

    def test_duplicate_host_rejected(self):
        r = self.request(headers=[*HEADERS.items(), ("Host", HOST), ("Host", HOST)])
        self.assertEqual(r.status_code, 400)

    def test_forwarded_host_cannot_bypass(self):
        r = self.request(host="vacatravel.xyz", headers={**HEADERS, "X-Forwarded-Host": HOST})
        self.assertEqual(r.status_code, 400)

    def test_bad_generated_hostname_configuration(self):
        for bad in ("", "*.vercel.app", "https://" + HOST, HOST + ":443",
                    "vacatravel.xyz", "www.vacatravel.xyz", "localhost",
                    PREVIEW["VERCEL_PROJECT_PRODUCTION_URL"], PREVIEW["VERCEL_BRANCH_URL"],
                    HOST + ".evil.test", HOST + "/", "-bad.vercel.app"):
            with self.subTest(host=bad):
                self.assertEqual(self.request(env={**PREVIEW, "VERCEL_URL": bad}).status_code, 503)

    def test_missing_required_configuration(self):
        for key in ("VERCEL", "VERCEL_ENV", "VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL", "MCP_DATA_MODE"):
            with self.subTest(key=key):
                env = dict(PREVIEW)
                del env[key]
                self.assertEqual(self.request(env=env).status_code, 503)

    def test_invalid_data_mode(self):
        for mode in ("live", "MOCK", "unknown", ""):
            with self.subTest(mode=mode):
                self.assertEqual(self.request(env={**PREVIEW, "MCP_DATA_MODE": mode}).status_code, 503)

    def test_non_preview_environment(self):
        for stage in ("production", "development", "unknown"):
            with self.subTest(stage=stage):
                self.assertEqual(self.request(env={**PREVIEW, "VERCEL_ENV": stage}).status_code, 503)

    def test_production_target_rejected(self):
        self.assertEqual(self.request(env={**PREVIEW, "VERCEL_TARGET_ENV": "production"}).status_code, 503)

    def test_local_mode_cannot_override_vercel(self):
        self.assertEqual(self.request(env={**PREVIEW, "MCP_LOCAL_TEST": "1"}).status_code, 503)

    def test_explicit_local_mock(self):
        env = {"MCP_LOCAL_TEST": "1", "MCP_DATA_MODE": "mock", "MCP_API_TOKEN": TOKEN}
        self.assertEqual(self.request(env=env, host="localhost").status_code, 200)
        self.assertEqual(self.request(env=env, host="127.0.0.1").status_code, 200)
        self.assertEqual(self.request(env=env, host=HOST).status_code, 400)

    def test_no_implicit_local_mode(self):
        env = {"MCP_DATA_MODE": "mock", "MCP_API_TOKEN": TOKEN}
        self.assertEqual(self.request(env=env, host="localhost").status_code, 503)

    def test_partial_vercel_metadata_cannot_enable_local_mode(self):
        env = {"MCP_LOCAL_TEST": "1", "MCP_DATA_MODE": "mock", "MCP_API_TOKEN": TOKEN, "VERCEL_URL": HOST}
        self.assertEqual(self.request(env=env, host="localhost").status_code, 503)

    def test_configuration_change_after_startup_denied(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                os.environ["MCP_DATA_MODE"] = "live"
                self.assertEqual(rpc(c).status_code, 503)

    def test_no_redirect_to_other_route(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                self.assertEqual(c.post("/mcp/", follow_redirects=False).status_code, 404)
                self.assertEqual(c.get("/").status_code, 404)


    def test_all_http_methods_require_authentication(self):
        with patch.dict(os.environ, PREVIEW, clear=True):
            with TestClient(app, base_url=f"https://{HOST}") as c:
                for method in ("GET", "POST", "DELETE"):
                    with self.subTest(method=method):
                        r = c.request(method, "/mcp", headers={"Accept": HEADERS["Accept"]})
                        self.assertEqual(r.status_code, 401)
                        self.assertEqual(r.headers["cache-control"], "no-store")


class StdioCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_coordinator_mock_calls(self):
        # The original stdio coordinator is imported only for this separate
        # compatibility test, and its tools are replaced before invoking them.
        from analytics_mcp import coordinator
        from analytics_mcp import server

        self.assertTrue(callable(server.run_server))
        tools = await coordinator.list_tools()
        self.assertEqual({tool.name for tool in tools}, set(TOOL_ARGS))
        for name, arguments in TOOL_ARGS.items():
            with self.subTest(tool=name):
                fake = AsyncMock()
                fake.run_async.return_value = {"synthetic": True}
                with patch.dict(coordinator.tool_map, {name: fake}):
                    result = await coordinator.call_mcp_tool(name, arguments)
                    self.assertEqual(json.loads(result[0].text), {"synthetic": True})
                    fake.run_async.assert_awaited_once_with(
                        args=arguments, tool_context=None
                    )
