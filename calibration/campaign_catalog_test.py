from contextlib import contextmanager, nullcontext, redirect_stderr
from io import StringIO
import json
import sys
import threading
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import Mock, call, patch

from orchestrator import campaign_catalog
from orchestrator.campaign_catalog import read_catalog


class CampaignCatalogTests(unittest.TestCase):
    def test_catalog_failed_authentication_releases_socket_before_controller_lease(self):
        steps = []

        @contextmanager
        def lease(port):
            self.assertEqual(port, 49123)   # 锁按桥接端口区分控制线
            steps.append('lease acquired')
            try:
                yield
            finally:
                steps.append('lease released')

        socket = Mock()
        socket.makefile.return_value.readline.side_effect = TimeoutError('fixture auth timeout')
        socket.makefile.return_value.close.side_effect = lambda: steps.append('stream closed')
        socket.close.side_effect = lambda: steps.append('socket closed')
        with (patch.object(campaign_catalog, 'sys', SimpleNamespace(platform='win32')),
              patch('orchestrator.game_process.controller_lease', lease),
              patch('orchestrator.game_process.idle_bridge_listener', side_effect=lambda _: steps.append('checked idle')),
              patch('tools.bridge_client.read_token', return_value='ab' * 32),
              patch('tools.bridge_client.socket.create_connection', return_value=socket),
              redirect_stderr(StringIO()), self.assertRaisesRegex(TimeoutError, 'fixture auth timeout')):
            campaign_catalog.read_idle_catalog(49123, timeout=3)
        self.assertEqual(steps, ['lease acquired', 'checked idle', 'stream closed', 'socket closed', 'lease released'])

    def read_with(self, rows):
        client = Mock()
        client.call.side_effect = [
            {"bridge": "1.23.0", "campaign_catalog": 1},
            {"ok": True, "catalog_version": 1, "maps": rows},
        ]
        return client

    def test_loaded_modes_keep_identity_and_lobby_metadata(self):
        rows = [
            {"sid": "Pack/Lobby", "mode": 0, "lobby_sid": "Pack/Lobby", "lobby_role": "lobby"},
            {"sid": "Pack/Group/Submap", "mode": 0, "lobby_sid": "Pack/Lobby", "lobby_role": "member"},
            {"sid": "Pack/Group/Submap", "mode": 1},
            {"sid": "Pack/Group/SubmapD", "mode": 0},
        ]
        client = self.read_with(rows)
        self.assertEqual(read_catalog(client), {"catalog_version": 1, "bridge": "1.23.0", "maps": rows})
        self.assertEqual(client.call.call_args_list, [call("hello"), call("campaign_catalog")])

    def test_old_bridge_does_not_make_a_catalog_request(self):
        client = Mock()
        client.call.return_value = {"bridge": "1.22.1", "checkpoints": True}
        with self.assertRaisesRegex(ValueError, "不支持读取"):
            read_catalog(client)
        client.call.assert_called_once_with("hello")

    def test_empty_catalog_and_duplicate_native_identity_are_rejected(self):
        identity = {"sid": "Pack/Map", "mode": 0}
        for rows, message in (([], "未返回"), ([identity, identity], "重复"), ([{"sid": "Pack/Map", "mode": True}], "无效")):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, message):
                read_catalog(self.read_with(rows))

    def test_console_catalog_requires_local_json_post_before_connecting_to_bridge(self):
        from overlay.server import HudServer, make_handler

        with HudServer(('127.0.0.1', 0), make_handler(None)) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            base = f'http://127.0.0.1:{server.server_port}'
            endpoint = base + '/api/console/campaign-catalog'
            payload = b'{"bridge_port":49123,"mcp_port":49124}'
            headers = {'Content-Type': 'application/json', 'Origin': base}
            maps = [{'sid': 'Pack/Map', 'mode': 0}]
            client = self.read_with(maps)
            try:
                with (patch('tools.bridge_client.BridgeClient', return_value=client) as connect,
                      patch('orchestrator.game_process.controller_lease', return_value=nullcontext()) as lease,
                      patch('orchestrator.game_process.idle_bridge_listener') as idle,
                      patch('overlay.console_api.orchestrator_status', return_value={'running': False}) as status):
                    for request, code in (
                        (Request(endpoint + '?bridge_port=49123'), 404),
                        (Request(endpoint, payload, {**headers, 'Origin': 'https://example.com'}), 400),
                        (Request(endpoint, payload, {**headers, 'Content-Type': 'text/plain'}), 400),
                        (Request(endpoint, b'{"bridge_port":true}', headers), 400),
                    ):
                        with self.subTest(method=request.get_method(), headers=request.headers, body=request.data):
                            with self.assertRaises(HTTPError) as error:
                                urlopen(request, timeout=3)
                            with error.exception:
                                self.assertEqual(error.exception.code, code)
                    status.assert_not_called()
                    connect.assert_not_called()

                    status.return_value = {'running': True}
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(endpoint, payload, headers), timeout=3)
                    with error.exception:
                        self.assertEqual(error.exception.code, 400)
                    connect.assert_not_called()
                    lease.assert_not_called()
                    status.return_value = {'running': False}
                    status.reset_mock()

                    if sys.platform == 'win32':
                        lease.side_effect = RuntimeError('fixture: controller claimed the bridge')
                        with self.assertRaises(HTTPError) as error:
                            urlopen(Request(endpoint, payload, headers), timeout=3)
                        with error.exception:
                            self.assertEqual(error.exception.code, 400)
                        connect.assert_not_called()
                        lease.side_effect = None
                        lease.reset_mock()
                        status.reset_mock()

                    with urlopen(Request(endpoint, payload, headers), timeout=3) as response:
                        self.assertEqual(json.load(response)['maps'], maps)
                    status.assert_called_once_with(49123)   # 按桥接端口查这条控制线有没有主控
                    connect.assert_called_once_with(port=49123, timeout=3)
                    client.close.assert_called_once_with()
                    self.assertEqual(lease.call_count, int(sys.platform == 'win32'))
                    self.assertEqual(idle.call_count, int(sys.platform == 'win32'))
            finally:
                server.shutdown()
                worker.join(timeout=3)
