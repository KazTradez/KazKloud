#!/usr/bin/env python3
"""Synthetic sync upload receipt checks: no sockets, real accounts, or agent startup."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/sync"))
import client
from files import Tree


class TransportAddressTests(unittest.TestCase):
    """Exercise only construction of an unopened HTTP client."""
    def test_explicit_transport_and_authority_fail_before_building_opener(self):
        bad = (
            None, 17, "", "https:", "https:///core", "https://",
            " https://fixture.invalid/core", "https://fixture.invalid/core\n",
            "https://fixture.invalid\\core", "https://@fixture.invalid/core",
            "https://fixture.invalid:bad/core", "https://fixture.invalid:0/core",
            "https://fixture.invalid:/core", "https://fixture.invalid?",
            "https://fixture.invalid#", "https://%66ixture.invalid/core",
            "http://fixture.invalid/core", "http://127.1:8123/core",
            "http://localhost.fixture.invalid:8123/core",
            "http://[::1]fixture.invalid:8123/core",
            "https://[::1]fixture.invalid:8443/core",
            "https://[::1]:/core",
        )
        for url in bad:
            with self.subTest(url=url), patch.object(client.ssl, "create_default_context") as context, \
                 patch.object(client.urllib.request, "build_opener") as opener:
                with self.assertRaisesRegex(ValueError, "use an HTTPS core address"):
                    client.Remote({"url": url,"token":"synthetic-token"}, "fixture-device")
                context.assert_not_called()
                opener.assert_not_called()

    def test_valid_https_and_existing_explicit_loopback_preserve_base_and_headers(self):
        for url in (
            "https://fixture.invalid/core/", "HTTPS://fixture.invalid/core",
            "https://fixture.invalid:8443/core%20path", "https://[::1]:8123/core",
            "http://127.0.0.1:8123/core", "http://localhost/core",
            "http://[::1]:8123/core", "https://Fixture.invalid:08443/core",
        ):
            with self.subTest(url=url), patch.object(client.ssl, "create_default_context"), \
                 patch.object(client.urllib.request, "build_opener") as opener:
                remote = client.Remote({"url": url,"token":"synthetic-token","gateToken":"fixture-gate"}, "fixture-device")
                self.assertEqual(remote.url, url.rstrip("/"))
                self.assertEqual(remote.headers["Authorization"], "Bearer synthetic-token")
                self.assertEqual(remote.headers["Cookie"], "_port_auth=fixture-gate")
                opener.assert_called_once()
                self.assertIsInstance(opener.call_args.args[0], client.NoRedirect)
                opener.return_value.open.assert_not_called()


class UploadAcknowledgmentTests(unittest.TestCase):
    def remote(self, response):
        remote = client.Remote.__new__(client.Remote)
        remote.device = "fixture"
        remote.request = Mock(return_value=response)
        return remote

    def test_write_requires_literal_positive_ack(self):
        for value in ({}, {"ok": False}, {"ok": "true"}, {"ok": 1}, [], None):
            with self.subTest(value=value):
                remote = self.remote(io.BytesIO(json.dumps(value).encode()))
                with self.assertRaisesRegex(ValueError, "did not acknowledge"):
                    remote.upload("skills", "fixture", "old", None, None)
        remote = self.remote(io.BytesIO(b'{"ok":true}'))
        self.assertEqual(remote.upload("skills", "fixture", None, None, None), {"ok": True})

    def test_contradictory_json_cannot_acknowledge_a_sync_write(self):
        for raw in (
            b'{"ok":false,"ok":true}',
            b'{"ok":true,"detail":{"fixture-private":false,"fixture-private":true}}',
            b'{"ok":true,"detail":NaN}',
            b'{"ok":true,"detail":1e999}',
            '{"ok":true}'.encode("utf-16"),
        ):
            with self.subTest(raw=raw):
                remote = self.remote(io.BytesIO(raw))
                with self.assertRaisesRegex(ValueError, "core JSON response") as error:
                    remote.upload("skills", "fixture", None, None, None)
                self.assertNotIn("fixture-private", str(error.exception))
                self.assertTrue(remote.request.return_value.closed)

    def test_upload_read_is_bounded_before_json_decode(self):
        limit = 32
        self_test = self
        class Oversized(io.BytesIO):
            def read(self, count=-1):
                self_test.assertEqual(count, limit + 1)
                return super().read(count)
        remote = self.remote(Oversized(b"X" * 100))
        with patch.object(client, "JSON_RESPONSE_LIMIT", limit, create=True):
            with self.assertRaisesRegex(ValueError, "response exceeds"):
                remote.upload("skills", "fixture", None, None, None)
        self.assertTrue(remote.request.return_value.closed)

    def test_cycle_keeps_baseline_when_write_receipt_is_uncertain(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            local = root / "local"; local.mkdir()
            state = root / "state"; state.mkdir()
            source = local / "note.txt"; source.write_text("synthetic initial")
            config = {"device": "fixture", "roots": [{"id": "skills-fixture",
                       "tree": {"root": str(local), "kind": "skills"}}]}
            remote = client.Remote.__new__(client.Remote)
            remote.device = "fixture"
            remote.json = Mock(return_value={})
            remote.scan = Mock(return_value={"files": {}, "skipped": []})
            remote.request = Mock(side_effect=lambda *_args, **_kwargs: io.BytesIO(b'{"ok":true}'))
            with patch.object(client, "Remote", return_value=remote), \
                 patch.object(client, "import_codex"), patch.object(client, "import_pi"):
                first = client.cycle(config, {}, state)
                self.assertEqual(first["state"], "synced")
                baseline = (state / "skills-fixture.json").read_bytes()
                remote.scan.return_value = Tree(local).scan()
                source.write_text("synthetic next version")
                remote.request.side_effect = lambda *_args, **_kwargs: io.BytesIO(b'{"ok":false}')
                failed = client.cycle(config, {}, state)
                self.assertEqual(failed["state"], "offline")
                self.assertEqual((state / "skills-fixture.json").read_bytes(), baseline)
                self.assertEqual(source.read_text(), "synthetic next version")
                remote.request.side_effect = lambda *_args, **_kwargs: io.BytesIO(b'{"ok":true}')
                result = client.cycle(config, {}, state)
                self.assertEqual(result["state"], "synced")
                self.assertEqual(json.loads((state / "skills-fixture.json").read_bytes())["base"]["note.txt"],
                                 Tree(local).tag("note.txt"))
                self.assertEqual(source.read_text(), "synthetic next version")


class BaselineIsolationTests(unittest.TestCase):
    def test_bad_baseline_is_preserved_and_unrelated_root_still_syncs(self):
        # A malformed, insecure or dangling baseline is not first-run state.
        # All receipts and writes are synthetic; no transport or logins.
        cases = (
            ("invalid-json", b'{', 0o600),
            ("missing-base", b'{"cache":{}}', 0o600),
            ("wrong-base-type", b'{"base":[]}', 0o600),
            ("wrong-cache-type", b'{"base":{},"cache":[]}', 0o600),
            ("wrong-cache-entry", b'{"base":{},"cache":{"note.txt":1}}', 0o600),
            ("wrong-base-tag", b'{"base":{"note.txt":"invalid"}}', 0o600),
            ("incomplete-cache-entry", b'{"base":{},"cache":{"note.txt":{}}}', 0o600),
            ("wrong-cache-kind", json.dumps({"base": {}, "cache": {"note.txt": {"tag": "a" * 64, "kind": []}}}).encode(), 0o600),
            ("insecure-mode", b'{"base":{}}', 0o644),
            ("dangling-link", None, None),
        )
        for name, raw, mode in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                state = root / "state"; state.mkdir()
                bad = root / "bad"; bad.mkdir()
                good = root / "good"; good.mkdir()
                (bad / "note.txt").write_text("synthetic bad root")
                (good / "note.txt").write_text("synthetic healthy root")
                baseline = state / "skills-bad.json"
                if raw is None:
                    baseline.symlink_to(state / "absent")
                else:
                    baseline.write_bytes(raw)
                    baseline.chmod(mode)
                config = {"device": "fixture", "roots": [
                    {"id": "skills-bad", "tree": {"root": str(bad), "kind": "skills"}},
                    {"id": "skills-good", "tree": {"root": str(good), "kind": "skills"}},
                ]}
                remote = Mock()
                remote.json.return_value = {}
                remote.scan.return_value = {"files": {}, "skipped": []}
                remote.upload.return_value = {"ok": True}
                with patch.object(client, "Remote", return_value=remote), \
                     patch.object(client, "import_codex"), patch.object(client, "import_pi"):
                    result = client.cycle(config, {}, state)
                self.assertEqual(result["state"], "offline")
                self.assertEqual(result["roots"]["skills-bad"]["state"], "offline")
                self.assertEqual(result["roots"]["skills-good"]["state"], "synced")
                remote.scan.assert_called_once_with("skills-good")
                remote.upload.assert_called_once()
                self.assertEqual(remote.upload.call_args.args[:2], ("skills-good", "note.txt"))
                self.assertEqual(remote.json.call_args.args[1]["states"],
                                 {"skills-bad": "offline", "skills-good": "synced"})
                if raw is None:
                    self.assertTrue(baseline.is_symlink())
                    self.assertFalse((state / "absent").exists())
                else:
                    self.assertEqual(baseline.read_bytes(), raw)
                    self.assertEqual(baseline.stat().st_mode & 0o777, mode)
                self.assertEqual((bad / "note.txt").read_text(), "synthetic bad root")
                self.assertEqual(json.loads((state / "skills-good.json").read_bytes())["base"]["note.txt"],
                                 Tree(good).tag("note.txt"))


if __name__ == "__main__":
    unittest.main()
