#!/usr/bin/env python3
"""Synthetic private helper installation only; no helper is started."""
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/sync"))
import client


class SyncHelperInstall(unittest.TestCase):
    def configure_fixture(self, root, folder):
        connection = root / "fixture.json"
        connection.write_text('{"url":"https://fixture.invalid"}')
        connection.chmod(0o600)
        with patch.object(client, "discover", return_value=[]), \
             patch.object(client, "launch", side_effect=AssertionError("not allowed to start helper")):
            result = client.configure(folder, connection, activate=False, copy_logins=False)
        self.assertEqual(result, {"enabled": True, "roots": []})

    def test_predictable_legacy_stage_links_are_neither_written_nor_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "helper"; folder.mkdir(mode=0o700)
            first = root / "first.txt"; first.write_bytes(b"ordinary first")
            second = root / "second.txt"; second.write_bytes(b"ordinary second")
            old_symlink = folder / ".sync-client.py"; old_symlink.symlink_to(first)
            old_hardlink = folder / ".sync-files.py"; os.link(second, old_hardlink)
            self.configure_fixture(root, folder)
            self.assertEqual(first.read_bytes(), b"ordinary first")
            self.assertEqual(second.read_bytes(), b"ordinary second")
            self.assertTrue(old_symlink.is_symlink())
            self.assertEqual(old_hardlink.stat().st_ino, second.stat().st_ino)
            for name in ("client.py", "files.py"):
                target = folder / name
                self.assertTrue(target.is_file())
                self.assertFalse(target.is_symlink())
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertEqual(target.read_bytes(), (Path(client.__file__).parent / name).read_bytes())

    def test_target_symlink_to_packaged_source_becomes_independent_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "helper"; folder.mkdir(mode=0o700)
            source = Path(client.__file__)
            target = folder / "client.py"; target.symlink_to(source)
            before = source.read_bytes()
            self.configure_fixture(root, folder)
            self.assertFalse(target.is_symlink())
            self.assertEqual(target.read_bytes(), before)
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_failed_replace_preserves_previous_helper_and_private_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.py"; source.write_bytes(b"new ordinary helper")
            target = root / "target.py"; target.write_bytes(b"old ordinary helper")
            with patch.object(client.os, "replace", side_effect=OSError("fixture failed replacement")):
                with self.assertRaises(OSError):
                    client.copy_sync_helper(source, target)
            self.assertEqual(target.read_bytes(), b"old ordinary helper")
            [stage] = root.glob(".sync-helper-*")
            self.assertEqual(stage.read_bytes(), b"new ordinary helper")
            self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o600)

    def test_replaced_stage_is_not_installed_or_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.py"; source.write_bytes(b"new ordinary helper")
            target = root / "target.py"; target.write_bytes(b"old ordinary helper")
            actual_stat = os.stat
            replacement_name = None
            def substitute(path, *args, **kwargs):
                nonlocal replacement_name
                if isinstance(path, str) and path.startswith(".sync-helper-") and replacement_name is None:
                    parent = kwargs["dir_fd"]
                    replacement_name = path
                    os.rename(path, "displaced-fixture", src_dir_fd=parent, dst_dir_fd=parent)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                    with os.fdopen(fd, "wb") as f:
                        f.write(b"independent fixture")
                return actual_stat(path, *args, **kwargs)
            with patch.object(client.os, "stat", side_effect=substitute):
                with self.assertRaisesRegex(ValueError, "staged helper changed"):
                    client.copy_sync_helper(source, target)
            self.assertIsNotNone(replacement_name)
            self.assertEqual(target.read_bytes(), b"old ordinary helper")
            self.assertEqual((root / replacement_name).read_bytes(), b"independent fixture")
            self.assertEqual((root / "displaced-fixture").read_bytes(), b"new ordinary helper")

    def test_source_leaf_and_size_guards_never_start_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.py"; source.write_bytes(b"ordinary helper")
            target = root / "target.py"
            link = root / "link.py"; link.symlink_to(source)
            fifo = root / "pipe.py"; os.mkfifo(fifo, 0o600)
            with self.assertRaises(OSError):
                client.copy_sync_helper(link, target)
            with self.assertRaisesRegex(ValueError, "regular"):
                client.copy_sync_helper(fifo, target)
            with patch.object(client, "MAX_SYNC_HELPER_BYTES", 2, create=True):
                with self.assertRaisesRegex(ValueError, "too large"):
                    client.copy_sync_helper(source, target)
            self.assertFalse(target.exists())
            self.assertEqual(list(root.glob(".sync-helper-*")), [])

    def test_same_ordinary_source_and_target_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "source.py"; path.write_bytes(b"ordinary helper")
            before = path.stat()
            client.copy_sync_helper(path, path)
            self.assertEqual(path.read_bytes(), b"ordinary helper")
            after = path.stat()
            self.assertEqual((after.st_ino, after.st_mode, after.st_mtime_ns),
                             (before.st_ino, before.st_mode, before.st_mtime_ns))


if __name__ == "__main__":
    unittest.main()
