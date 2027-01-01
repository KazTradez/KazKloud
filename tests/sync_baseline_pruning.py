#!/usr/bin/env python3
"""Offline baseline retention across successful scans; no accounts or transport."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/sync'))
import client
from files import Tree


class BaselinePruningTests(unittest.TestCase):
    def test_prune_only_confirmed_absences_and_still_upload_recreated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            local = root / 'local'; local.mkdir()
            state = root / 'state'; state.mkdir()
            tag = 'a' * 64
            removed = {f'old/{i:04}.txt': None for i in range(4000)}
            removed['old/both-removed.txt'] = tag
            retained = {'blocked/keep.txt': tag, 'blocked/null.txt': None}
            baseline = state / 'skills-demo.json'
            client.atomic_json(baseline, {'base': {**removed, **retained}, 'cache': {}})
            cfg = {'device': 'fixture', 'roots': [
                {'id': 'skills-demo', 'tree': {'root': str(local), 'kind': 'skills'}}]}
            remote = Mock()
            remote.json.return_value = {}
            remote.scan.return_value = {'files': {}, 'skipped': ['blocked']}
            with patch.object(client, 'Remote', return_value=remote), \
                 patch.object(client, 'import_codex'), patch.object(client, 'import_pi'):
                result = client.cycle(cfg, {}, state)
                self.assertEqual(result['roots']['skills-demo']['state'], 'conflict')
                self.assertEqual(json.loads(baseline.read_bytes())['base'], retained)
                remote.upload.assert_not_called()
                remote.request.assert_not_called()
                # A later, ordinary creation still uses no prior tag.
                (local / 'old').mkdir()
                (local / 'old/0000.txt').write_text('recreated', encoding='utf-8')
                client.cycle(cfg, {}, state)
                remote.upload.assert_called_once()
                self.assertEqual(remote.upload.call_args.args[:3], ('skills-demo', 'old/0000.txt', None))
                self.assertEqual(json.loads(baseline.read_bytes())['base'],
                                 {**retained, 'old/0000.txt': Tree(local).tag('old/0000.txt')})


if __name__ == '__main__':
    unittest.main()
