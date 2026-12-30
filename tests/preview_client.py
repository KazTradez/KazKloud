"""Browser-facing preview regressions. Real HTTP/Unix sockets; no SSH or production access."""
import concurrent.futures
import contextlib
from http.server import BaseHTTPRequestHandler
import http.client
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
import socketserver
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('preview', Path(__file__).parents[1] / 'src/preview/client.py')
preview = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preview)


class App(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_HEAD(self):
        if self.path == '/slow':
            time.sleep(3)
        self.send_response(405)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        if self.path == '/events':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()
            for n in range(3):
                self.wfile.write(f'data: {n}\n\n'.encode()); self.wfile.flush(); time.sleep(.03)
        else:
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers(); self.wfile.write(b'ok')

    def do_POST(self):
        data = self.rfile.read(int(self.headers['Content-Length']))
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class PrivateConfigTests(unittest.TestCase):
    def private_file(self, folder, name, text):
        path = folder / name
        path.write_text(text, encoding='utf-8')
        path.chmod(0o600)
        return path

    def test_private_config_is_bounded_and_requires_an_object(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = self.private_file(folder, 'config.json', '{"fixture":true}')
            self.assertEqual(preview.private_json(path), {'fixture': True})
            for body in ('[]', 'null', '"scalar"'):
                with self.subTest(body=body):
                    path.write_text(body, encoding='utf-8')
                    with self.assertRaises(ValueError):
                        preview.private_json(path)
            path.write_text(json.dumps({'padding': 'x' * 100}), encoding='utf-8')
            with patch.object(preview, 'PRIVATE_JSON_LIMIT', 32, create=True):
                with self.assertRaisesRegex(ValueError, 'too large'):
                    preview.private_json(path)

    def test_ambiguous_preview_config_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for text in ('{"fixture":1,"fixture":2}', '{"nested":{"value":1,"value":2}}',
                         '{"number":NaN}', '{"number":Infinity}', '{"number":1e999}'):
                with self.subTest(text=text):
                    path = self.private_file(folder, 'config.json', text)
                    with self.assertRaisesRegex(ValueError, 'unambiguous UTF-8 JSON') as error:
                        preview.private_json(path)
                    self.assertNotIn('fixture', str(error.exception))
            valid = self.private_file(folder, 'config.json', '{"number":1.5,"nested":{"ok":true}}')
            self.assertEqual(preview.private_json(valid), {'number': 1.5, 'nested': {'ok': True}})

    def test_configuration_changed_during_read_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.private_file(Path(directory), 'config.json', '{"old":true}')
            before = path.stat()
            fields = ('st_dev', 'st_ino', 'st_size', 'st_mode', 'st_uid', 'st_mtime_ns', 'st_ctime_ns')
            changed = SimpleNamespace(**{key: getattr(before, key) for key in fields})
            changed.st_mtime_ns += 1
            with patch.object(preview.os, 'fstat', side_effect=[before, changed]):
                with self.assertRaisesRegex(ValueError, 'changed during reading'):
                    preview.private_json(path)

    def test_save_refuses_nonfinite_numbers_and_preserves_existing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = self.private_file(folder, 'config.json', '{"old":true}')
            for number in (float('nan'), float('inf'), -float('inf')):
                with self.subTest(number=number):
                    with self.assertRaises(ValueError):
                        preview.save(path, {'number': number})
                    self.assertEqual(preview.private_json(path), {'old': True})
                    self.assertEqual(list(folder.iterdir()), [path])

    def test_save_refuses_keys_that_serialize_to_duplicate_names(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = self.private_file(folder, 'config.json', '{"old":true}')
            with self.assertRaisesRegex(ValueError, 'unambiguous UTF-8 JSON'):
                preview.save(path, {1: 'fixture', '1': 'other'})
            self.assertEqual(preview.private_json(path), {'old': True})
            self.assertEqual(list(folder.iterdir()), [path])

    def test_control_receipts_reject_ambiguous_or_non_utf8_json(self):
        for raw in (b'{"ready":false,"ready":true}', b'{"x":1e999}', b'{"x":NaN}',
                    '{"ok":true}'.encode('utf-16'), b'{"x":"' + bytes([255]) + b'"}', b'{"x":"\\q"}'):
            with self.subTest(raw=raw), patch.object(preview.OPENER, 'open', return_value=io.BytesIO(raw)):
                with self.assertRaisesRegex(ValueError, 'unambiguous UTF-8 JSON'):
                    preview.control('https://fixture.invalid', None, 'GET', {})
        with patch.object(preview.OPENER, 'open', return_value=io.BytesIO(b'{"ready":true}')):
            self.assertEqual(preview.control('https://fixture.invalid', None, 'GET', {}), {'ready': True})

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'Unix FIFO required')
    def test_owner_only_fifo_cannot_hang_the_configuration_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            os.mkfifo(path, 0o600)
            # Use a child with a deadline so this regression never hangs the
            # suite even when the implementation mistakenly opens the FIFO.
            code = """
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location('preview', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    module.private_json(pathlib.Path(sys.argv[2]))
except ValueError:
    sys.exit(0)
sys.exit(1)
"""
            result = subprocess.run(
                [sys.executable, '-B', '-c', code, str(Path(preview.__file__)), str(path)],
                capture_output=True, timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_private_config_still_rejects_symlinks_and_public_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = self.private_file(folder, 'config.json', '{}')
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                preview.private_json(path)
            path.chmod(0o600)
            alias = path.with_name('alias.json')
            alias.symlink_to(path)
            with self.assertRaises(OSError):
                preview.private_json(alias)

    def test_atomic_save_cannot_truncate_preexisting_pending_hardlink(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            target = self.private_file(folder, 'config.json', '{"old":true}')
            sentinel = self.private_file(folder, 'independent.json', '{"keep":true}')
            pending = target.with_suffix('.pending')
            os.link(sentinel, pending)
            preview.save(target, {'new': True})
            self.assertEqual(preview.private_json(target), {'new': True})
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(sentinel.read_text(encoding='utf-8'), '{"keep":true}')
            self.assertEqual(pending.read_bytes(), sentinel.read_bytes())
            self.assertEqual(sorted(p.name for p in folder.iterdir()),
                             ['config.json', 'config.pending', 'independent.json'])

    def test_failed_serialisation_leaves_previous_config_and_no_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            target = self.private_file(folder, 'config.json', '{"old":true}')
            with self.assertRaises(TypeError):
                preview.save(target, {'nonserializable': {1, 2}})
            self.assertEqual(preview.private_json(target), {'old': True})
            self.assertEqual(list(folder.iterdir()), [target])
            with patch.object(preview, 'PRIVATE_JSON_LIMIT', 32):
                with self.assertRaisesRegex(ValueError, 'too large'):
                    preview.save(target, {'padding': 'x' * 100})
            self.assertEqual(preview.private_json(target), {'old': True})
            self.assertEqual(list(folder.iterdir()), [target])


class UnicodeReceiptTests(unittest.TestCase):
    def test_unpaired_surrogates_refused_without_input_echo(self):
        for raw in (br'{"fixture":"\ud800"}', br'{"fixture":"\udfff"}',
                    br'{"nested":[{"\udc00":"fixture"}]}',
                    br'{"nested":["\ud800x"]}', br'["\udfff"]'):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, 'unambiguous UTF-8 JSON') as error:
                    preview.strict_json(raw)
                self.assertNotIn('fixture', str(error.exception))

    def test_valid_multilingual_and_paired_escape_preserved(self):
        raw = br'{"\u03b1":["\ud83c\udf1f","caf\u00e9","\\ud800"]}'
        self.assertEqual(preview.strict_json(raw), {'α': ['🌟', 'café', r'\ud800']})

    def test_control_receipt_rejected_before_use(self):
        with patch.object(preview.OPENER, 'open', return_value=io.BytesIO(br'{"ready":"\ud800"}')):
            with self.assertRaisesRegex(ValueError, 'unambiguous UTF-8 JSON'):
                preview.control('https://fixture.invalid', None, 'GET', {})

    def test_save_refuses_invalid_unicode_before_opening_destination(self):
        with patch.object(preview.tempfile, 'mkstemp') as opened:
            with self.assertRaisesRegex(ValueError, 'unambiguous UTF-8 JSON'):
                preview.save(Path('/nonexistent-fixture/config.json'), {'fixture': '\ud800'})
            opened.assert_not_called()


class DiscoveryTests(unittest.TestCase):
    def test_offline_fallback_is_scoped_to_the_same_discovery_context(self):
        config = {'connectionFile': '/nonexistent-fixture/connection'}
        entry = {'origin': 'https://preview.invalid', 'token': 'example', 'thread': 'first'}
        first = '00000000-0000-0000-0000-000000000001'
        second = '00000000-0000-0000-0000-000000000002'
        for change in ['same', 'account', 'token', 'service', 'logout', 'untrusted-service']:
            with self.subTest(change=change):
                connection = {'account': {'id': first}, 'sandboxToken': 'test'}
                cfg = dict(config)
                cache = {'at': 0, 'checked': 0, 'key': None, 'list': [], 'lock': threading.Lock()}
                with (patch.object(preview, 'private_json', return_value=connection),
                      patch.object(preview, 'AWAKE', cache),
                      patch.object(preview, 'control', side_effect=[{'sandboxes': [entry]}, OSError('offline')]),
                      patch.object(preview.time, 'monotonic', side_effect=[100, 200, 200])):
                    self.assertEqual([c.thread for c in preview.cores(cfg)], ['first'])
                    if change == 'account':
                        connection['account']['id'] = second
                    elif change == 'token':
                        connection['sandboxToken'] = 'rotated'
                    elif change == 'service':
                        cfg['website'] = connection['websiteUrl'] = 'https://fixture.invalid'
                    elif change == 'logout':
                        connection.pop('sandboxToken')
                    elif change == 'untrusted-service':
                        connection['websiteUrl'] = 'https://fixture.invalid'
                    self.assertEqual([c.thread for c in preview.cores(cfg)], ['first'] if change == 'same' else [])
                    if change != 'same':
                        self.assertFalse(cache['list'])


class HelperOwnershipTests(unittest.TestCase):
    def test_second_helper_does_not_read_ports_or_start_jobs(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / 'ports.json').write_text('{}')
            with ((folder / 'lock').open('a') as owner,
                  patch.object(preview, 'private_json') as read,
                  patch.object(preview.signal, 'signal') as signal,
                  patch.object(preview, 'MacJobs') as jobs,
                  patch.object(preview.threading, 'Thread') as worker):
                preview.fcntl.flock(owner, preview.fcntl.LOCK_EX | preview.fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    preview.run(folder)
                worker.assert_not_called()
                jobs.assert_not_called()
                signal.assert_not_called()
                read.assert_not_called()

    def test_worker_starts_only_while_owning_the_lock(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            def confirm_owner():
                with (folder / 'lock').open('a') as probe:
                    with self.assertRaises(BlockingIOError):
                        preview.fcntl.flock(probe, preview.fcntl.LOCK_EX | preview.fcntl.LOCK_NB)
            with (patch.object(preview, 'private_json', side_effect=KeyboardInterrupt),
                  patch.object(preview.signal, 'signal'),
                  patch.object(preview, 'MacJobs') as jobs,
                  patch.object(preview.threading, 'Thread') as worker):
                worker.return_value.start.side_effect = confirm_owner
                preview.run(folder)
                jobs.assert_called_once_with(folder)
                worker.assert_called_once_with(target=jobs.return_value.serve, daemon=True)
                worker.return_value.start.assert_called_once_with()
            # A clean stop must leave the file lock available for the replacement.
            with (folder / 'lock').open('a') as replacement:
                preview.fcntl.flock(replacement, preview.fcntl.LOCK_EX | preview.fcntl.LOCK_NB)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='cr-preview-', dir='/tmp')
        self.addCleanup(self.directory.cleanup)
        sock = Path(self.directory.name) / 'upstream.sock'
        self.upstream = UnixServer(str(sock), App)
        self.tunnel = SimpleNamespace(socket_path=sock, generation='test-generation', closed=False,
            process=SimpleNamespace(poll=lambda: None), connections=set(), connections_lock=threading.Lock())
        self.server = preview.Server(('127.0.0.1', 0), preview.Proxy)
        self.server.authority = f'p3000-test.localhost:{self.server.server_port}'
        self.server.tunnel = self.tunnel
        self.tunnel.server = self.server
        for server in [self.upstream, self.server]:
            threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def request(self, method='GET', path='/', headers=None, body=None):
        with contextlib.closing(http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)) as connection:
            connection.request(method, path, body=body, headers={'Host': self.server.authority, **(headers or {})})
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()

    def test_browser_path_streaming_upload_and_readiness(self):
        self.assertTrue(preview.Tunnel.healthy(self.tunnel))  # HEAD 405 still proves transport works.
        self.assertEqual(self.request()[2], b'ok')
        self.assertEqual(self.request('GET', '/events')[2], b'data: 0\n\ndata: 1\n\ndata: 2\n\n')
        body = b'x' * 131072
        self.assertEqual(self.request('POST', '/', body=body)[2], body)
        self.assertIn(('Content-Security-Policy', "frame-ancestors 'self'"), self.request()[1])

    def test_host_origin_and_websocket_requests_are_private(self):
        for headers in [
            {'Host': 'attacker.example'}, {'Origin': 'https://attacker.example'},
            {'Upgrade': 'websocket'},
            {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'iframe'},
        ]:
            self.assertEqual(self.request(headers=headers)[0], 403)
        self.assertEqual(self.request(headers={'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document'})[0], 200)
        self.assertEqual(self.request('POST', '/', headers={'Transfer-Encoding': 'chunked'})[0], 411)

    def test_healthy_upstream_does_not_hide_broken_local_proxy(self):
        with contextlib.closing(preview.Upstream(self.tunnel.socket_path)) as connection:
            connection.request('HEAD', '/')
            self.assertEqual(connection.getresponse().status, 405)
        self.server.RequestHandlerClass = App
        self.assertFalse(preview.Tunnel.healthy(self.tunnel))

    def test_slow_http_does_not_block_other_browser_requests(self):
        with concurrent.futures.ThreadPoolExecutor() as pool:
            slow = pool.submit(self.request, 'HEAD', '/slow')
            started = time.monotonic()
            self.assertEqual(self.request()[2], b'ok')
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(slow.result()[0], 405)


if __name__ == '__main__':
    unittest.main()
