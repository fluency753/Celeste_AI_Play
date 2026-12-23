"""换录像时钟端口的维护命令：按游戏所在的控制线拿主控锁，不占用已经定好用途的端口。不连接游戏或 OBS。"""
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from orchestrator.lines import FIRST, HUD_PORT, SECOND, port_owner
from tools import rebind_record_clock as tool


class RebindRecordClockTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.capture = self.folder / 'capture'
        self.capture.mkdir()
        (self.capture / 'video.mkv').write_bytes(b'')
        self.client = Mock()
        self.client.call.side_effect = lambda command, **args: ({'process_id': 7} if command == 'hello'
                                                                else {'port': args['clock_port']})
        self.lease = Mock(return_value=nullcontext())
        for name, value in {'info': Mock(return_value={'name': 'fixture'}), 'controller_lease': self.lease,
                            'private_root': Mock(return_value=self.folder), 'obs_processes': Mock(return_value=[]),
                            'idle_bridge_listener': Mock(return_value=7), 'game_dir_from': Mock(return_value=self.folder.resolve()),
                            'hold_closed_media': Mock(return_value=nullcontext()),
                            'BridgeClient': Mock(return_value=self.client),
                            'Recorder': Mock(**{'saved_session.return_value': {'id': 'x'},
                                                'capture_directory.return_value': self.capture})}.items():
            replacement = patch.object(tool, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def rebind(self, bridge_port, clock_port):
        (self.folder / 'run_state.json').write_text(json.dumps({'bridge_port': bridge_port, 'save_slot': 7}), encoding='utf-8')
        return tool.rebind(self.folder, self.folder, bridge_port, 7, 47776, clock_port)

    def test_the_lock_of_the_games_own_line_is_held(self):
        for bridge_port in (FIRST.bridge_port, SECOND.bridge_port, 47888):
            with self.subTest(bridge_port=bridge_port):
                self.lease.reset_mock()
                self.assertEqual(self.rebind(bridge_port, 47800), 47800)
                self.lease.assert_called_once_with(bridge_port)

    def test_ports_with_a_fixed_use_are_refused_before_touching_the_game(self):
        taken = {FIRST.bridge_port: (SECOND.clock_port, SECOND.bridge_port, SECOND.mcp_port, FIRST.mcp_port, HUD_PORT),
                 SECOND.bridge_port: (FIRST.clock_port, FIRST.bridge_port, FIRST.mcp_port, SECOND.mcp_port, HUD_PORT)}
        for bridge_port, ports in taken.items():
            for port in ports:
                with self.subTest(bridge_port=bridge_port, port=port), self.assertRaisesRegex(ValueError, f'{port} 是'):
                    self.rebind(bridge_port, port)
        self.lease.assert_not_called()
        self.client.call.assert_not_called()

    def test_a_line_may_return_to_its_own_clock_port(self):
        self.assertEqual(self.rebind(FIRST.bridge_port, FIRST.clock_port), FIRST.clock_port)
        self.assertEqual(self.rebind(SECOND.bridge_port, SECOND.clock_port), SECOND.clock_port)
        self.assertIsNone(port_owner(FIRST.clock_port, 47888))      # 自定义桥接端口的游戏按第一条线算
        self.assertIn('第二条线', port_owner(SECOND.clock_port, 47888))


if __name__ == '__main__':
    unittest.main()
