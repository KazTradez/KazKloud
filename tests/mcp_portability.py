#!/usr/bin/env python3
"""Pure MCP settings projection fixtures. Never reads real configurations or calls a server."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/sync"))
from files import Tree, portable_mcp


class McpPortabilityTests(unittest.TestCase):
    PRIVATE_URLS = (
        "https://demo:abc@fixture.invalid/mcp",
        "https://demo@fixture.invalid/mcp",
        "https://@fixture.invalid/mcp",
        "https://demo%40fixture.invalid/mcp",
        "https://fixture.invalid/mcp#abc",
        "https://fixture.invalid/mcp?ref=abc",
        "https:///mcp",
        "https://fixture.invalid:99999/mcp",
        "https://fixture.invalid:abc/mcp",
        "https://[fixture.invalid/mcp",
        "https://fixture.invalid\n/mcp",
        "https://fixture.invalid\\demo/mcp",
        "http://fixture.invalid/mcp",
        "ftp://demo:abc@fixture.invalid/mcp",
        "https://fixture.invalid/https://demo:abc@other.invalid/mcp",
        "https://fixture.invalid/ftp://demo:abc@other.invalid/mcp",
        "https://fixture.invalid:/mcp",
        "https://fixture.invalid:0/mcp",
        "https://[2001:db8::1]suffix/mcp",
        "https://[2001:db8::1]:/mcp",

    )

    def test_private_or_malformed_remote_urls_stay_local(self):
        for url in self.PRIVATE_URLS:
            with self.subTest(url=url):
                self.assertFalse(portable_mcp("demo", {"url": url}))

    def test_private_url_arguments_stay_local(self):
        for url in self.PRIVATE_URLS:
            for arg in (url, "--url=" + url):
                with self.subTest(arg=arg):
                    self.assertFalse(portable_mcp("demo", {"command": "node", "args": ["bridge", arg]}))

    def test_valid_remote_and_command_servers_remain_portable(self):
        for server in (
            {"url": "https://fixture.invalid/mcp"},
            {"url": "https://fixture.invalid:443/mcp", "enabled": True},
            {"url": "https://[2001:db8::1]:443/mcp"},
            {"command": "node", "args": ["bridge", "--url=https://fixture.invalid/mcp"]},
            {"command": "node", "args": ["bridge"]},
        ):
            with self.subTest(server=server):
                self.assertTrue(portable_mcp("demo", server))

    def test_json_projection_excludes_bad_servers_without_hiding_safe_ones(self):
        server = {"url": self.PRIVATE_URLS[0]}
        safe = {"url": "https://fixture.invalid/mcp"}
        tree = Tree("/unused-fixture", "mcp-json", "settings.json")
        data = {"mcpServers": {"private": server, "public": safe,
                              "arg": {"command": "node", "args": [self.PRIVATE_URLS[4]]}}}
        projected = json.loads(tree.projected(json.dumps(data).encode()))
        self.assertEqual(projected, {"mcpServers": {"public": safe}})
        with self.assertRaisesRegex(ValueError, "unsupported MCP server"):
            tree.merged(json.dumps({"mcpServers": {"private": server}}).encode(), b'{}')

    def test_snapshot_contains_projected_bytes_not_local_credentials(self):
        safe = {"url": "https://fixture.invalid/mcp"}
        for kind, filename, key in (("mcp-json", "settings.json", "mcpServers"),
                                    ("mcp-toml", "settings.toml", "mcp_servers")):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                directory = Path(folder).resolve()
                source = directory / filename
                if kind == "mcp-json":
                    original = json.dumps({key: {"private": {"url": self.PRIVATE_URLS[0]}, "public": safe}}).encode()
                else:
                    original = ("[mcp_servers.private]\nurl = " + json.dumps(self.PRIVATE_URLS[0]) +
                                "\n[mcp_servers.public]\nurl = " + json.dumps(safe["url"]) + "\n").encode()
                source.write_bytes(original)
                with Tree(directory, kind, filename).snapshot(filename) as (entry, payload):
                    uploaded = payload.read()
                    self.assertEqual(json.loads(uploaded), {key: {"public": safe}})
                    self.assertEqual(entry["size"], len(uploaded))
                    self.assertNotIn(self.PRIVATE_URLS[0].encode(), uploaded)
                self.assertEqual(source.read_bytes(), original)

    def test_toml_projection_and_incoming_merge_enforce_same_boundary(self):
        safe = {"url": "https://fixture.invalid/mcp"}
        tree = Tree("/unused-fixture", "mcp-toml", "settings.toml")
        original = ("[mcp_servers.private]\nurl = " + json.dumps(self.PRIVATE_URLS[0]) +
                    "\n[mcp_servers.public]\nurl = " + json.dumps(safe["url"]) + "\n").encode()
        self.assertEqual(json.loads(tree.projected(original)), {"mcp_servers": {"public": safe}})
        with self.assertRaisesRegex(ValueError, "unsupported MCP server"):
            tree.merged(json.dumps({"mcp_servers": {"private": {"url": self.PRIVATE_URLS[0]}}}).encode(), original)
        # Local-only config survives merging an allowed remote endpoint.
        merged = tree.merged(json.dumps({"mcp_servers": {"public": {"url": "https://fixture.invalid/new"}}}).encode(), original)
        self.assertIn(self.PRIVATE_URLS[0].encode(), merged)
        self.assertIn(b'https://fixture.invalid/new', merged)


if __name__ == "__main__":
    unittest.main()
