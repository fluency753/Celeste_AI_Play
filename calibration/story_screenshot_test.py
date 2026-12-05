import asyncio
import base64
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from calibration.collision_contract_test import FakeBridge
from orchestrator.config import RunConfig
from orchestrator.execution import WorkspaceCapabilities
from orchestrator.game_session import GameSession, idle_uncontrolled
from orchestrator.metrics import Metrics
from orchestrator.observation import describe_obs, upscale_png
from orchestrator.server import build_server
from tools.bridge_client import BridgeClient


def png(size):
    output = io.BytesIO()
    Image.new('RGB', size, 'navy').save(output, format='PNG')
    return base64.b64encode(output.getvalue()).decode()


class StoryScreenshotTests(unittest.TestCase):
    def test_native_hud_resolution_is_preserved_and_world_is_upscaled(self):
        for before, after in [((320, 180), (640, 360)), ((1280, 720), (1280, 720))]:
            with self.subTest(size=before):
                self.assertEqual(Image.open(io.BytesIO(upscale_png(png(before)))).size, after)

    def test_transport_preserves_image_failure_and_scope_for_tool_consumer(self):
        for error in (None, '原生剧情界面截图失败，请重新观测。'):
            reply = {'id': 1, 'ok': True, 'obs': {}, 'imageScope': 'story_hud',
                     'imageFormat': 'png-base64-1280x720', 'imageError': error}
            client = BridgeClient.__new__(BridgeClient)
            client.cancel_check = None
            client.next_id = 1
            client._send = Mock()
            client.file = io.BytesIO((json.dumps(reply) + '\n').encode())
            received = client.call('observe')
            self.assertEqual(received['obs']['screenshot']['scope'], 'story_hud')
            text = describe_obs(received['obs'])
            self.assertIn(error or '截图包含当前原生剧情界面', text)

    @patch('orchestrator.server.workspace_capabilities',
           lambda cfg: WorkspaceCapabilities('host', True, True, None))
    def test_same_room_act_delivers_mini_dialogue_and_hud_without_stopping_movement(self):
        image = png((640, 360))

        class HudBridge(FakeBridge):
            mini_id = None
            mini_only = True

            def call(self, command, **args):
                reply = super().call(command, **args)
                if 'obs' in reply and self.mini_id is not None:
                    reply['obs']['screenshot'] = {'scope': 'story_hud', 'mini_dialogue_only': self.mini_only}
                    if self.mini_only:
                        reply['obs']['story'] = [{'kind': 'mini_dialogue', 'text': '继续前进。',
                                                 'id': self.mini_id, 'speakerPortrait': {'sprite': 'theo'},
                                                 'waitingForInput': False}]
                    reply['image'] = image
                return copy.deepcopy(reply)

        with tempfile.TemporaryDirectory() as folder, patch('orchestrator.config.REPO_ROOT', Path(folder)):
            root = Path(folder)
            cfg = RunConfig(agent='hud-image', save='test', model='stub', runtime='host',
                            sim=False, cutscene_mode='agent', collision_image='off')
            cfg.min_frames_per_act = 1
            session = GameSession(cfg, root, Metrics(root/'metrics.json', 'hud-image', 'stub', 'high', 60))
            session.client = HudBridge()
            try:
                server = build_server(session)
                asyncio.run(server.call_tool('observe', {}))
                session.client.mini_id = 9
                act = {'inputs': ['1,R'], 'thought': '继续移动'}
                result = asyncio.run(server.call_tool('act', act))
                text = '\n'.join(item.text for item in result.content if item.type == 'text')
                self.assertIn('当前迷你对白（无需确认）（头像标识 theo）：继续前进。', text)
                self.assertIn('执行了 1/1 帧', text)
                pictures = [item for item in result.content if getattr(item, 'type', '') == 'image']
                self.assertEqual(len(pictures), 1)
                self.assertEqual(pictures[0].meta['celeste']['role'], 'screenshot')
                self.assertEqual(Image.open(io.BytesIO(base64.b64decode(pictures[0].data))).size, (640, 360))
                repeated = asyncio.run(server.call_tool('act', act))
                repeated_text = ''.join(item.text for item in repeated.content if item.type == 'text')
                self.assertNotIn('继续前进。', repeated_text)
                self.assertNotIn('截图包含当前原生剧情界面', repeated_text)
                self.assertFalse(any(item.type == 'image' for item in repeated.content))
                session.client.mini_only = False
                image_only_hud = asyncio.run(server.call_tool('act', act))
                image_only_text = '\n'.join(item.text for item in image_only_hud.content if item.type == 'text')
                self.assertIn('截图包含当前原生剧情界面', image_only_text)
                self.assertNotIn('当前迷你对白', image_only_text)
                self.assertTrue(any(item.type == 'image' for item in image_only_hud.content))
                observed_image_only_hud = asyncio.run(server.call_tool('observe', {}))
                self.assertTrue(any(item.type == 'image' for item in observed_image_only_hud.content))
                session.client.mini_only = True
                observed = asyncio.run(server.call_tool('observe', {}))
                self.assertNotIn('继续前进。', ''.join(item.text for item in observed.content if item.type == 'text'))
                self.assertTrue(any(item.type == 'image' for item in observed.content))
                session.client.mini_id = 10
                again = asyncio.run(server.call_tool('act', act))
                self.assertIn('继续前进。', ''.join(item.text for item in again.content if item.type == 'text'))
                session.reload_epoch = 1
                reloaded = asyncio.run(server.call_tool('act', act))
                self.assertIn('继续前进。', ''.join(item.text for item in reloaded.content if item.type == 'text'))
                # A restarted game numbers entities from scratch while the bridge reload count stays put.
                session.game_process_id = 4242
                restarted = asyncio.run(server.call_tool('act', act))
                self.assertIn('继续前进。', ''.join(item.text for item in restarted.content if item.type == 'text'))
            finally:
                session.close(False)

    @patch('orchestrator.server.workspace_capabilities',
           lambda cfg: WorkspaceCapabilities('host', True, True, None))
    def test_same_room_act_delivers_the_embedded_map_panel_and_holds_for_input(self):
        image = png((640, 360))

        class MenuBridge(FakeBridge):
            opened = False

            def call(self, command, **args):
                reply = copy.deepcopy(super().call(command, **args))
                if self.opened and 'obs' in reply:
                    obs = reply['obs']
                    obs['controllable'] = False
                    obs['player']['state'] = 'Dummy'
                    obs['mapPanel'] = {'sid': 'Test/Selected', 'mode': 1, 'ready': True}
                    obs['screenshot'] = {'scope': 'map_menu'}
                    reply['image'] = image
                return reply

        with tempfile.TemporaryDirectory() as folder, patch('orchestrator.config.REPO_ROOT', Path(folder)):
            root = Path(folder)
            cfg = RunConfig(agent='panel-image', save='test', model='stub', runtime='host',
                            sim=False, cutscene_mode='agent', collision_image='off')
            cfg.min_frames_per_act = 1
            session = GameSession(cfg, root, Metrics(root/'metrics.json', 'panel-image', 'stub', 'high', 60))
            session.client = MenuBridge()
            try:
                server = build_server(session)
                asyncio.run(server.call_tool('observe', {}))
                session.client.opened = True
                outcome = asyncio.run(server.call_tool('act', {'inputs': ['1,T'], 'thought': '打开面板'}))
                text = '\n'.join(item.text for item in outcome.content if item.type == 'text')
                self.assertIn('游戏内选章面板', text)
                self.assertIn('Test/Selected', text)
                self.assertIn('执行了 1/1 帧', text)
                self.assertFalse(idle_uncontrolled(session.last_obs))
                self.assertFalse(session.last_obs['controllable'])
                self.assertEqual(sum(item.type == 'image' for item in outcome.content), 1)
            finally:
                session.close(False)
