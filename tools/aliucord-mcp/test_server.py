#!/usr/bin/env python3
"""Tests for the Aliucord MCP server.

Drives the real process over stdio — no mocks, no SDK. Run with:

    python3 tools/aliucord-mcp/test_server.py
    python3 -m unittest discover -s tools/aliucord-mcp -p "test_*.py"
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server.py"
ROOT = HERE.parent.parent

sys.path.insert(0, str(HERE))
import server as impl  # noqa: E402  (import after sys.path tweak)


class StdioClient:
    """Minimal newline-delimited JSON-RPC client for the server subprocess."""

    def __init__(self, timeout: float = 20.0) -> None:
        env = dict(os.environ, ALIUCORD_ROOT=str(ROOT), ALIUCORD_MCP_LOG="error")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self.timeout = timeout
        self._next_id = 0

    def send_raw(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def send(self, payload: dict | list) -> None:
        self.send_raw(json.dumps(payload))

    def read(self) -> dict | list:
        assert self.proc.stdout is not None
        ready, _, _ = select.select([self.proc.stdout], [], [], self.timeout)
        if not ready:
            raise AssertionError("timed out waiting for a response from the server")
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(f"server closed stdout; stderr={self.stderr_tail()}")
        return json.loads(line)

    def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        response = self.read()
        assert isinstance(response, dict)
        assert response.get("id") == self._next_id, response
        return response

    def notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        response = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        self.assert_rpc_ok(response)
        result = response["result"]
        assert isinstance(result.get("content"), list) and result["content"], result
        assert result["content"][0]["type"] == "text"
        return result

    def assert_rpc_ok(self, response: dict) -> None:
        if "error" in response:
            raise AssertionError(f"unexpected RPC error: {response['error']}")

    def stderr_tail(self) -> str:
        if self.proc.stderr is None:
            return ""
        try:
            _, _, _ = select.select([self.proc.stderr], [], [], 0.2)
            return self.proc.stderr.read() or ""
        except Exception:  # noqa: BLE001
            return ""

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class ServerTestCase(unittest.TestCase):
    client: StdioClient

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = StdioClient()
        init = cls.client.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": {"name": "unittest", "version": "0"},
            },
        )
        cls.assert_ok_static(init)
        cls.client.notify("notifications/initialized")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()

    @staticmethod
    def assert_ok_static(response: dict) -> None:
        if "error" in response:
            raise AssertionError(f"unexpected RPC error: {response['error']}")


class TestLifecycle(ServerTestCase):
    def test_initialize_shape(self) -> None:
        # Re-initialising is allowed; the response must still be well formed.
        response = self.client.request(
            "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}
        )
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "aliucord-mcp")
        for capability in ("tools", "resources", "prompts"):
            self.assertIn(capability, result["capabilities"])
        self.assertIn("repo_overview", result["instructions"])

    def test_unknown_protocol_falls_back_to_newest(self) -> None:
        response = self.client.request(
            "initialize", {"protocolVersion": "1999-01-01", "capabilities": {}}
        )
        self.assertEqual(response["result"]["protocolVersion"], impl.DEFAULT_PROTOCOL)

    def test_ping(self) -> None:
        self.assertEqual(self.client.request("ping")["result"], {})

    def test_notifications_are_not_answered(self) -> None:
        self.client.notify("notifications/cancelled", {"requestId": 999, "reason": "test"})
        # The next line on stdout must belong to the following request, not the notification.
        response = self.client.request("ping")
        self.assertEqual(response["id"], self.client._next_id)
        self.assertIn("result", response)

    def test_unknown_method(self) -> None:
        response = self.client.request("does/not/exist")
        self.assertEqual(response["error"]["code"], -32601)

    def test_parse_error(self) -> None:
        self.client.send_raw("{not json")
        error = self.client.read()
        self.assertEqual(error["error"]["code"], -32700)

    def test_batch(self) -> None:
        id_a, id_b = 9001, 9002
        self.client.send(
            [
                {"jsonrpc": "2.0", "id": id_a, "method": "ping"},
                {"jsonrpc": "2.0", "id": id_b, "method": "tools/list"},
            ]
        )
        first, second = self.client.read(), self.client.read()
        self.assertEqual({first["id"], second["id"]}, {id_a, id_b})


class TestToolDiscovery(ServerTestCase):
    def test_tools_list_matches_implementation(self) -> None:
        response = self.client.request("tools/list")
        tools = response["result"]["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(len(names), len(set(names)), "tool names must be unique")
        self.assertEqual(set(names), impl.TOOL_NAMES)
        for tool in tools:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIn("properties", tool["inputSchema"])

    def test_every_tool_returns_text(self) -> None:
        cases = {
            "repo_overview": {},
            "list_files": {"path": "patches", "depth": 1},
            "read_file": {"path": "README.md", "end_line": 5},
            "search_code": {"query": "CorePlugin", "max_results": 5},
            "list_patches": {},
            "read_patch": {"target": "com.discord.api.guild.GuildFeature", "max_lines": 5},
            "find_hooks": {"symbol": "WidgetSettings", "max_results": 3},
            "api_reference": {"symbol": "PatcherAPI", "max_lines": 20},
            "list_core_plugins": {},
        }
        self.assertEqual(set(cases), set(impl.TOOL_NAMES), "cover every tool")
        for name, arguments in cases.items():
            with self.subTest(tool=name):
                result = self.client.call_tool(name, arguments)
                self.assertFalse(result["isError"], result["content"][0]["text"])
                self.assertGreater(len(result["content"][0]["text"]), 20)

    def test_unknown_tool_is_an_rpc_error(self) -> None:
        response = self.client.request("tools/call", {"name": "definitely_not_a_tool"})
        self.assertEqual(response["error"]["code"], -32602)

    def test_bad_arguments_are_tool_errors(self) -> None:
        result = self.client.call_tool("read_file", {})
        self.assertTrue(result["isError"])
        self.assertIn("missing required argument", result["content"][0]["text"])

        result = self.client.call_tool("search_code", {"query": "x", "regex": True, "max_results": -4})
        self.assertFalse(result["isError"], "max_results should be clamped, not rejected")


class TestSafety(ServerTestCase):
    def test_path_traversal_is_refused(self) -> None:
        for path in ("../etc/passwd", "../../../../etc/passwd", "/etc/passwd", "Aliucord/../../etc/passwd"):
            with self.subTest(path=path):
                result = self.client.call_tool("read_file", {"path": path})
                self.assertTrue(result["isError"], path)
                self.assertIn("outside the repository", result["content"][0]["text"])

    def test_git_directory_is_refused(self) -> None:
        result = self.client.call_tool("read_file", {"path": ".git/config"})
        self.assertTrue(result["isError"])
        self.assertIn("ignored directory", result["content"][0]["text"])

    def test_search_scope_is_also_guarded(self) -> None:
        result = self.client.call_tool("search_code", {"query": "root", "path": ".."})
        self.assertTrue(result["isError"])

    def test_binary_and_missing_paths(self) -> None:
        result = self.client.call_tool("read_file", {"path": "does/not/exist.txt"})
        self.assertTrue(result["isError"])
        self.assertIn("no such path", result["content"][0]["text"])


class TestContent(ServerTestCase):
    def test_patch_listing_covers_every_patch_on_disk(self) -> None:
        on_disk = sorted((ROOT / "patches/src").rglob("*.patch"))
        text = self.client.call_tool("list_patches", {})["content"][0]["text"]
        self.assertGreater(len(on_disk), 10)
        self.assertIn(f"{len(on_disk)} patch(es)", text)
        for path in on_disk[:5]:
            dotted = str(path.relative_to(ROOT / "patches/src").with_suffix("")).replace(os.sep, ".")
            self.assertIn(dotted, text)

    def test_read_patch_accepts_dotted_name_and_fragment(self) -> None:
        by_name = self.client.call_tool("read_patch", {"target": "com.discord.api.message.Message"})
        self.assertFalse(by_name["isError"])
        self.assertIn("@@", by_name["content"][0]["text"])

        by_fragment = self.client.call_tool("read_patch", {"target": "GuildFeature", "max_lines": 4})
        self.assertIn("GuildFeature.patch", by_fragment["content"][0]["text"])

    def test_read_patch_does_not_panic_on_unknown_target(self) -> None:
        result = self.client.call_tool("read_patch", {"target": "com.example.Nope"})
        self.assertTrue(result["isError"])
        self.assertIn("list_patches", result["content"][0]["text"])

    def test_find_hooks_reports_enclosing_function(self) -> None:
        text = self.client.call_tool("find_hooks", {"symbol": "WidgetSettings", "max_results": 5})[
            "content"
        ][0]["text"]
        self.assertIn("CoreFeatures.kt", text)
        self.assertIn(" in ", text)

    def test_search_code_respects_scope_and_case(self) -> None:
        scoped = self.client.call_tool(
            "search_code", {"query": "isRequired", "path": "Aliucord/src/main/java/com/aliucord/entities"}
        )["content"][0]["text"]
        self.assertIn("entities/CorePlugin.kt", scoped)

        entities = "Aliucord/src/main/java/com/aliucord/entities"
        case_sensitive = self.client.call_tool(
            "search_code",
            {"query": "ISREQUIRED", "case_sensitive": True, "path": entities, "max_results": 3},
        )["content"][0]["text"]
        self.assertIn("No matches", case_sensitive)

    def test_api_reference_includes_signatures_and_docs(self) -> None:
        text = self.client.call_tool("api_reference", {"symbol": "PatcherExtensions"})[
            "content"
        ][0]["text"]
        self.assertIn("PatcherAPI.before(", text)
        self.assertIn("PatcherAPI.after(", text)

    def test_core_plugin_table(self) -> None:
        text = self.client.call_tool("list_core_plugins", {})["content"][0]["text"]
        self.assertIn("CoreFixes", text)
        self.assertIn("hookCalls", text)
        hidden_only = self.client.call_tool("list_core_plugins", {"include_hidden": False})[
            "content"
        ][0]["text"]
        self.assertNotIn("CoreFixes", hidden_only)


class TestResourcesAndPrompts(ServerTestCase):
    def test_resources_list_and_read(self) -> None:
        listed = self.client.request("resources/list")["result"]["resources"]
        self.assertGreaterEqual(len(listed), 4)
        for resource in listed:
            with self.subTest(uri=resource["uri"]):
                read = self.client.request("resources/read", {"uri": resource["uri"]})
                contents = read["result"]["contents"]
                self.assertEqual(contents[0]["uri"], resource["uri"])
                self.assertTrue(contents[0]["text"].strip())

    def test_resource_template_reads_arbitrary_file(self) -> None:
        templates = self.client.request("resources/templates/list")["result"]["resourceTemplates"]
        self.assertEqual(templates[0]["uriTemplate"], "aliucord://file/{path}")
        read = self.client.request("resources/read", {"uri": "aliucord://file/patches/README.md"})
        self.assertIn("smali patches", read["result"]["contents"][0]["text"])

    def test_unknown_resource(self) -> None:
        response = self.client.request("resources/read", {"uri": "aliucord://nope"})
        self.assertEqual(response["error"]["code"], -32002)

    def test_prompts(self) -> None:
        prompts = self.client.request("prompts/list")["result"]["prompts"]
        names = {prompt["name"] for prompt in prompts}
        self.assertEqual(names, {p["name"] for p in impl.PROMPTS})
        arguments = {
            "onboard": {},
            "explain_core_plugin": {"name": "CoreFixes"},
            "trace_behavior": {"behavior": "settings"},
            "prepare_smali_patch": {"class_name": "com.discord.api.message.Message"},
        }
        for name, args in arguments.items():
            with self.subTest(prompt=name):
                response = self.client.request("prompts/get", {"name": name, "arguments": args})
                messages = response["result"]["messages"]
                self.assertEqual(messages[0]["role"], "user")
                self.assertGreater(len(messages[0]["content"]["text"]), 100)

    def test_prompt_requires_its_argument(self) -> None:
        response = self.client.request("prompts/get", {"name": "explain_core_plugin"})
        self.assertEqual(response["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main(verbosity=2)
