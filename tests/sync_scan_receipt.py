#!/usr/bin/env python3
"""Synthetic remote manifest validation; no local path or transport operations."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/sync'))
import client


class RemoteScanTests(unittest.TestCase):
    def exercise(self, scan, expect_state):
        entry = {'tag': 'a' * 64, 'kind': 'file', 'executable': False, 'size': 3}
        tree = Mock(kind='skills')
        tree.scan.return_value = {'files': {'note.txt': entry}, 'skipped': []}
        remote = Mock()
        remote.json.return_value = {}
        remote.scan.return_value = scan
        cfg = {'device': 'fixture', 'roots': [
            {'id': 'skills-demo', 'tree': {'root': '/synthetic', 'kind': 'skills'}}]}
        prior = {'base': {'note.txt': entry['tag']}, 'cache': {}}
        with patch.object(client, 'Remote', return_value=remote), \
             patch.object(client, 'Tree', return_value=tree), \
             patch.object(client, 'read_sync_baseline', return_value=prior), \
             patch.object(client, 'import_codex'), patch.object(client, 'import_pi'), \
             patch.object(client, 'atomic_json') as saved:
            result = client.cycle(cfg, {}, Path('/synthetic'))
            self.assertEqual(result['roots']['skills-demo']['state'], expect_state)
            remote.upload.assert_not_called()
            remote.request.assert_not_called()
            if expect_state == 'offline':
                tree.apply.assert_not_called()
                saved.assert_not_called()
                self.assertEqual(prior['base'], {'note.txt': entry['tag']})
            else:
                tree.apply.assert_called_once_with('note.txt', entry['tag'], None, None)
                saved.assert_called()

    def test_bad_entry_cannot_be_interpreted_as_deletion(self):
        for invalid in (None, {}, False, {'tag': 'a' * 64}):
            with self.subTest(invalid=invalid):
                self.exercise({'files': {'note.txt': invalid}, 'skipped': []}, 'offline')

    def test_validate_entire_manifest_before_reconciling_first_path(self):
        for receipt in (
            {'files': {'z.txt': {}}, 'skipped': []},
            {'files': {}, 'skipped': [None]},
            {'files': {}},
            {'files': [] , 'skipped': []},
        ):
            with self.subTest(receipt=receipt):
                self.exercise(receipt, 'offline')

    def test_explicit_empty_complete_scan_retains_existing_deletion_semantics(self):
        self.exercise({'files': {}, 'skipped': []}, 'synced')


if __name__ == '__main__':
    unittest.main()
