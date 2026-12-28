#!/usr/bin/env python3
"""Private sync metadata boundary tests; synthetic files only, no sync or accounts."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/sync'))
import client


class PrivateSyncJson(unittest.TestCase):
    def private_file(self, directory, raw):
        path = Path(directory) / 'metadata.json'
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    def test_object_and_exact_bound_are_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            raw = b'{"base":{},"cache":{},"conflicts":[]}'
            path = self.private_file(d, raw)
            with patch.object(client, 'PRIVATE_JSON_LIMIT', len(raw), create=True):
                self.assertEqual(client.private_json(path), json.loads(raw))

    def test_nonobject_invalid_utf8_and_malformed_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            for raw in (b'null', b'[]', b'"fixture"', b'42', b'{"v":"\xff"}', b'{'):
                with self.subTest(raw=raw):
                    path = self.private_file(d, raw)
                    with self.assertRaises(ValueError):
                        client.private_json(path)

    def test_ambiguous_or_nonfinite_json_is_not_a_configuration(self):
        with tempfile.TemporaryDirectory() as d:
            for raw in (
                b'{"fixture-private":false,"fixture-private":true}',
                b'{"base":{"same":1,"same":2}}',
                b'{"number":NaN}', b'{"number":Infinity}', b'{"number":-Infinity}',
                b'{"number":1e999}',
            ):
                with self.subTest(raw=raw):
                    path = self.private_file(d, raw)
                    with self.assertRaisesRegex(ValueError, "valid UTF-8 JSON") as error:
                        client.private_json(path)
                    self.assertNotIn("fixture-private", str(error.exception))
            raw = b'{"one":1,"fraction":1.25,"nested":{"ok":true}}'
            self.assertEqual(client.private_json(self.private_file(d, raw)), json.loads(raw))

    def test_private_permissions_and_symlink_refused_without_reading_target(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.private_file(d, b'{}')
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                client.private_json(path)
            path.chmod(0o600)
            link = path.with_name('link.json')
            link.symlink_to(path)
            with self.assertRaises(OSError):
                client.private_json(link)

    def test_wrong_owner_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.private_file(d, b'{}')
            info = path.stat()
            other = SimpleNamespace(**{name: getattr(info, name) for name in (
                'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_dev', 'st_ino')},
                st_uid=os.getuid() + 1)
            with patch.object(client.os, 'fstat', return_value=other):
                with self.assertRaises(ValueError):
                    client.private_json(path)

    def test_oversized_metadata_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.private_file(d, json.dumps({'fixture': 'x' * 50}).encode())
            with patch.object(client, 'PRIVATE_JSON_LIMIT', 32, create=True):
                with self.assertRaisesRegex(ValueError, 'too large'):
                    client.private_json(path)

    def test_fifo_refuses_instead_of_waiting(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'metadata.json'
            os.mkfifo(path, 0o600)
            code = """
import sys
sys.path.insert(0, sys.argv[1])
import client
try:
    client.private_json(sys.argv[2])
except ValueError:
    sys.exit(0)
sys.exit(1)
"""
            result = subprocess.run([sys.executable, '-B', '-c', code, str(Path(client.__file__).parent), str(path)],
                                    capture_output=True, timeout=2)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_changed_descriptor_metadata_is_not_parsed(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.private_file(d, b'{}')
            info = path.stat()
            changed = SimpleNamespace(**{name: getattr(info, name) for name in (
                'st_mode', 'st_size', 'st_ctime_ns', 'st_dev', 'st_ino', 'st_uid')},
                st_mtime_ns=info.st_mtime_ns + 1)
            with patch.object(client.os, 'fstat', side_effect=[info, changed]):
                with self.assertRaisesRegex(ValueError, 'changed'):
                    client.private_json(path)

    def test_short_read_and_growth_after_stat_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.private_file(d, b'{"fixture":true}')
            for raw, message in ((b'{}', 'changed'), (b'x' * 21, 'too large')):
                with self.subTest(message=message):
                    with patch.object(client, 'PRIVATE_JSON_LIMIT', 20, create=True), \
                         patch.object(client.os, 'fdopen', return_value=io.BytesIO(raw)):
                        with self.assertRaisesRegex(ValueError, message):
                            client.private_json(path)


if __name__ == '__main__':
    unittest.main()
