import asyncio
from contextlib import asynccontextmanager
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from calibration.speedrun_attempt_test import CITY, SpeedrunBridge
from orchestrator import run
from orchestrator.control import RunControl
from orchestrator.external_player import ExternalPlayer
from orchestrator.session_store import load_json


THREAD = 'aaaabbbb-2222-3333-4444-555566667777'
START = ['--agent', 'desktop-test', '--save', 'Speedrun', '--save-slot', '14', '--chapter', '1',
         '--mode', 'speedrun', '--cutscene-mode', 'agent', '--skip-enter', '--no-hud', '--no-hud-mod',
         '--speedrun-target-seconds', '49.079', '--mcp-port', '0', '--bridge-port', '47778']


def parse(*arguments):
    with patch.object(sys, 'argv', ['run', *arguments]):
        return run.parse_args()


class Capture:
    def __init__(self, *_args, **_kwargs):
        self.started = False
        self._recovery_start = None
        self.starts = 0
        self.retained = False
        self.acknowledge_start = None

    def bind_run(self, _directory):
        pass

    def start(self, *, before_request):
        if self.acknowledge_start:
            self.acknowledge_start()
        before_request()
        self.started = True
        self.starts += 1

    def check_window(self):
        pass

    def segment_failed(self):
        return None

    def stop(self, **_kwargs):
        self.started = False
        return {'state': 'finished'}

    def retain(self):
        self.retained = True
        return {'state': 'live'}


class Bridge(SpeedrunBridge):
    def call(self, command, **options):
        reply = super().call(command, **options)
        if command == 'hello':
            reply['settings_menu_guard'] = True
        if command == 'sim_state':
            return {'state': {'frame': self.frame}}
        return reply


@asynccontextmanager
async def mcp(port, *, headers=None):
    async with httpx2.AsyncClient(trust_env=False, headers=headers) as http:
        async with streamable_http_client(f'http://127.0.0.1:{port}/mcp', http_client=http) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                yield client


class ExternalPlayerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch('orchestrator.config.REPO_ROOT', self.root))
        self.cfg, self.args = parse(*START, '--external-player', THREAD)
        self.cfg.thought_lead_s = 0
        self.cfg.collision_image = 'off'
        self.bridge = Bridge(start=(CITY, 'A'), slot=14, save='Speedrun')

    async def wait_for(self, condition, limit=8):
        async with asyncio.timeout(limit):
            while not condition():
                await asyncio.sleep(.02)

    @asynccontextmanager
    async def controller(self):
        capture = Capture()
        # The fake recorder never runs an encoder. Supply a path for production's
        # ffmpeg resolution so this fixture also works on runners without ffmpeg.
        ffmpeg = self.root / 'fixture-ffmpeg'
        ffmpeg.touch()
        self.args.ffmpeg = str(ffmpeg)
        run_dir = self.root / 'run'
        run_dir.mkdir()
        with (patch('orchestrator.game_session.BridgeClient', return_value=self.bridge),
              patch('orchestrator.run.Recorder', return_value=capture),
              patch('orchestrator.run.ensure_obs', return_value=False) as ensure_obs):
            task = asyncio.create_task(run.run_async(self.cfg, self.args, run_dir, None))
            try:
                # 只是上限：启动到工具服务就绪本机约 0.1 秒，但 Windows CI 上曾有一次同步步骤卡了 9.8 秒。
                # 放到工具服务自身的启动上限（http_service 的 15 秒）之上，真卡住时先由主控报出自己的错误。
                await self.wait_for(lambda: self.cfg.mcp_port or task.done(), limit=30)
                if task.done():
                    await task
                yield task, run_dir, capture, ensure_obs
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    def test_requires_recording_and_does_not_promote_legacy_debug_service(self):
        for options in (['--no-agent'], ['--external-player', THREAD, '--no-record'],
                        ['--external-player', THREAD, '--max-minutes', 'nan']):
            with self.subTest(options=options), patch('sys.stderr', new=io.StringIO()), self.assertRaises(SystemExit):
                parse(*START, *options)
        self.assertEqual(self.cfg.runtime, 'host')
        self.assertEqual(self.cfg.engine, 'codex')
        self.assertEqual(self.cfg.speedrun_target_ticks, 490_790_000)

    async def test_desktop_uses_shared_exploration_goal_and_wall_budget(self):
        start = START[:]
        del start[start.index('--speedrun-target-seconds'):start.index('--speedrun-target-seconds') + 2]
        start[start.index('--mode') + 1] = 'explore'
        self.cfg, self.args = parse(*start, '--external-player', THREAD, '--goal', '验证原生会话的目标', '--no-record')
        self.cfg.collision_image = 'off'
        self.bridge.state = 'level'
        async with self.controller() as (task, _, _, _):
            async with mcp(self.cfg.mcp_port) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                self.assertIn('finish_goal', names)
                self.assertNotIn('start_speedrun_recording', names)
                time = await client.call_tool('observe', {'detail': 'time'})
                budget = json.loads(time.content[0].text)['real']
                self.assertEqual(budget['budget_seconds'], self.cfg.budget_seconds)
                self.assertGreater(budget['remaining_seconds'], self.cfg.budget_seconds - 10)
                result = await client.call_tool('finish_goal', {'goal': '验证原生会话的目标', 'evidence': '只读观察通过'})
                self.assertFalse(result.is_error, result.content)
            finished = await asyncio.wait_for(task, 8)
            self.assertEqual(finished['goal']['completion_report']['goal'], '验证原生会话的目标')

    async def test_host_plan_retry_rejects_unauthenticated_mcp_before_movement(self):
        self.cfg._host_retry_token = 'f' * 40
        self.bridge.state = 'level'
        async with self.controller() as (task, directory, _, _):
            plan = self.cfg.workspace_dir / 'retry.json'
            plan.write_text(json.dumps({'inputs': ['1,R'], 'retry': {'command': 'exit 0', 'on': ['death']}}))
            payload = {'plan_file': str(plan), 'thought': '验证重算调用来源'}
            frame = self.bridge.frame
            async with mcp(self.cfg.mcp_port) as client:
                refused = await client.call_tool('act', payload)
                self.assertIn('验证调用来源', refused.content[0].text)
                self.assertEqual(self.bridge.frame, frame)
            async with mcp(self.cfg.mcp_port, headers={'X-Celeste-Host-Retry': self.cfg._host_retry_token}) as client:
                accepted = await client.call_tool('act', payload)
                self.assertFalse(accepted.is_error, accepted.content)
                self.assertGreater(self.bridge.frame, frame)
            RunControl(directory).enqueue('stop', '')
            await asyncio.wait_for(task, 8)

    async def test_http_formal_play_preserves_recording_and_strict_time_across_attempts(self):
        dist = self.cfg.sim_dir
        dist.mkdir(parents=True)
        (dist / ('celeste-sim.exe' if os.name == 'nt' else 'celeste-sim')).touch()
        self.cfg, self.args = parse(*START, '--external-player', THREAD, '--sim', '--collision-image', 'off')
        self.cfg.thought_lead_s = 0
        async with self.controller() as (task, directory, capture, obs):
            async with mcp(self.cfg.mcp_port) as client:
                tools = {tool.name for tool in (await client.list_tools()).tools}
                self.assertIn('start_speedrun_recording', tools)
                self.assertNotIn('set_effort', tools)
                self.assertFalse(obs.called)
                self.assertTrue((await client.call_tool('start_speedrun_recording', {})).is_error)

                async def tool(name, arguments):
                    response = await client.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content)
                    return response.content

                async def act(inputs=None, **options):
                    return await tool('act', {'inputs': inputs, 'thought': '验证输入', **options})

                async def enter_chapter():
                    self.bridge.panel_target = (CITY, 'A')
                    await act(['1,C'])
                    await act(['1,C', '60'])
                    self.assertEqual(self.bridge.state, 'level')

                async def settle():
                    await tool('cutscene', {'action': 'skip'})
                    await act(['1,C'])
                    self.assertEqual(self.bridge.state, 'select')

                observation = await tool('observe', {})
                self.assertIn((self.cfg.workspace_dir / 'game/latest_obs.json').as_posix(),
                              '\n'.join(block.text for block in observation if block.type == 'text'))
                self.assertEqual(load_json(self.cfg.workspace_dir / 'game/sim_state.json')['frame'], self.bridge.frame)

                plan = self.cfg.workspace_dir / 'attempt.json'
                plan.write_text('["1,R"]', encoding='utf-8')
                self.bridge.ticks = 490_000_000
                await act(plan_file=str(plan))
                self.assertEqual(self.bridge.step_speed, 4)
                await settle()
                await tool('start_speedrun_recording', {})
                await tool('start_speedrun_recording', {})
                self.assertEqual(capture.starts, 1)
                obs.assert_called_once()
                await enter_chapter()
                denied = await client.call_tool('practice_savestate', {'action': 'load', 'slot': 1})
                self.assertIn('正式录像', denied.content[0].text)
                self.bridge.captured_head = True
                self.bridge.ticks = 490_790_000
                await act(['1,R'])
                self.assertEqual(self.bridge.step_speed, 1)
                await settle()
                self.assertTrue(capture.started)
                self.assertFalse(task.done())
                await enter_chapter()
                self.bridge.captured_head = True
                self.bridge.ticks = 490_789_999
                await act(['1,R'])
                await settle()
            result = await asyncio.wait_for(task, 8)
            self.assertTrue(result['completed'])
            self.assertEqual(result['splits'][0]['ticks'], 490_789_999)
            self.assertEqual(result['recording']['state'], 'finished')
            self.assertEqual(load_json(directory/'run_state.json')['external_player'], THREAD)

    async def test_pause_resume_and_budget_cutoff_use_the_desktop_run(self):
        self.args.start_paused = True
        self.bridge.state = 'select'
        async with self.controller() as (task, directory, capture, obs):
            async with mcp(self.cfg.mcp_port) as client:
                denied = await client.call_tool('act', {'inputs': ['1,R'], 'thought': '验证暂停拦截'})
                self.assertIn('暂停', denied.content[0].text)
                self.assertFalse(self.bridge.steps)
                control = RunControl(directory)
                control.enqueue('resume', '')
                await self.wait_for(lambda: not control.pending())
                result = await client.call_tool('observe', {'detail': 'time'})
                self.assertFalse(result.is_error)
                clock = json.loads(result.content[0].text)['real']
                self.assertTrue(clock['playing'])
                self.assertGreater(clock['remaining_seconds'], 0)
                self.assertFalse((await client.call_tool('start_speedrun_recording', {})).is_error)
                self.cfg.max_minutes = 0
            summary = await asyncio.wait_for(task, 8)
            self.assertEqual(summary['stop_reason'], '现实时间预算用完')
            self.assertEqual(summary['wall_budget_remaining_s'], 0)
            self.assertFalse(summary['completed'])
            self.assertFalse(summary['user_stopped'])
            self.assertFalse(summary['game_released'])
            self.assertEqual(capture.starts, 1)
            self.assertTrue(capture.retained)
            obs.assert_called_once()
            resume = ['--agent', self.cfg.agent, '--save', self.cfg.save, '--resume', str(directory)]
            restored, _ = parse(*resume, '--max-minutes', '10')
            self.assertEqual((restored.external_player, restored.bridge_port, restored.mcp_port, restored.speedrun_target_ticks),
                             (THREAD, 47778, self.cfg.mcp_port, 490_790_000))

    async def test_deadline_while_obs_is_opening_refuses_capture_and_waits_for_reply(self):
        self.bridge.state = 'select'
        entered, resume_start = threading.Event(), threading.Event()

        def pause_capture_start():
            entered.set()
            if not resume_start.wait(5):
                raise TimeoutError('test failed to release capture startup')

        async with self.controller() as (task, _, capture, _):
            capture.acknowledge_start = pause_capture_start
            async with mcp(self.cfg.mcp_port) as client:
                opening = asyncio.create_task(client.call_tool('start_speedrun_recording', {}))
                try:
                    await self.wait_for(entered.is_set)
                    self.cfg.max_minutes = 0
                    await asyncio.sleep(.2)
                    self.assertFalse(task.done())
                finally:
                    resume_start.set()
                response = await asyncio.wait_for(opening, 5)
                self.assertTrue(response.is_error)
                self.assertIn('现实时间预算已用完', response.content[0].text)
            summary = await asyncio.wait_for(task, 8)
            self.assertEqual(summary['stop_reason'], '现实时间预算用完')
            self.assertEqual(capture.starts, 0)

    async def test_listener_starts_gated_and_service_failure_retains_capture(self):
        serve = run.http_service
        listener = None
        self.bridge.state = 'select'

        @asynccontextmanager
        async def inspect_startup(*args, **kwargs):
            nonlocal listener
            async with serve(*args, **kwargs) as service:
                listener = service.task
                async with mcp(service.port) as client:
                    response = await client.call_tool('start_speedrun_recording', {})
                    self.assertIn('正在接回游戏与录像', response.content[0].text)
                yield service

        with patch.object(run, 'http_service', inspect_startup):
            async with self.controller() as (task, directory, capture, _):
                async with mcp(self.cfg.mcp_port) as client:
                    self.assertFalse((await client.call_tool('start_speedrun_recording', {})).is_error)
                listener.cancel()
                with self.assertRaisesRegex(RuntimeError, '工具服务提前退出'):
                    await asyncio.wait_for(task, 8)
                self.assertTrue(capture.retained)
                self.assertFalse(load_json(directory / 'summary.json')['game_released'])

    async def test_desktop_wake_gates_budget_and_continues_normal_turn(self):
        from overlay.history import read_history
        started = [asyncio.Event(), asyncio.Event()]
        cleanup = asyncio.Event()
        active = None
        terminal = {}
        public = [('message', 'one', '公开消息', 1.0)]

        class Desktop:
            def __init__(self, *_args):
                self.calls = []

            async def start(self, text='继续', *, attach=True, attach_only=False, permitted=lambda: True):
                index = len(self.calls)
                self.calls.append((text, attach))
                await started[index].wait()
                self.confirmed_turn = active
                if index == 0:
                    await cleanup.wait()
                return self.confirmed_turn

            async def status(self, turn):
                return (active, terminal.get(turn), list(public) if turn == 'current-turn' else [], True)

        self.cfg.external_player_wake = True
        desktop = Desktop()
        with patch('orchestrator.desktop_wake.DesktopWake', return_value=desktop):
            async with self.controller() as (task, directory, _, _):
                control = RunControl(directory)
                control.enqueue('resume', '')
                await self.wait_for(lambda: len(desktop.calls) == 1)
                control.enqueue('resume', '')
                await self.wait_for(lambda: not control.pending())
                self.assertEqual(len(desktop.calls), 1)
                self.assertTrue(control.snapshot()['paused'])
                self.assertEqual(load_json(directory / 'metrics.json')['wall_budget_remaining_s'], self.cfg.budget_seconds)
                active = 'current-turn'
                started[0].set()
                await self.wait_for(lambda: not control.snapshot()['paused'])
                async with mcp(self.cfg.mcp_port) as client:
                    response = await client.call_tool('observe', {'detail': 'time'})
                    self.assertIn('remaining_seconds', json.loads(response.content[0].text)['real'])
                self.assertEqual([item['text'] for item in read_history(directory, {})], ['公开消息'])
                public.append(('compaction_started', 'compact', None, 2.0))
                await self.wait_for(lambda: len(read_history(directory, {})) == 2)
                self.assertIn('正在压缩', read_history(directory, {})[-1]['text'])
                public.append(('compaction_completed', 'compact', None, 3.0))
                await self.wait_for(lambda: read_history(directory, {})[-1]['text'] == '上下文压缩完成。')
                self.assertEqual([item['id'] for item in read_history(directory, {})], ['public:one', 'system:compaction:compact'])
                public.append(('compaction_started', 'unfinished', None, 4.0))
                await self.wait_for(lambda: load_json(directory / 'metrics.json')['status'] == 'compacting')
                terminal['current-turn'] = 'task_complete'
                active = False
                async with mcp(self.cfg.mcp_port) as client:
                    async def game_gate_closed():
                        response = await client.call_tool('observe', {'detail': 'time'})
                        return '等待已绑定的桌面会话' in response.content[0].text
                    async with asyncio.timeout(3):
                        while not await game_gate_closed():
                            await asyncio.sleep(.05)
                self.assertEqual(len(desktop.calls), 1)
                self.assertNotEqual(load_json(directory / 'metrics.json')['status'], 'compacting')
                cleanup.set()
                await self.wait_for(lambda: len(desktop.calls) == 2)
                self.assertIn('主控系统消息｜自动续轮', desktop.calls[1][0])
                self.assertFalse(desktop.calls[1][1])
                self.assertFalse(control.snapshot()['paused'])
                async with mcp(self.cfg.mcp_port) as client:
                    response = await client.call_tool('observe', {'detail': 'time'})
                    self.assertIn('等待已绑定的桌面会话', response.content[0].text)
                control.enqueue('pause', '')
                await self.wait_for(lambda: control.snapshot()['paused'])
                active = 'unrelated-chat'
                started[1].set()
                await asyncio.sleep(.4)
                self.assertTrue(control.snapshot()['paused'])
                self.assertEqual(len(desktop.calls), 2)
                control.enqueue('stop', '')
                await asyncio.wait_for(task, 8)

    async def test_desktop_three_consecutive_idle_turns_pause_and_do_not_wake_again(self):
        class Desktop:
            confirmed_turn = None
            calls = 0

            async def start(self, *_args, **_kwargs):
                self.calls += 1
                self.confirmed_turn = str(self.calls)
                return self.confirmed_turn

            async def status(self, turn):
                # The desktop can complete a short turn before the next poll.
                return False, 'task_complete', [], turn == '2'

        self.cfg.external_player_wake = True
        desktop = Desktop()
        with (patch('orchestrator.desktop_wake.DesktopWake', return_value=desktop),
              patch.object(ExternalPlayer, '_failure_callback') as callback):
            async with self.controller() as (task, directory, _, _):
                control = RunControl(directory)
                control.enqueue('resume')
                await self.wait_for(lambda: (directory / 'public_events.jsonl').is_file())
                await self.wait_for(lambda: control.snapshot()['paused'])
                paused_metrics = load_json(directory / 'metrics.json')
                self.assertEqual(paused_metrics['status'], 'paused')
                self.assertIn('连续 3 轮没有调用工具', (directory / 'public_events.jsonl').read_text(encoding='utf-8'))
                callback.assert_not_called()
                await asyncio.sleep(.3)
                self.assertEqual(desktop.calls, 5)
                self.assertEqual(load_json(directory / 'metrics.json')['wall_budget_remaining_s'],
                                 paused_metrics['wall_budget_remaining_s'])
                control.enqueue('resume')
                await self.wait_for(lambda: (directory / 'public_events.jsonl').read_text(
                    encoding='utf-8').count('连续 3 轮没有调用工具') == 2)
                self.assertEqual(desktop.calls, 8)
                callback.assert_not_called()
                marks = [json.loads(line) for line in (directory / 'desktop_turns.jsonl').read_text(encoding='utf-8').splitlines()]
                self.assertEqual([(row['turn'], row['phase']) for row in marks],
                                 [(str(turn), phase) for turn in range(1, 9) for phase in ('start', 'stop')])
                self.assertTrue(all(row['thread'] == THREAD for row in marks))
                control.enqueue('interrupt')
                await asyncio.wait_for(task, 8)
