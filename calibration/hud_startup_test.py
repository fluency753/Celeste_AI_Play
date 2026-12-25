"""HUD launch routing and native single-instance lifetime, isolated from live services."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from overlay.hud_startup import (HUD_PORT_IN_USE_EXIT, PRIVATE_HUD_LAUNCH, PRIVATE_HUD_WINDOW, HudInstance,
                                 current_hud_url, find_hud_window, request_existing_hud)
from overlay.window import main, open_window


class HudStartupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run = self.root / 'runs/tag/current'
        self.run.mkdir(parents=True)
        (self.root / 'runs/latest.txt').write_text(str(self.run), encoding='utf-8')

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf-8')

    def service(self, run, redirect=None, *, managed=True, legacy=False, control_text=''):
        data = {'config': {}, 'metrics': {}, 'run': str(run) if run else None}
        if not legacy:
            data['session_management'] = managed
        visits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                visits.append(self.path)
                if self.path == '/hud' and redirect:
                    self.send_response(302)
                    self.send_header('Location', redirect)
                    self.end_headers()
                    return
                payload = data if self.path != '/api/control' else {
                    'run': data.get('run'), 'control': {'messages': [control_text]}, 'session_management': managed,
                }
                body = json.dumps(payload).encode()
                self.send_response(200 if data else 503)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_port, data, visits

    def test_manifest_port_is_only_used_after_verifying_its_actual_run(self):
        port, _, visits = self.service(self.run)
        host = self.root / 'host'
        self.write(self.run / 'run_state.json', {'controller_host': str(host)})
        self.write(host / 'launch.json', {'arguments': ['--hud-port', '47790', '--hud-p', str(port)]})
        with patch('overlay.hud_startup.DEFAULT_PORTS', ()), patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{port}/hud')
        self.assertEqual(visits, ['/hud/state', '/hud'])
        ensure.assert_not_called()

    def test_direct_cli_publishes_its_effective_port_before_full_run_state(self):
        from orchestrator.run import make_run_dir
        port, data, visits = self.service(self.run)
        with patch('orchestrator.run.REPO_ROOT', self.root):
            run = make_run_dir('direct', hud_port=port)
        data['run'] = str(run)
        self.assertFalse((run / 'run_state.json').exists())
        with patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{port}/hud')
        self.assertEqual(visits, ['/hud/state', '/hud'])
        ensure.assert_not_called()

    def test_existing_recording_config_can_locate_legacy_run(self):
        port, _, visits = self.service(self.run)
        self.write(self.root / 'configs/recording.json', {'hud': {'local_file': False}})
        self.write(self.root / 'configs/local.recording.json', {
            'hud': {'url': f'http://127.0.0.1:{port}/hud/?surface=obs'},
        })
        with patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{port}/hud')
        self.assertEqual(visits, ['/hud/state', '/hud'])
        ensure.assert_not_called()

    def test_non_http_listener_does_not_interrupt_hud_discovery(self):
        from overlay.hud_startup import loopback_status

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.wfile.write(b'NOT-HTTP 200 fake\r\n\r\n')

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        bad = server.server_port
        self.write(self.run / 'hud_endpoint.json', {'port': bad})
        good, _, visits = self.service(self.run)
        with patch('overlay.hud_startup.DEFAULT_PORTS', (good,)), patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{good}/hud')
        self.assertEqual(visits, ['/hud/state', '/hud'])
        self.assertIsNone(loopback_status(bad, '/console'))
        ensure.assert_not_called()

    def test_matching_state_does_not_authorize_redirecting_hud_page(self):
        other, _, redirected = self.service(self.root / 'other')
        wrong, _, _ = self.service(self.run, redirect=f'http://127.0.0.1:{other}/hud')
        good, _, _ = self.service(self.run)
        with patch('overlay.hud_startup.DEFAULT_PORTS', (wrong, good)), patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{good}/hud')
        self.assertEqual(redirected, [])
        ensure.assert_not_called()

    def test_selected_chat_is_preferred_over_an_old_pinned_anchor(self):
        chat = self.run / 'chats/selected'
        self.write(chat / 'run_state.json', {'engine': 'codex', 'session_id': 'fixture'})
        self.write(chat / 'summary.json', {'completed': True})
        self.write(self.run / 'hud_session.json', {'relative': 'chats/selected'})
        old, _, _ = self.service(self.run)
        selected, _, _ = self.service(chat)
        with patch('overlay.hud_startup.DEFAULT_PORTS', (old, selected)), patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{selected}/hud')
        ensure.assert_not_called()

    def test_fallback_starts_service_then_checks_identity_again(self):
        port, data, visits = self.service(self.run)
        good = dict(data)
        data.clear()
        with patch('overlay.hud_startup.DEFAULT_PORTS', (port,)), \
             patch('overlay.console.ensure_service', side_effect=lambda p: data.update(good)) as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{port}/hud')
        ensure.assert_called_once_with(port)
        self.assertEqual(visits, ['/hud/state', '/hud/state', '/hud'])

    def test_legacy_host_port_is_used_for_start_when_recording_port_shows_another_run(self):
        port, data, _ = self.service(self.run)
        good = dict(data)
        data.clear()
        other, _, visits = self.service(self.root / 'other')
        host = self.root / 'host'
        self.write(self.run / 'run_state.json', {'controller_host': str(host)})
        self.write(host / 'launch.json', {'arguments': ['--hud-port', str(port)]})
        self.write(self.root / 'configs/local.recording.json', {'hud': {'url': f'http://127.0.0.1:{other}/hud'}})
        with patch('overlay.hud_startup.DEFAULT_PORTS', ()), \
             patch('overlay.console.ensure_service', side_effect=lambda p: data.update(good)) as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{port}/hud')
        ensure.assert_called_once_with(port)
        self.assertEqual(visits, ['/hud/state'])

    def test_legacy_disabled_dynamic_or_invalid_port_leaves_cold_start_to_config(self):
        old, _, rejected = self.service(self.run)
        fallback, ready, _ = self.service(self.run)
        good = dict(ready)
        host = self.root / 'host'
        self.write(self.run / 'run_state.json', {'controller_host': str(host)})
        for arguments in (['--hud-port', str(old), '--no-hud'],
                          ['--hud-port', str(old), '--hud-p', '0'],
                          ['--hud-port', str(old), '--hud', '1'],
                          ['--hud-port', old + 0.1]):
            with self.subTest(arguments=arguments):
                ready.clear()
                self.write(host / 'launch.json', {'arguments': arguments})
                with patch('overlay.hud_startup.DEFAULT_PORTS', (fallback,)), \
                     patch('overlay.console.ensure_service', side_effect=lambda p: ready.update(good)) as ensure:
                    self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{fallback}/hud')
                ensure.assert_called_once_with(fallback)
        self.assertEqual(rejected, [])

    def test_healthy_default_service_pinned_to_another_run_is_not_silently_accepted(self):
        port, _, visits = self.service(self.root / 'other')
        with patch('overlay.hud_startup.DEFAULT_PORTS', (port,)), patch('overlay.console.ensure_service'):
            with self.assertRaisesRegex(RuntimeError, '其他运行'):
                current_hud_url(self.root)
        self.assertEqual(visits, ['/hud/state', '/hud/state'])

    def test_service_startup_failure_becomes_an_error_visible_to_the_gui_entry(self):
        port, data, _ = self.service(self.run)
        data.clear()
        with patch('overlay.hud_startup.DEFAULT_PORTS', (port,)), \
             patch('overlay.console.ensure_service', side_effect=SystemExit('service could not start')):
            with self.assertRaisesRegex(RuntimeError, 'service could not start'):
                current_hud_url(self.root)

    def test_invalid_manifest_port_and_empty_history_use_available_default(self):
        (self.root / 'runs/latest.txt').unlink()
        other, _, rejected = self.service(self.root / 'elsewhere' / 'local' / 'hud-idle')
        port, _, _ = self.service(self.root / 'local' / 'hud-idle')
        with patch('overlay.hud_startup.DEFAULT_PORTS', (other, port)), patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{port}/hud')
        self.assertEqual(rejected, ['/hud/state'])
        self.assertFalse((self.root / 'local' / 'hud-idle').exists())
        ensure.assert_not_called()
        (self.root / 'runs/latest.txt').write_text(str(self.run), encoding='utf-8')
        host = self.root / 'host'
        self.write(self.run / 'run_state.json', {'controller_host': str(host)})
        self.write(host / 'launch.json', {'arguments': ['--hud-port=-5', '--hud-port', 'broken']})
        valid, _, _ = self.service(self.run)
        with patch('overlay.hud_startup.DEFAULT_PORTS', (valid,)):
            self.assertEqual(current_hud_url(self.root), f'http://127.0.0.1:{valid}/hud')

    def test_plain_console_launch_reuses_current_run_on_its_registered_port(self):
        from overlay.console import main as console_main
        port, _, visits = self.service(self.run, legacy=True, control_text='x' * 160_000)
        self.write(self.run / 'hud_endpoint.json', {'port': port})
        wrong, _, untouched = self.service(self.root / 'elsewhere')
        with patch('overlay.console.REPO_ROOT', self.root), patch('overlay.hud_startup.DEFAULT_PORTS', (wrong,)), \
             patch('sys.argv', ['overlay.console', '--browser']), \
             patch('overlay.console.ensure_service') as ensure, patch('overlay.console.webbrowser.open') as browser:
            self.assertEqual(console_main(), 0)
        ensure.assert_not_called()
        browser.assert_called_once_with(f'http://127.0.0.1:{port}/console')
        self.assertEqual(visits, ['/hud/state', '/api/control', '/console'])
        self.assertEqual(untouched, [])

    def test_console_skips_pinned_preview_and_foreign_service(self):
        from overlay.console import default_console_port
        from overlay.server import start_in_thread
        preview = start_in_thread(0, pinned=self.run)
        self.assertIsNotNone(preview)
        self.addCleanup(preview.server_close)
        self.addCleanup(preview.shutdown)
        other, _, visits = self.service(self.root / 'elsewhere')
        legacy_preview, _, legacy_visits = self.service(self.run, managed=False, legacy=True)
        active, _, _ = self.service(self.run)
        self.write(self.run / 'hud_endpoint.json', {'port': preview.server_port})
        with patch('overlay.console.REPO_ROOT', self.root), \
             patch('overlay.hud_startup.DEFAULT_PORTS', (other, legacy_preview, active)), \
             patch('overlay.console.ensure_service') as ensure:
            self.assertEqual(default_console_port(), active)
        ensure.assert_not_called()
        self.assertEqual(visits, ['/hud/state'])
        self.assertEqual(legacy_visits, ['/hud/state', '/api/control'])

    def test_console_uses_another_port_only_after_reported_bind_conflict(self):
        from overlay.console import HudPortInUse, default_console_port
        blocked, blocked_state, _ = self.service(None)
        fallback, fallback_state, _ = self.service(None)
        blocked_state.clear()
        fallback_state.clear()

        def start(port, **_):
            if port == blocked:
                raise HudPortInUse('isolated bind conflict')
            fallback_state.update(config={}, metrics={}, run=str(self.run), session_management=True)

        with patch('overlay.console.REPO_ROOT', self.root), \
             patch('overlay.hud_startup.DEFAULT_PORTS', (blocked, fallback)), \
             patch('overlay.console.ensure_service', side_effect=start) as ensure:
            self.assertEqual(default_console_port(), fallback)
        self.assertEqual([call.args[0] for call in ensure.call_args_list], [blocked, fallback])

        fallback_state.clear()
        with patch('overlay.console.REPO_ROOT', self.root), \
             patch('overlay.hud_startup.DEFAULT_PORTS', (blocked, fallback)), \
             patch('overlay.console.ensure_service', side_effect=SystemExit('host launch failed')) as ensure:
            with self.assertRaisesRegex(SystemExit, 'host launch failed'):
                default_console_port()
        ensure.assert_called_once_with(blocked, expected_run=self.run.resolve())

    def test_dynamic_hud_port_excludes_browser_blocked_ports_before_listening(self):
        from overlay.server import HudServer
        rejected = []
        actual = socket.socket.getsockname

        def assigned(sock):
            host, port = actual(sock)
            if len(rejected) < 2:
                rejected.append(sock)
                return host, (6566, 6667)[len(rejected) - 1]
            return host, port

        with patch.object(socket.socket, 'getsockname', assigned):
            server = HudServer(('127.0.0.1', 0), BaseHTTPRequestHandler)
        with server:
            self.assertNotIn(server.server_port, (6566, 6667))
            self.assertEqual(server.socket.getsockname(), server.server_address)
            self.assertEqual(server.server_port, server.server_address[1])
            self.assertEqual([s.fileno() for s in rejected], [-1, -1])
            with socket.create_connection(server.server_address, timeout=3):
                pass

    def test_hud_child_reports_address_in_use_as_a_distinct_exit(self):
        from overlay.server import main as serve, HudServer
        with HudServer(('127.0.0.1', 0), BaseHTTPRequestHandler) as occupied:
            with patch('sys.argv', ['overlay.server', '--port', str(occupied.server_port)]):
                self.assertEqual(serve(), HUD_PORT_IN_USE_EXIT)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows exclusive socket semantics')
    def test_hud_child_treats_an_exclusive_windows_listener_as_occupied(self):
        from overlay.server import main as serve
        with socket.socket() as occupied:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind(('0.0.0.0', 0))
            occupied.listen()
            with patch('sys.argv', ['overlay.server', '--port', str(occupied.getsockname()[1])]):
                self.assertEqual(serve(), HUD_PORT_IN_USE_EXIT)

    def test_console_update_restarts_only_the_explicit_port(self):
        from overlay.console import main as console_main
        with patch('sys.argv', ['overlay.console', '--respawn-service', '--port', '45002']), \
             patch('overlay.console.loopback_status', return_value=None) as status, \
             patch('overlay.console.ensure_service') as ensure, patch('overlay.console.default_console_port') as discover:
            self.assertEqual(console_main(), 0)
        status.assert_called_once_with(45002, '/console')
        ensure.assert_called_once_with(45002)
        discover.assert_not_called()

    def test_console_restart_without_port_preserves_the_designated_default(self):
        from overlay.console import main as console_main
        with patch('sys.argv', ['overlay.console', '--restart-service', '--browser']), \
             patch('overlay.console.ensure_service') as ensure, patch('overlay.console.default_console_port') as discover, \
             patch('overlay.console.webbrowser.open'):
            self.assertEqual(console_main(), 0)
        ensure.assert_called_once_with(47790, restart=True)
        discover.assert_not_called()

    def test_automatic_start_refuses_foreign_service_appearing_after_discovery(self):
        from overlay.console import default_console_port
        other = {'config': {}, 'metrics': {}, 'run': str(self.root / 'other'), 'session_management': True}
        with patch('overlay.console.REPO_ROOT', self.root), patch('overlay.hud_startup.DEFAULT_PORTS', (45003,)), \
             patch('overlay.console.sys.platform', 'win32'), \
             patch('overlay.console.probe_state', side_effect=[None, None, other]), \
             patch('overlay.console.stop_service') as stop:
            with self.assertRaisesRegex(SystemExit, '其他运行'):
                default_console_port()
        stop.assert_not_called()

    def test_duplicate_opener_only_requests_restore_without_service_or_gui_startup(self):
        instance = MagicMock()
        instance.__enter__.return_value = instance
        instance.is_owner = False
        with patch('sys.argv', ['overlay.window', '--url', 'http://another.test/hud']), \
             patch('overlay.window.sys.platform', 'win32'), \
             patch('overlay.window.HudInstance', return_value=instance), \
             patch('overlay.window.current_hud_url') as select, patch('overlay.window.open_window') as start:
            self.assertEqual(main(), 0)
        instance.request_restore.assert_called_once()
        instance.__exit__.assert_called_once()
        select.assert_not_called()
        start.assert_not_called()

    def test_owner_closes_handles_if_startup_fails_and_explicit_url_is_preserved(self):
        instance = MagicMock()
        instance.__enter__.return_value = instance
        instance.__exit__.return_value = False
        with patch('sys.argv', ['overlay.window', '--url', 'http://explicit.test/hud']), \
             patch('overlay.window.sys.platform', 'win32'), \
             patch('overlay.window.HudInstance', return_value=instance), \
             patch('overlay.window.find_hud_window', return_value=None), patch('overlay.window.current_hud_url') as select, \
             patch('overlay.window.open_window', side_effect=RuntimeError('GUI failed')) as start:
            with self.assertRaisesRegex(RuntimeError, 'GUI failed'):
                main()
        self.assertEqual(start.call_args.args[0].url, 'http://explicit.test/hud')
        instance.__exit__.assert_called_once()
        select.assert_not_called()

    @unittest.skipUnless(sys.platform == 'win32', 'Native named handles require Windows')
    def test_legacy_window_rejection_releases_instance_before_showing_error_and_retry(self):
        with patch('sys.argv', ['overlay.window']), \
             patch('overlay.window.request_existing_hud', return_value=False), \
             patch('overlay.window.HudInstance', side_effect=lambda: HudInstance(root=self.root)), \
             patch('overlay.window.find_hud_window', return_value=42), \
             patch('overlay.window.current_hud_url') as select:
            with self.assertRaisesRegex(RuntimeError, '托盘'):
                main()
        # This is the state in which the outer GUI error handler shows its modal.
        with HudInstance(root=self.root) as retry:
            self.assertTrue(retry.is_owner)
        select.assert_not_called()
        with patch('sys.argv', ['overlay.window', '--url', 'http://fixture.test/hud']), \
             patch('overlay.window.HudInstance', side_effect=lambda: HudInstance(root=self.root)), \
             patch('overlay.window.find_hud_window', return_value=None), \
             patch('overlay.window.open_window', return_value=0) as start:
            self.assertEqual(main(), 0)
        start.assert_called_once()

    @unittest.skipUnless(sys.platform == 'win32', 'Native named handles require Windows')
    def test_private_launcher_and_private_window_use_distinct_restore_events(self):
        self.assertFalse(request_existing_hud(PRIVATE_HUD_LAUNCH, root=self.root))
        with (HudInstance(root=self.root) as public,
              HudInstance(root=self.root, scope=PRIVATE_HUD_LAUNCH) as launcher,
              HudInstance(root=self.root, scope=PRIVATE_HUD_WINDOW) as window):
            self.assertTrue(all(instance.is_owner for instance in (public, launcher, window)))
            self.assertTrue(request_existing_hud(PRIVATE_HUD_LAUNCH, root=self.root))
            self.assertTrue(launcher.wake_requested())
            self.assertFalse(public.wake_requested())
            self.assertFalse(window.wake_requested())
            self.assertTrue(request_existing_hud(PRIVATE_HUD_WINDOW, root=self.root))
            self.assertTrue(window.wake_requested())
        self.assertFalse(request_existing_hud(PRIVATE_HUD_LAUNCH, root=self.root))

    def test_automatic_start_uses_shared_window_identity_and_only_owns_its_new_process(self):
        from orchestrator.run import start_hud_window
        port, data, _ = self.service(self.root)
        windows = SimpleNamespace(platform='win32', executable=sys.executable)
        with patch('orchestrator.run.sys', windows), \
             patch('overlay.hud_startup.find_hud_window', return_value=None) as find, \
             patch('orchestrator.run.importlib.util.find_spec', return_value=object()), \
             patch('orchestrator.run.subprocess.Popen') as spawn:
            process = start_hud_window(port, self.root)
            data['run'] = str(self.root / 'different')
            self.assertIsNone(start_hud_window(port, self.root))
        self.assertEqual(find.call_count, 2)
        self.assertIs(process, spawn.return_value)
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][1:], ['-m', 'overlay.window'])
        spawn.call_args.kwargs['stdout'].close()
        with patch('orchestrator.run.sys', windows), \
             patch('overlay.hud_startup.find_hud_window', return_value=42), \
             patch('orchestrator.run.subprocess.Popen') as spawn:
            self.assertIsNone(start_hud_window(12345, self.root))
        spawn.assert_not_called()

    def test_windows_hud_start_failure_exposes_child_error_and_exact_command(self):
        from overlay.console import HudPortInUse, ensure_service
        host = self.root / 'host'
        self.write(host / 'status.json', {'state': 'exited', 'exit_code': HUD_PORT_IN_USE_EXIT})
        log = host / 'output.log'
        log.write_text('HUD 无法监听 127.0.0.1:45001：[WinError 10048] 测试绑定冲突\n', encoding='utf-8')
        python = r"C:\Python $ env's\python.exe"
        with patch('overlay.console.sys.platform', 'win32'), patch('overlay.console._serving', return_value=False), \
             patch('overlay.console.probe_state', return_value=None), \
             patch('orchestrator.background.console_python', return_value=python), \
             patch('orchestrator.background.launch', return_value=(host, {})) as launch:
            with self.assertRaises(HudPortInUse) as failure:
                ensure_service(45001)
        launch.assert_called_once_with(['--port', '45001'], service='hud')
        message = str(failure.exception)
        self.assertIn('[WinError 10048] 测试绑定冲突', message)
        self.assertIn(str(log), message)
        self.assertIn(r"& 'C:\Python $ env''s\python.exe' -X utf8 -m overlay.server --port 45001", message)

    def test_windows_hud_start_timeout_exposes_exact_diagnostic_command(self):
        from overlay.console import ensure_service
        with patch('overlay.console.sys.platform', 'win32'), patch('overlay.console._serving', return_value=False), \
             patch('overlay.console.probe_state', return_value=None), \
             patch('orchestrator.background.console_python', return_value=r'C:\Python\python.exe'), \
             patch('orchestrator.background.launch', side_effect=subprocess.TimeoutExpired('test host', 3)):
            with self.assertRaises(SystemExit) as failure:
                ensure_service(45001)
        self.assertIn('test host', str(failure.exception))
        self.assertIn(r"& 'C:\Python\python.exe' -X utf8 -m overlay.server --port 45001", str(failure.exception))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows callback ABI')
    def test_window_enumeration_skips_the_first_same_title_dialog_then_finds_real_form(self):
        user = MagicMock()
        title = 'Isolated fixture HUD'

        def enumerate_windows(callback, data):
            for handle in (17, 42):
                if not callback(handle, data):
                    return False
            return True

        def caption(handle, buffer, size):
            buffer.value = title
            return len(title)

        def class_name(handle, buffer, size):
            buffer.value = '#32770' if handle == 17 else 'WindowsForms10.Window.8.fixture'
            return len(buffer.value)

        user.EnumWindows.side_effect = enumerate_windows
        user.GetWindowTextW.side_effect = caption
        user.GetClassNameW.side_effect = class_name
        with patch('overlay.hud_startup.ctypes.WinDLL', return_value=user):
            self.assertEqual(find_hud_window(title), 42)
        # A same-process dialog may belong to a thread waiting on this lookup.
        self.assertEqual([entry.args[0] for entry in user.GetWindowTextW.call_args_list], [42])

    def test_explicit_unavailable_service_fails_with_a_bounded_wait(self):
        with patch.dict('sys.modules', {'webview': MagicMock()}), \
             patch('overlay.window.set_dpi_awareness'), \
             patch('urllib.request.urlopen', side_effect=OSError('not listening')), \
             patch('overlay.window.time.monotonic', side_effect=[0, 16]):
            with self.assertRaisesRegex(RuntimeError, '15 秒'):
                from types import SimpleNamespace
                open_window(SimpleNamespace(url='http://hud.test/hud'))

    @unittest.skipUnless(sys.platform == 'win32', 'Native named handles require Windows')
    def test_real_native_instance_retains_startup_wake_and_releases_for_retry(self):
        with HudInstance(root=self.root) as owner:
            self.assertTrue(owner.is_owner)
            with HudInstance(root=self.root) as second:
                self.assertFalse(second.is_owner)
                second.request_restore()
            self.assertTrue(owner.wake_requested())
            self.assertFalse(owner.wake_requested())
        owner.close()  # idempotent
        with HudInstance(root=self.root) as replacement:
            self.assertTrue(replacement.is_owner)

    @unittest.skipUnless(sys.platform == 'win32', 'Native named handles require Windows')
    def test_concurrent_openers_have_one_owner(self):
        barrier = threading.Barrier(6)
        instances = []

        def create():
            barrier.wait(timeout=5)
            instances.append(HudInstance(root=self.root))

        threads = [threading.Thread(target=create) for _ in range(6)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertEqual(len(instances), 6)
            self.assertEqual(sum(instance.is_owner for instance in instances), 1)
        finally:
            for instance in instances:
                instance.close()

    @unittest.skipUnless(sys.platform == 'win32', 'Windows GUI executable check')
    def test_built_exe_uses_its_own_directory_and_preserves_quoted_arguments(self):
        exe = Path(__file__).resolve().parents[1] / 'CelesteAIHud.exe'
        if not exe.is_file():
            self.skipTest('Build the HUD launcher first')
        # A real temporary venv and a tiny receiver test the compiled launcher;
        # no HUD page, live controller, user config or game is opened.
        import venv
        target = self.root / 'fixture checkout with spaces'
        target.mkdir()
        venv.EnvBuilder(with_pip=False).create(target / '.venv')
        overlay = target / 'overlay'
        overlay.mkdir()
        (overlay / '__init__.py').touch()
        (overlay / 'window.py').write_text(
            'import json,os,sys\nfrom pathlib import Path\n'
            'Path("received.tmp").write_text(json.dumps({"cwd":os.getcwd(),"args":sys.argv[1:],"exe":sys.executable,"pid":os.getpid(),"parent":os.getppid()}))\n'
            'Path("received.tmp").replace("received.json")\n',
            encoding='utf-8')
        executable = target / exe.name
        shutil.copy2(exe, executable)
        argv = ['--url', 'http://hud.test/hud?text=two words&value=1', '--edit']
        process = subprocess.run([str(executable), *argv], cwd=self.root, timeout=5,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(process.returncode, 0)
        marker = target / 'received.json'
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(marker.exists())
        received = json.loads(marker.read_text(encoding='utf-8'))
        # The thin EXE exits before Python; wait for both Python and its venv
        # redirector to release their executable files before temp cleanup.
        import ctypes
        import ctypes.wintypes as wt
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel.OpenProcess.restype = wt.HANDLE
        kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        kernel.CloseHandle.argtypes = [wt.HANDLE]
        for pid in (received['pid'], received['parent']):
            handle = kernel.OpenProcess(0x100000, False, pid)
            if handle:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
                finally:
                    kernel.CloseHandle(handle)
        self.assertEqual(Path(received['cwd']), target)
        self.assertEqual(received['args'], argv)
        self.assertEqual(Path(received['exe']).parent, target / '.venv/Scripts')


if __name__ == '__main__':
    unittest.main()
