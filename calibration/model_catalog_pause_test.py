"""Exercise the live Codex, HUD, and pause-callback paths with an isolated model transport."""
import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.request import Request, urlopen

from calibration.isolation import generated_dirs_fixture
from calibration.model_catalog_test import model
from orchestrator.codex_agent import CodexRunner
from orchestrator.codex_rpc import CodexRPCError
from orchestrator.config import RunConfig
from orchestrator.game_session import GameSession
from orchestrator.kb_study import KbStudy
from orchestrator.metrics import Metrics
from orchestrator.pause_callback import owner
from orchestrator.server import build_server
from overlay.server import start_in_thread


setUpModule, tearDownModule = generated_dirs_fixture()


class RuntimeCatalogPauseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cfg = RunConfig(agent='catalog-fixture', save='fixture', model='gpt-6.2-sol', engine='codex',
                             pause_callback_command='echo catalog-callback-fixture')
        self.metrics = Metrics(self.root / 'metrics.json', self.cfg.agent, self.cfg.model, 'low', 600)
        self.session = GameSession(self.cfg, self.root, self.metrics)
        self.addCleanup(self.session._decisions_log.close)
        self.addCleanup(self.session._frames_log.close)
        self.callback = owner(self.cfg, self.root)
        self.addCleanup(self.callback.close)
        self.runner = CodexRunner(self.cfg, self.root, self.session, self.metrics, 'player-fixture',
                                  game_server=build_server(self.session))
        self.available = False
        self.malformed = False
        self.disconnect = False
        self.levels = ['low', 'high']
        self.calls = []
        self.turns = []
        self.first_turn_ack = None
        self.first_turn_error = None
        self.gated_turn_number = 1
        self.resume_catalog_gate = None
        self.runner.rpc.start = AsyncMock()
        self.runner.rpc.close = AsyncMock()
        self.runner.rpc.request = self.request
        self.runner.rpc.reader = asyncio.get_running_loop().create_future()
        browse = patch('orchestrator.model_catalog.load_models', side_effect=AssertionError('unexpected browser catalog'))
        browse.start()
        self.addCleanup(browse.stop)
        self.service = start_in_thread(0, pinned=self.root)
        self.assertIsNotNone(self.service)
        self.addCleanup(self.service.server_close)
        self.addCleanup(self.service.shutdown)

    async def request(self, method, params, **options):
        self.calls.append(method)
        if method == 'thread/start':
            return {'thread': {'id': 'player-thread'}, 'model': self.cfg.model,
                    'reasoningEffort': 'low', 'activePermissionProfile': {'id': params['permissions']}}
        if method == 'model/list':
            self.assertTrue(params['includeHidden'])
            if self.disconnect:
                self.runner.rpc.reader.set_result(None)
                raise ConnectionError('隔离 App Server 断开')
            if self.resume_catalog_gate is not None:
                await self.resume_catalog_gate.wait()
            actual = model(self.cfg.model, hidden=True) if self.available else model('gpt-6.1-sol')
            actual['supportedReasoningEfforts'] = 1 if self.malformed else [
                {'reasoningEffort': value} for value in self.levels]
            return {'data': [actual]}
        if method == 'turn/start':
            self.turns.append(params)
            if len(self.turns) == self.gated_turn_number and self.first_turn_ack is not None:
                await self.first_turn_ack.wait()
                if self.first_turn_error is not None:
                    raise self.first_turn_error
            return {'turn': {'id': f'turn-{len(self.turns)}'}}
        if method == 'turn/interrupt':
            self.runner._event('turn/completed', {'threadId': 'player-thread', 'turn': {'id': params['turnId'], 'status': 'interrupted'}})
            return {}
        raise AssertionError(f'unexpected model RPC {method}')

    async def until(self, predicate):
        async with asyncio.timeout(5):
            while not (value := predicate()):
                await asyncio.sleep(.02)
            return value

    def action(self, ident):
        return next((row for row in self.runner.control.snapshot()['actions'] if row['id'] == ident), None)

    async def post(self, kind, text=''):
        data = json.dumps({'run': str(self.root), 'kind': kind, 'text': text}).encode()
        req = Request(f'http://127.0.0.1:{self.service.server_port}/api/control', data=data,
                      headers={'Content-Type': 'application/json'})
        def send():
            with urlopen(req, timeout=3) as response:
                return json.load(response)['id']
        return await asyncio.to_thread(send)

    async def tool(self, level, *, success=True):
        answer = await self.runner._rpc_request('item/tool/call', {
            'callId': 'effort-' + level, 'threadId': 'player-thread', 'turnId': self.runner.turn_id,
            'tool': 'celeste_set_effort', 'arguments': {'level': level},
        })
        self.assertEqual(answer['success'], success)
        return ' '.join(item.get('text', '') for item in answer['contentItems'])

    async def exercise(self):
        task = asyncio.create_task(self.runner.run())
        async def cancel():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(cancel)
        return task

    def callback_files(self):
        return list((self.root / 'pause_callbacks').glob('*.json'))

    def callback_result(self):
        path = self.root / 'pause_callbacks.jsonl'
        try:
            return next((row for line in path.read_text(encoding='utf-8').splitlines()
                         if (row := json.loads(line)).get('status') == 'succeeded'), None)
        except (OSError, ValueError):
            return None

    async def test_startup_fault_pauses_and_calls_back_before_any_turn(self):
        task = await self.exercise()
        event_files = await self.until(self.callback_files)
        self.assertFalse(task.done())
        self.assertEqual(self.turns, [])
        self.assertTrue(self.runner.control.snapshot()['paused'])
        self.assertEqual(self.metrics.state.status, 'paused')
        self.assertIn(self.cfg.model, self.runner.control.snapshot()['model_catalog_error'])
        self.assertIn('已暂停', self.runner._game_guard())
        event = json.loads(event_files[0].read_text(encoding='utf-8'))
        self.assertEqual((event['kind'], event['category'], event['session_id']),
                         ('error', 'model_catalog', 'player-thread'))
        self.assertEqual((await self.until(self.callback_result))['event_id'], event['event_id'])
        elapsed = self.metrics.elapsed()
        message = await self.post('message', '保留这条排队消息')
        failed = await self.post('resume')
        await self.until(lambda: self.action(failed)['status'] == 'error')
        self.assertEqual(self.metrics.elapsed(), elapsed)
        self.assertEqual(self.turns, [])
        self.assertEqual(len(self.callback_files()), 1)
        self.assertEqual(self.action(message)['status'], 'waiting')
        self.runner.rpc.close.assert_not_awaited()

        self.available = True
        await self.post('resume')
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        self.assertEqual(self.turns[0]['threadId'], 'player-thread')
        self.assertIn('保留这条排队消息', self.turns[0]['input'][0]['text'])
        self.assertEqual(self.metrics.state.model_catalog_error, '')
        self.assertEqual(self.metrics.state.effort_levels, ['low', 'high'])

    async def test_hud_and_agent_use_the_player_catalog_and_only_catalog_fault_pauses(self):
        self.available = True
        await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        invalid = await self.post('effort', 'unsupported')
        await self.until(lambda: self.action(invalid)['status'] == 'error')
        self.assertFalse(self.runner.paused)
        self.assertEqual(self.callback_files(), [])

        self.assertIn('已登记', await self.tool('high'))
        self.assertEqual(self.metrics.state.effort_pending, 'high')
        self.available = False
        self.assertIn('试玩已暂停', await self.tool('low', success=False))
        self.assertTrue(self.runner.paused)
        self.assertEqual(self.metrics.state.effort, 'low')
        self.assertEqual(self.metrics.state.effort_pending, 'high')
        self.assertEqual(len(self.callback_files()), 1)
        self.available = True
        self.levels = ['low']
        await self.post('resume')
        await self.until(lambda: self.runner.turn_id == 'turn-2')
        self.assertIn('turn/interrupt', self.calls)
        self.assertTrue(self.metrics._in_turn)
        self.assertEqual(self.turns[-1]['effort'], 'low')
        self.assertIsNone(self.metrics.state.effort_pending)

    async def test_catalog_pause_suspends_the_preparation_deadline(self):
        (self.root / 'README.md').write_text('required reading\n', encoding='utf-8')
        self.runner.study = KbStudy(self.root, 10, required={'README.md': True})
        self.metrics.playing = self.metrics.kb_done = False
        self.runner._study_deadline = self.metrics.stage_elapsed() + 600
        self.available = True
        await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        self.available = False
        await self.post('effort', 'high')
        await self.until(self.callback_files)
        elapsed = self.metrics.stage_elapsed()
        self.runner._study_deadline = elapsed + .1
        await asyncio.sleep(.25)  # More than the remaining preparation time in wall time.
        self.assertEqual(self.metrics.stage_elapsed(), elapsed)
        self.assertFalse(self.runner.study.forced)
        self.assertFalse(self.metrics.playing)
        self.assertEqual(self.metrics.state.status, 'paused')
        self.available = True
        await self.post('resume')
        await self.until(lambda: self.runner.study.forced)
        self.assertGreaterEqual(self.metrics.state.study_s, elapsed + .1)

    async def test_current_effort_removed_pauses_until_operator_accepts_directory_default(self):
        self.available = True
        await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        self.levels = ['high']
        self.assertIn('缺少当前正在使用的推理档位 low', await self.tool('high', success=False))
        self.assertTrue(self.runner.paused)
        await self.until(self.callback_result)
        self.assertEqual(self.metrics.state.effort, 'low')
        self.assertEqual(len(self.turns), 1)
        await self.post('resume')
        await self.until(lambda: self.runner.turn_id == 'turn-2')
        self.assertEqual(self.metrics.state.effort, 'high')
        self.assertEqual(self.turns[-1]['effort'], 'high')

    async def test_control_state_write_failure_does_not_suppress_the_catalog_callback(self):
        heartbeat = self.runner.control.heartbeat
        failed = []

        def publish(**kwargs):
            if kwargs.get('model_catalog_error') and not failed:
                failed.append(True)
                raise sqlite3.OperationalError('fixture: console database busy')
            return heartbeat(**kwargs)

        with patch.object(self.runner.control, 'heartbeat', publish):
            task = await self.exercise()
            event = await self.until(self.callback_result)
            self.assertTrue(failed)
            self.assertFalse(task.done())
            self.assertTrue(self.runner.paused)
            payload = json.loads(self.callback_files()[0].read_text(encoding='utf-8'))
            self.assertEqual((payload['event_id'], payload['kind']), (event['event_id'], 'error'))
            self.available = True
            await self.post('resume')
            await self.until(lambda: self.runner.turn_id == 'turn-1')

    async def test_check_catches_removed_effort_of_an_unacknowledged_turn(self):
        self.available = True
        self.gated_turn_number = 2
        self.first_turn_ack = asyncio.Event()
        await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        await self.tool('high')
        self.runner._event('turn/completed', {'threadId': 'player-thread', 'turn': {'id': 'turn-1', 'status': 'completed'}})
        await self.until(lambda: len(self.turns) == 2)
        self.levels = ['low']
        action = await self.post('effort', 'low')
        await self.until(lambda: self.action(action)['status'] == 'error')
        self.assertIn('缺少正在启动轮次的推理档位 high', self.runner._game_guard())
        await self.until(self.callback_result)
        self.first_turn_ack.set()
        await self.post('resume')
        await self.until(lambda: self.runner.turn_id == 'turn-3')
        self.assertEqual(self.turns[-1]['effort'], 'low')

    async def test_turn_start_refusal_rechecks_the_catalog_without_a_hud_request(self):
        self.available = True
        self.gated_turn_number = 2
        self.first_turn_ack = asyncio.Event()
        self.first_turn_error = CodexRPCError({'code': -32602, 'message': 'unsupported reasoning effort high'})
        task = await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        await self.tool('high')
        self.levels = ['low']
        self.runner._event('turn/completed', {'threadId': 'player-thread', 'turn': {'id': 'turn-1', 'status': 'completed'}})
        self.first_turn_ack.set()
        await self.until(self.callback_result)
        self.assertFalse(task.done())
        self.assertTrue(self.runner.paused)
        await self.post('resume')
        await self.until(lambda: self.runner.turn_id == 'turn-3')
        self.assertEqual(self.turns[-1]['effort'], 'low')

    async def test_catalog_fault_freezes_budget_before_waiting_for_an_accepted_action(self):
        self.available = True
        task = await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        async with self.runner.action_lock:
            self.malformed = True
            await self.post('effort', 'high')
            await self.until(lambda: self.runner._model_catalog_fault)
            elapsed = self.metrics.elapsed()
            self.cfg.max_minutes = 0
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), .25)
            self.assertEqual(self.metrics.elapsed(), elapsed)
            self.assertEqual(self.callback_files(), [])
        await self.until(self.callback_result)
        self.assertFalse(task.done())
        self.assertEqual(self.metrics.state.status, 'paused')

    async def test_disconnected_catalog_still_calls_back_after_the_accepted_action(self):
        self.available = True
        task = await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        async with self.runner.action_lock:
            self.disconnect = True
            await self.post('effort', 'high')
            await self.until(lambda: self.runner._model_catalog_fault)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), .25)
            self.assertEqual(self.callback_files(), [])

        with self.assertRaisesRegex(ConnectionError, 'app-server 已断开'):
            await asyncio.wait_for(task, 5)
        self.assertTrue(self.runner.retain_on_model_failure)
        event = json.loads(self.callback_files()[0].read_text(encoding='utf-8'))
        self.assertEqual(event['category'], 'model_catalog')
        self.assertEqual((await self.until(self.callback_result))['event_id'], event['event_id'])

    async def test_failed_turn_during_catalog_pause_does_not_end_the_run(self):
        self.available = True
        task = await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        async with self.runner.action_lock:
            self.available = False
            await self.post('effort', 'high')
            await self.until(lambda: self.runner._model_catalog_fault)
            self.runner._event('turn/completed', {'threadId': 'player-thread', 'turn': {'id': 'turn-1', 'status': 'failed',
                                                           'error': {'message': 'context window exceeded'}}})
            await self.until(lambda: not self.runner.turn_active)
            self.assertFalse(task.done())
            self.assertEqual(self.callback_files(), [])
        await self.until(self.callback_result)
        self.assertFalse(task.done())
        self.runner.rpc.close.assert_not_awaited()

    async def test_resume_waits_for_the_original_turn_start_to_acknowledge(self):
        self.available = True
        self.metrics.request_effort('high', 'fixture')
        self.first_turn_ack = asyncio.Event()
        await self.exercise()
        await self.until(lambda: self.turns)
        self.assertIsNone(self.runner.turn_id)
        self.available = False
        await self.post('effort', 'high')
        await self.until(self.callback_result)
        self.available = True
        self.levels = ['low']
        resume = await self.post('resume')
        await self.until(lambda: self.calls.count('model/list') == 3)
        self.assertTrue(self.runner.paused)
        self.assertNotIn('turn/interrupt', self.calls)
        self.available = False
        self.first_turn_ack.set()
        await self.until(lambda: self.action(resume)['status'] == 'error')
        self.assertTrue(self.runner.paused)
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(len(self.callback_files()), 1)
        self.available = True
        await self.post('resume')
        await self.until(lambda: self.runner.turn_id == 'turn-2')
        self.assertEqual(self.calls.count('turn/interrupt'), 1)
        self.assertEqual(self.turns[-1]['threadId'], 'player-thread')
        self.assertEqual([turn['effort'] for turn in self.turns], ['high', 'low'])

    async def test_account_quota_during_catalog_pause_keeps_the_recording_for_resume(self):
        self.available = True
        task = await self.exercise()
        await self.until(lambda: self.runner.turn_id == 'turn-1')
        async with self.runner.action_lock:
            self.available = False
            await self.post('effort', 'high')
            await self.until(lambda: self.runner._model_catalog_fault)
            self.runner._event('turn/completed', {'threadId': 'player-thread', 'turn': {'id': 'turn-1', 'status': 'failed', 'error': {
                'message': 'You’ve hit your usage limit.', 'codexErrorInfo': 'usageLimitExceeded'}}})
            await self.until(lambda: not self.runner.turn_active)
            self.assertFalse(task.done())
            self.assertEqual(self.callback_files(), [])
        self.assertIn('额度用完', await asyncio.wait_for(task, 5))
        self.assertTrue(self.runner.retain_on_model_failure)
        self.assertEqual(len(self.callback_files()), 1)
        await self.until(self.callback_result)

    async def test_turn_start_timeout_during_resume_never_reopens_play(self):
        self.available = True
        self.first_turn_ack = asyncio.Event()
        self.first_turn_error = TimeoutError('隔离启动回执已超时')
        task = await self.exercise()
        await self.until(lambda: self.turns)
        self.available = False
        await self.post('effort', 'high')
        await self.until(self.callback_result)

        self.available = True
        self.resume_catalog_gate = asyncio.Event()
        resume = await self.post('resume')
        await self.until(lambda: self.calls.count('model/list') == 3)
        self.first_turn_ack.set()
        await self.until(lambda: self.runner._run_exiting)
        self.resume_catalog_gate.set()
        with self.assertRaisesRegex(TimeoutError, '隔离启动回执已超时'):
            await asyncio.wait_for(task, 5)
        self.assertTrue(self.runner.paused)
        self.assertTrue(self.runner.retain_on_model_failure)
        self.assertEqual(self.action(resume)['status'], 'error')
