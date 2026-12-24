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


if __name__ == "__main__":
    unittest.main()
