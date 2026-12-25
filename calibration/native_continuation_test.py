"""Exercise the real controller turn adapters without game, OBS, or model credentials."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from orchestrator.agent import ClaudeRunner
from orchestrator.codex_agent import CodexRunner
from orchestrator.codex_goal_continuation import OBJECTIVE, CodexGoalContinuation
from orchestrator.codex_rpc import CodexRPCError
from orchestrator.config import RunConfig
from orchestrator.goals import GoalManager
from orchestrator.metrics import Metrics


class NativeContinuationOptionsTests(unittest.TestCase):
    def test_claude_uses_a_separate_image_only_when_native_continuation_is_enabled(self):
        from orchestrator.run import parse_args
        command = ['orchestrator.run', '--engine', 'claude', '--agent', 'offline-probe', '--save', 'test',
                   '--runtime', 'container']
        with patch.object(sys, 'argv', command):
            ordinary, _ = parse_args()
        with patch.object(sys, 'argv', [*command, '--native-continuation']):
            trial, _ = parse_args()
        self.assertFalse(ordinary.native_continuation)
        self.assertEqual(ordinary.image, 'celeste-agent:0.1')
        self.assertTrue(trial.native_continuation)
        self.assertEqual(trial.image, 'celeste-agent:native-goal-trial')

    def test_claude_trial_never_reuses_an_existing_normal_container(self):
        from orchestrator.container import _run_container_name
        cfg = RunConfig(agent='pilot', save='test', model='fixture', native_continuation=True)
        with patch('orchestrator.container.docker', return_value=SimpleNamespace(stdout='')):
            self.assertEqual(_run_container_name(cfg), 'celeste-native-goal-trial-pilot')
        existing = SimpleNamespace(stdout='celeste-agent-pilot\n')
        active = SimpleNamespace(stdout='PID UID COMMAND\n17 0 sleep\n18 1500 claude\n')
        with patch('orchestrator.container.docker', side_effect=[existing, active]) as docker:
            with self.assertRaisesRegex(RuntimeError, '仍有试玩进程'):
                _run_container_name(cfg)
            self.assertEqual([call.args[0] for call in docker.call_args_list], ['ps', 'top'])


class CodexGoalContinuationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory)
        self.cfg = RunConfig(agent='native-goal', save='test', model='fixture', max_minutes=20, native_continuation=True)
        self.metrics = Metrics(self.path / 'metrics.json', self.cfg.agent, 'fixture', 'medium', self.cfg.budget_seconds)
        self.session = SimpleNamespace(cfg=self.cfg, done=False, workspace=None, goals=GoalManager(self.path),
                                       game_exit_notice=lambda: None)
        self.runner = CodexRunner(self.cfg, self.path, self.session, self.metrics, 'container',
                                  session_id='thread')
        self.runner.fast_mode = self.runner.turn_fast = False
        self.runner.native_goal = self.goal = CodexGoalContinuation(self.runner)
        self.runner.rpc.reader = SimpleNamespace(done=lambda: False)
        self.runner.rpc.request = AsyncMock(side_effect=self.request)
        self.events = []
        self.activation_reply = None
        self.fail_goal_pause = False
        self.activate_starts_turn = True
        self.pause_reply = None
        self.idle_reply = None
        self.next_turn_after_interrupt = None
        self.old_interrupt_late_error = False
        self.failure_at_interrupt = None

    def event(self, method, turn=None, **extra):
        values = {'threadId': 'thread', **extra}
        if turn is not None:
            values['turn'] = {'id': turn, 'status': 'completed'}
        self.runner._event(method, values)

    async def request(self, method, params, **kwargs):
        self.events.append((method, dict(params)))
        if method == 'model/list':
            from calibration.model_catalog_test import model
            return {'data': [model('fixture')]}
        if method == 'turn/interrupt':
            if self.failure_at_interrupt:
                self.runner._event('turn/completed', {'threadId': 'thread', 'turn': {
                    'id': params['turnId'], 'status': 'failed', 'error': self.failure_at_interrupt}})
                return {}
            if self.next_turn_after_interrupt:
                self.event('turn/completed', params['turnId'])
                self.event('turn/started', self.next_turn_after_interrupt)
                self.next_turn_after_interrupt = None
                if self.old_interrupt_late_error:
                    raise CodexRPCError({'message':'old turn is no longer active'})
                return {}
            self.runner._event('turn/completed', {'threadId': 'thread',
                'turn': {'id': params['turnId'], 'status': 'interrupted'}})
            return {}
        if method == 'thread/read':
            if self.idle_reply:
                await self.idle_reply.wait()
            return {'thread': {'status': {'type': 'idle'}}}
        if method == 'thread/goal/set':
            if params['status'] == 'paused' and self.pause_reply:
                await self.pause_reply.wait()
            if params['status'] == 'paused' and self.fail_goal_pause:
                raise CodexRPCError({'message': 'fixture goal pause refused'})
            if params['status'] == 'active':
                self.goal.before_activate()
            snapshot = {'status': params['status'], 'objective': OBJECTIVE}
            self.event('thread/goal/updated', goal=snapshot)
            if params['status'] == 'active':
                if self.activate_starts_turn:
                    self.event('turn/started', 'one')
                if self.activation_reply:
                    await self.activation_reply.wait()
            return {'goal': snapshot}
        raise AssertionError(method)

    async def native(self):
        task = asyncio.create_task(self.goal.run())
        self.addAsyncCleanup(self.stop, task)
        async with asyncio.timeout(3):
            while self.runner.turn_id is None and not task.done():
                await asyncio.sleep(.01)
        self.assertEqual(self.runner.turn_id, 'one')
        return task

    async def stop(self, task):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_native_next_turn_is_adopted_before_tools_and_budget_interrupts_it(self):
        task = await self.native()
        self.metrics.add(tool_calls=1)
        self.event('turn/completed', 'one')
        self.event('turn/started', 'two')
        self.assertEqual(self.runner.turn_id, 'two')
        self.assertEqual(self.runner.turns, 2)
        self.assertEqual(self.runner._tools_before_turn, 1)
        self.assertFalse(self.runner.turn_done.is_set())
        self.cfg.max_minutes = self.metrics.elapsed() / 60
        with patch.object(self.runner, '_request', new_callable=AsyncMock) as dispatch:
            reply = await self.runner._rpc_request('item/tool/call', {'threadId':'thread', 'turnId':'two'})
            self.assertFalse(reply['success'])
            dispatch.assert_not_awaited()
        await asyncio.wait_for(task, 3)
        self.assertTrue(self.runner.wall_budget_expired())
        self.assertEqual(self.runner.turn_result['status'], 'interrupted')
        self.assertEqual([(method, row.get('status')) for method, row in self.events if method != 'thread/read'],
                         [('thread/goal/set', 'active'), ('thread/goal/set', 'paused'), ('turn/interrupt', None)])

    async def test_premature_goal_stop_pauses_and_notifies_once(self):
        from orchestrator.pause_callback import owner
        self.cfg.pause_callback_command = 'exit 0'
        callback = owner(self.cfg, self.path)
        self.addCleanup(callback.close)
        task = await self.native()
        self.event('turn/completed', 'one')
        self.event('thread/goal/updated', goal={'objective': OBJECTIVE, 'status': 'complete'})
        await asyncio.wait_for(task, 3)
        self.assertTrue(self.runner.paused)
        self.assertEqual(self.metrics.state.status, 'paused')
        self.goal.hold('重复报告')
        callback.close()
        events = list((self.path / 'pause_callbacks').glob('*.json'))
        self.assertEqual(len(events), 1)
        event = json.loads(events[0].read_text(encoding='utf-8'))
        self.assertEqual((event['kind'], event['category'], event['session_id']), ('error', 'native_goal', 'thread'))
        self.assertIn('主控尚未核验目标达成', event['reason'])

    async def test_unconfirmed_goal_pause_keeps_ownership_and_closes_transport(self):
        task = await self.native()
        self.fail_goal_pause = True
        self.goal.hold('原生续轮异常')
        with self.assertRaisesRegex(CodexRPCError, 'goal pause refused'):
            await asyncio.wait_for(task, 3)
        self.assertTrue(self.runner.retain_on_model_failure)
        self.assertTrue(self.cfg._keep_frozen)
        self.assertTrue(self.runner.rpc.closing)
        self.assertEqual(sum(p.get('status') == 'paused' for method, p in self.events), 1)

    async def test_pending_map_request_yields_only_after_other_work_stops(self):
        task = await self.native()
        pending = [{'id': 'one', 'name': '入口'}]
        self.session.map_task = SimpleNamespace(pending_requests=lambda: pending)
        self.runner._count_waiting_tool('celeste_request_map_entry')
        self.metrics.add(tool_calls=2)  # 申请之外还做了其他工作
        self.event('turn/completed', 'one')
        self.event('turn/started', 'two')
        self.assertTrue(self.goal.allows_turn_tools())
        self.runner._count_waiting_tool('celeste_observe')
        self.metrics.add(tool_calls=1)
        self.event('turn/completed', 'two')
        self.event('turn/started', 'late')
        self.assertFalse(self.goal.allows_turn_tools())
        async with asyncio.timeout(3):
            while self.metrics.state.status != 'map_wait':
                if task.done():
                    task.result()
                await asyncio.sleep(.01)
        self.assertEqual(self.goal.status, 'paused')
        self.assertIsNotNone(self.runner.pause_at)
        pending.clear()
        self.runner.note_reminders.system_message('map_task_entry:one', '已批准')
        await asyncio.wait_for(task, 3)
        self.assertIsNone(self.runner.pause_at)
        self.assertTrue(self.goal.needs_controller_turn())
        self.assertIn('已批准', self.runner._fresh_notes()[0])

    async def check_error_during_pause(self, error):
        task = await self.native()
        self.idle_reply = asyncio.Event()
        self.runner._model_catalog_fault = self.runner.paused = True
        self.runner._event('turn/completed', {'threadId': 'thread', 'turn': {
            'id': 'one', 'status': 'failed', 'error': error}})
        async with asyncio.timeout(3):
            while not any(method == 'thread/read' for method, _ in self.events):
                await asyncio.sleep(.01)
        with self.assertRaisesRegex(ValueError, '正在结束'):
            await self.runner._resume_control({'id': 1})
        self.assertTrue(self.runner.paused)
        self.idle_reply.set()
        with self.assertRaises(CodexRPCError) as caught:
            await asyncio.wait_for(task, 3)
        self.assertEqual(caught.exception.error, error)
        self.assertEqual(self.goal.status, 'paused')

    async def test_catalog_pause_preserves_native_quota_failure(self):
        await self.check_error_during_pause({'codexErrorInfo': 'usageLimitExceeded'})

    async def test_catalog_pause_preserves_native_login_failure(self):
        await self.check_error_during_pause({'message': 'token_expired'})

    async def test_operator_handoff_propagates_original_turn_failure_and_keeps_message(self):
        task = await self.native()
        self.failure_at_interrupt = {'message': 'model at capacity'}
        self.runner.pending_messages = [{'id': 1, 'text': '下一步'}]
        with self.assertRaisesRegex(CodexRPCError, 'model at capacity'):
            await asyncio.wait_for(task, 3)
        self.assertEqual(self.runner.pending_messages, [{'id': 1, 'text': '下一步'}])
        self.assertFalse(self.runner.turn_active)
        self.assertEqual(self.goal.status, 'paused')

    async def test_operator_message_drains_native_turn_before_controller_handoff(self):
        self.assertTrue(self.runner._can_steer_controls())
        task = await self.native()
        self.assertFalse(self.runner._can_steer_controls())
        async with self.runner.action_lock:
            self.runner.pending_messages = [{'id': 1, 'text': '用户任务更新'}]
            async with asyncio.timeout(3):
                while self.goal.status != 'paused':
                    await asyncio.sleep(.01)
            self.assertFalse(task.done())
            self.assertFalse(self.goal.allows_turn_tools())
            self.assertFalse(any(method == 'turn/interrupt' for method, _ in self.events))
        await asyncio.wait_for(task, 3)
        self.assertEqual(self.runner.pending_messages[0]['text'], '用户任务更新')
        self.assertTrue(self.runner._can_steer_controls())
        self.runner._model_catalog_fault = True
        self.assertFalse(self.runner._can_steer_controls())
        self.assertEqual(self.runner.turns, 1)
        self.assertFalse(self.runner.turn_active)
        self.assertEqual(self.runner.turn_result['status'], 'interrupted')

    async def test_budget_interrupts_native_turn_even_with_a_delayed_activation_receipt(self):
        self.activation_reply = asyncio.Event()
        task = await self.native()
        self.cfg.max_minutes = self.metrics.elapsed() / 60
        await asyncio.wait_for(task, .9)
        self.assertFalse(self.activation_reply.is_set())
        self.assertEqual(self.runner.turn_result['status'], 'interrupted')

    async def test_budget_still_interrupts_when_the_goal_pause_rpc_is_rejected(self):
        task = await self.native()
        self.fail_goal_pause = True
        self.cfg.max_minutes = self.metrics.elapsed() / 60
        with self.assertRaisesRegex(CodexRPCError, 'goal pause refused'):
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.runner.turn_result['status'], 'interrupted')
        self.assertTrue(self.runner.rpc.closing)

    async def test_deadline_closes_the_owned_transport_if_goal_cannot_be_paused_before_the_first_turn(self):
        self.activate_starts_turn = False
        self.fail_goal_pause = True
        task = asyncio.create_task(self.goal.run())
        self.addAsyncCleanup(self.stop, task)
        async with asyncio.timeout(2):
            while not self.goal.activation_sent:
                await asyncio.sleep(.01)
        self.cfg.max_minutes = self.metrics.elapsed() / 60
        with self.assertRaisesRegex(CodexRPCError, 'goal pause refused'):
            await asyncio.wait_for(task, 1)
        self.assertTrue(self.runner.rpc.closing)
        self.assertTrue(self.runner.retain_on_model_failure)

    async def test_budget_confirms_the_old_turn_even_when_a_late_turn_starts_in_the_same_read_batch(self):
        self.pause_reply = asyncio.Event()
        self.next_turn_after_interrupt = 'late-two'
        task = await self.native()
        self.cfg.max_minutes = self.metrics.elapsed() / 60
        async with asyncio.timeout(2):
            while len([row for method, row in self.events if method == 'turn/interrupt']) < 2:
                await asyncio.sleep(.01)
        interrupted = [row['turnId'] for method, row in self.events if method == 'turn/interrupt']
        self.assertEqual(interrupted, ['one', 'late-two'])
        self.assertEqual(self.runner.turn_result, {'id':'late-two', 'status':'interrupted'})
        self.pause_reply.set()
        await asyncio.wait_for(task, 1)

    async def test_operator_handoff_accepts_the_old_terminal_even_if_interrupt_reply_is_late(self):
        self.next_turn_after_interrupt = 'late-two'
        self.old_interrupt_late_error = True
        task = await self.native()
        self.runner.pending_messages = [{'id':3, 'text':'修改目标'}]
        await asyncio.wait_for(task, 1)
        interrupted = [row['turnId'] for method, row in self.events if method == 'turn/interrupt']
        self.assertEqual(interrupted, ['one', 'late-two'])
        self.assertEqual(self.runner.turn_result, {'id':'late-two', 'status':'interrupted'})
        self.assertEqual(self.runner.pending_messages[0]['id'], 3)

    async def test_budget_interrupts_even_while_user_handoff_waits_for_the_action_lock(self):
        task = await self.native()
        async with self.runner.action_lock:
            self.runner.pending_messages = [{'id': 1, 'text': '用户任务更新'}]
            async with asyncio.timeout(3):
                while self.goal.status != 'paused':
                    await asyncio.sleep(.01)
            self.cfg.max_minutes = self.metrics.elapsed() / 60
            await asyncio.wait_for(task, .9)
            self.assertEqual(self.runner.turn_result['status'], 'interrupted')
            self.assertEqual(self.runner.pending_messages[0]['id'], 1)

    async def test_budget_interrupts_a_late_turn_before_the_goal_pause_reply(self):
        self.activate_starts_turn = False
        self.pause_reply = asyncio.Event()
        task = asyncio.create_task(self.goal.run())
        self.addAsyncCleanup(self.stop, task)
        async with asyncio.timeout(2):
            while not self.goal.activation_sent:
                await asyncio.sleep(.01)
            self.cfg.max_minutes = self.metrics.elapsed() / 60
            while not any(row.get('status') == 'paused' for _, row in self.events):
                await asyncio.sleep(.01)
            self.event('turn/started', 'late')
            while not self.runner.turn_done.is_set():
                await asyncio.sleep(.01)
        self.assertEqual(self.runner.turn_result, {'id':'late', 'status':'interrupted'})
        self.assertFalse(task.done())
        self.fail_goal_pause = True
        self.pause_reply.set()
        with self.assertRaisesRegex(CodexRPCError, 'goal pause refused'):
            await asyncio.wait_for(task, 1)

    async def test_budget_interrupts_a_late_turn_while_the_thread_idle_snapshot_is_pending(self):
        self.activate_starts_turn = False
        self.idle_reply = asyncio.Event()
        task = asyncio.create_task(self.goal.run())
        self.addAsyncCleanup(self.stop, task)
        async with asyncio.timeout(2):
            while not self.goal.activation_sent:
                await asyncio.sleep(.01)
            self.cfg.max_minutes = self.metrics.elapsed() / 60
            while not any(method == 'thread/read' for method, _ in self.events):
                await asyncio.sleep(.01)
            self.event('turn/started', 'late')
            while not self.runner.turn_done.is_set():
                await asyncio.sleep(.01)
        self.assertEqual(self.runner.turn_result, {'id':'late', 'status':'interrupted'})
        self.assertFalse(task.done())
        self.idle_reply.set()
        await asyncio.wait_for(task, 1)

    async def test_turn_admitted_by_codex_just_before_pause_never_executes_a_tool(self):
        task = await self.native()
        async with self.runner.action_lock:
            self.runner.pending_messages = [{'id': 2, 'text': '请切到新任务'}]
            async with asyncio.timeout(3):
                while self.goal.armed:
                    await asyncio.sleep(.01)
            self.event('turn/completed', 'one')
            self.event('turn/started', 'pre-admitted-two')
            self.assertEqual(self.runner.turn_id, 'pre-admitted-two')
            with patch.object(self.runner, '_request', new_callable=AsyncMock) as dispatch:
                result = await self.runner._rpc_request('item/tool/call', {'threadId':'thread', 'turnId':'pre-admitted-two'})
                self.assertFalse(result['success'])
                dispatch.assert_not_awaited()
        await asyncio.wait_for(task, 3)
        self.assertEqual(self.runner.turn_result['status'], 'interrupted')
        self.assertEqual(self.runner.pending_messages[0]['id'], 2)

    async def test_cold_active_goal_prevents_automatic_resume(self):
        self.runner.rpc.request = AsyncMock(return_value={'goal': {'status':'active', 'objective':OBJECTIVE}})
        with self.assertRaisesRegex(RuntimeError, '活动的原生 Goal'):
            await self.goal.read_before_resume('thread')
        self.runner.rpc.request.assert_awaited_once_with('thread/goal/get', {'threadId':'thread'}, timeout=5)

    async def test_room_for_next_native_turn_inherits_the_controller_service_tier(self):
        self.runner.fast_mode = True
        self.assertEqual(self.runner._controller_turn_params('已核对的首轮', 'high')['serviceTier'], 'priority')
        self.runner.fast_mode = False
        self.assertEqual(self.runner._controller_turn_params('下一次手动轮', 'medium')['serviceTier'], 'default')
        self.runner.native_goal = None
        self.assertNotIn('serviceTier', self.runner._controller_turn_params('普通续轮', 'medium'))

    async def test_missing_source_thread_keeps_the_normal_container_recovery_instructions(self):
        self.runner.rpc.request = AsyncMock(side_effect=CodexRPCError({'message':'thread not found'}))
        with self.assertRaisesRegex(RuntimeError, 'import-session'):
            await self.runner._resume_thread({'threadId':'thread'})


class ClaudeStopContinuationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory)
        self.cfg = RunConfig(agent='native-stop', save='test', model='fixture', max_minutes=20, native_continuation=True)
        self.metrics = Metrics(self.path / 'metrics.json', self.cfg.agent, 'fixture', 'medium', self.cfg.budget_seconds)
        self.session = SimpleNamespace(cfg=self.cfg, done=False, workspace=None, goals=GoalManager(self.path),
                                       game_exit_notice=lambda: None)
        self.runner = ClaudeRunner(self.cfg, self.path, self.session, self.metrics, 'fake-model-token', 'container')
        self.addCleanup(self.runner.close_events)
        self.runner._native_stop_epoch = 'test-generation'
        self.runner.turn_active, self.runner.turn_id, self.runner.turns = True, '1', 1
        self.metrics.turn_begin(runtime='claude')
        self.identity = {'epoch':'test-generation', 'session_id':self.runner.session_id}

    async def request(self, ident, **overrides):
        return await self.session.workspace_stop_hook({**self.identity, 'request_id': f'{ident:032x}', **overrides})

    def hook_event(self, subtype, ident, **fields):
        self.runner._native_stop_event({'subtype':subtype, 'hook_id':ident, 'hook_event':'Stop',
                                        'session_id':self.runner.session_id, **fields})

    async def test_hook_continues_only_once_and_acknowledges_the_actual_native_model_start(self):
        self.metrics.add(tool_calls=1)
        self.hook_event('hook_started', 'stop-one')
        authorization = await self.request(1)
        self.assertTrue(authorization['continue'])
        self.assertFalse((await self.request(1))['continue'])
        self.assertFalse((await self.request(2))['continue'])  # A single Stop cannot be claimed twice.
        self.assertFalse(self.runner._native_stop_pending)  # The HTTP request does not prove delivery.
        stdout = json.dumps({'decision':'block', 'reason':authorization['reason']})
        self.hook_event('hook_response', 'stop-one', outcome='success', stdout=stdout)
        self.assertTrue(self.runner._native_stop_pending)
        self.assertEqual(self.runner.turns, 1)
        with patch.object(self.runner, '_check_reply_model'):
            self.runner._handle({'type':'stream_event', 'event':{'type':'message_start',
                'message':{'id':'native-next', 'model':'fixture', 'usage':{}}}})
        self.assertEqual(self.runner.turns, 2)
        self.assertEqual(self.runner._tools_before_turn, 1)
        self.assertFalse(self.runner._native_stop_pending)
        self.runner.pending_messages = [{'id': 8, 'text': '用户输入'}]
        self.hook_event('hook_started', 'stop-two')
        self.assertFalse((await self.request(3))['continue'])
        self.assertEqual(self.runner.pending_messages[0]['id'], 8)

    async def test_stop_yields_for_a_map_decision_or_a_queued_note(self):
        pending = [{'id': 'one', 'name': '入口'}]
        self.session.map_task = SimpleNamespace(pending_requests=lambda: pending)
        self.runner._count_waiting_tool('mcp__celeste__request_map_entry')
        self.metrics.add(tool_calls=1)
        self.hook_event('hook_started', 'map')
        self.assertFalse((await self.request(1))['continue'])
        pending.clear()
        self.runner.note_reminders.system_message('map_task_entry:one', '已批准')
        self.hook_event('hook_started', 'decision')
        self.assertFalse((await self.request(2))['continue'])
        self.assertIn('已批准', self.runner.note_reminders.take())
        self.runner.note_reminders.user_message(42, '下一轮看看')
        self.hook_event('hook_started', 'note')
        self.assertFalse((await self.request(3))['continue'])
        self.assertIn('下一轮看看', self.runner.note_reminders.take())

    async def test_failed_or_different_stop_receipt_does_not_create_a_model_turn(self):
        self.hook_event('hook_started', 'actual-stop')
        self.assertTrue((await self.request(1))['continue'])
        self.hook_event('hook_response', 'different-stop', outcome='success', stdout='{}')
        self.assertFalse(self.runner._native_stop_pending)
        self.hook_event('hook_response', 'actual-stop', outcome='success', stdout='')
        self.assertFalse(self.runner._native_stop_pending)
        self.assertEqual(self.runner.turns, 1)

    async def test_deferred_notice_does_not_close_tools_for_an_already_admitted_native_turn(self):
        self.hook_event('hook_started', 'stop-one')
        authorization = await self.request(1)
        self.assertTrue(authorization['continue'])
        self.runner.pending_messages = [{'id':3, 'next_turn':True, 'text':'下一轮生效的设置'}]
        stdout = json.dumps({'decision':'block', 'reason':authorization['reason']})
        self.hook_event('hook_response', 'stop-one', outcome='success', stdout=stdout)
        with patch.object(self.runner, '_check_reply_model'):
            self.runner._handle({'type':'stream_event', 'event':{'type':'message_start',
                'message':{'id':'native-next', 'model':'fixture', 'usage':{}}}})
        self.assertTrue(self.runner._native_stop_turn_allowed)
        self.hook_event('hook_started', 'stop-two')
        self.assertFalse((await self.request(2))['continue'])

    async def test_stale_owner_pause_and_deadline_close_hook_and_game_gate(self):
        self.hook_event('hook_started', 'stop-one')
        self.assertFalse((await self.request(1, epoch='previous-process'))['continue'])
        self.assertFalse((await self.request(1, session_id='another-thread'))['continue'])
        self.runner.paused = True
        self.assertFalse((await self.request(2))['continue'])
        self.runner.paused = False
        self.cfg.max_minutes = self.metrics.elapsed() / 60
        self.hook_event('hook_response', 'stop-one', outcome='success', stdout='')
        self.hook_event('hook_started', 'stop-two')
        self.assertFalse((await self.request(3))['continue'])
        self.assertTrue(self.session.wall_budget_expired())
        self.assertIn('预算', self.runner._tool_guard('act'))
        self.assertEqual(self.runner.turns, 1)

    async def test_stop_request_that_arrives_before_the_hook_started_event_still_continues(self):
        # 钩子的请求可能比主控读到输出流里的 hook_started 早到；晚 0.9 秒到也要接上原生续轮。
        authorization = asyncio.create_task(self.request(1))
        await asyncio.sleep(.9)
        self.hook_event('hook_started', 'late-stop')
        self.assertTrue((await authorization)['continue'])

    async def test_stop_hook_that_reached_the_controller_is_not_reported_as_missing(self):
        # hook_started 一直没读到时拒绝续轮即可；钩子已连上主控，不能以"没有连上主控"暂停试玩。
        paused = []
        with patch.object(type(self.runner), '_play_can_start_turn', return_value=True), \
             patch.object(self.runner, '_agent_pause', side_effect=lambda *args, **kwargs: paused.append(args)):
            self.assertFalse((await self.request(1))['continue'])
            self.runner._handle({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '', 'usage': {}})
        self.assertEqual(paused, [])
