"""消息投递、暂停在途动作与恢复的契约验收，不连接游戏或模型。"""
import asyncio
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp.types import CallToolResult
from calibration.model_catalog_test import model as catalog_model
from orchestrator.control import RunControl
from orchestrator.codex_agent import CodexRunner
from orchestrator.config import RunConfig
from orchestrator.metrics import Metrics
from overlay.server import make_handler


class ControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = RunConfig(agent="control-test", save="test", model="model", live=True)
        self.metrics = Metrics(self.root / "metrics.json", "control-test", "model", "medium", 600)
        self.server = SimpleNamespace(call_tool=AsyncMock(return_value=CallToolResult(content=[])))
        from orchestrator.goals import GoalManager
        session = SimpleNamespace(cfg=self.cfg, metrics=self.metrics, workspace=None, done=False,
                                  goals=GoalManager(self.root), goal_values=lambda: {})
        self.runner = CodexRunner(self.cfg, self.root, session, self.metrics, "container", game_server=self.server)
        self.runner.session_id = "thread"
        self.runner.turn_id = "turn"
        self.runner.turn_active = True
        self.effort_levels = ['low', 'medium', 'high']
        async def request(method, params, **options):
            if method == 'model/list':
                return {'data': [catalog_model(self.metrics.state.model, supportedReasoningEfforts=[
                    {'reasoningEffort': effort} for effort in self.effort_levels])]}
            return {}
        self.runner.rpc.request = AsyncMock(side_effect=request)
        self.task = None

    async def asyncTearDown(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.temp.cleanup()

    async def wait_for(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(.02)

    async def test_idle_effort_change_reads_catalog_without_starting_a_turn(self):
        self.runner.turn_active=False;self.runner.turn_id=None
        self.runner.control.enqueue('effort','high')
        self.task=asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda:self.runner.manual_effort=='high')
        self.assertEqual(self.metrics.state.effort,'medium')
        self.assertEqual(self.metrics.state.effort_pending,'high')
        self.assertEqual(RunControl(self.root).effort_preference(),'high')
        self.assertEqual([call.args[0] for call in self.runner.rpc.request.await_args_list], ['model/list'])
        self.runner._record_turn_effort('high','high')
        self.assertEqual(self.metrics.state.effort,'high')
        self.assertIsNone(self.metrics.state.effort_pending)

    async def test_budget_reset_while_paused_keeps_elapsed_and_is_inherited_on_resume(self):
        from orchestrator.run import load_previous
        from orchestrator.session_store import write_json
        self.metrics.restore({'elapsed_s': 1800}, 'fixture')
        self.metrics.pause(status='paused')
        self.runner.paused = True
        elapsed = self.metrics.elapsed()
        write_json(self.root/'run_state.json', {'max_minutes': self.cfg.max_minutes})
        self.metrics.track_wall_budget(self.runner._play_budget_remaining)
        self.runner.control.heartbeat(wall_budget_control=True)
        ident = self.runner.control.enqueue('wall_budget', '600')
        original = self.runner.control.pending()[0]
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: not self.runner.control.pending())
        state = self.runner.control.snapshot()
        receipt = next(row for row in state['actions'] if row['id'] == ident)
        self.assertEqual(receipt['status'], 'submitted')
        self.assertTrue(state['wall_budget_control'])
        self.assertTrue(state['paused'])
        self.assertEqual(self.metrics.elapsed(), elapsed)
        self.assertAlmostEqual(self.metrics.snapshot()['wall_budget_remaining_s'], 36000)
        self.assertAlmostEqual(self.cfg.budget_seconds, elapsed + 36000)
        self.runner._adjust_wall_budget(original)
        self.assertAlmostEqual(load_previous(str(self.root))['state']['max_minutes'], self.cfg.max_minutes)
        self.runner.rpc.request.assert_not_called()

    async def test_active_budget_can_shrink_but_expired_run_rejects_further_changes(self):
        self.runner.control.heartbeat(wall_budget_control=True)
        ident = self.runner.control.enqueue('wall_budget', '2.5')
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: not self.runner.control.pending())
        self.assertAlmostEqual(self.runner._play_budget_remaining(), 150, delta=1)
        old_limit = self.cfg.max_minutes
        self.runner._budget_expired = True
        refused = self.runner.control.enqueue('wall_budget', '600')
        await self.wait_for(lambda: not self.runner.control.pending())
        statuses = {row['id']: row['status'] for row in self.runner.control.snapshot()['actions']}
        self.assertEqual(statuses, {ident: 'submitted', refused: 'error'})
        self.assertEqual(self.runner.control.wall_budget_preference(), old_limit)
        self.assertEqual(self.cfg.max_minutes, old_limit)
        self.runner.rpc.request.assert_not_called()

    def test_paused_budget_snapshot_is_retried_after_a_sharing_violation(self):
        self.metrics.pause(status='paused')
        self.runner.paused = True
        self.metrics.track_wall_budget(self.runner._play_budget_remaining)
        self.runner.control.heartbeat(wall_budget_control=True)
        self.runner.control.enqueue('wall_budget', '600')
        action = self.runner.control.pending()[0]
        path = self.root/'metrics.json'
        before = json.loads(path.read_text(encoding='utf-8'))['wall_budget_remaining_s']
        with patch('orchestrator.metrics.os.replace', side_effect=PermissionError), patch('orchestrator.metrics.time.sleep'):
            self.runner._adjust_wall_budget(action)
        self.assertAlmostEqual(self.runner._play_budget_remaining(), 36000)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['wall_budget_remaining_s'], before)
        self.metrics.refresh_wall_budget()
        self.assertAlmostEqual(json.loads(path.read_text(encoding='utf-8'))['wall_budget_remaining_s'], 36000)

    def test_explicit_resume_budget_bypasses_an_unreadable_preference(self):
        from orchestrator.run import parse_args
        from orchestrator.session_store import write_json

        write_json(self.root/'run_state.json', {'agent': self.cfg.agent, 'save': self.cfg.save,
                                               'max_minutes': self.cfg.max_minutes, 'sim': False,
                                               'all_chapters': [1], 'recording_mode': self.cfg.recording_mode})
        with self.runner.control._db() as db:
            db.execute("INSERT INTO preferences VALUES('wall_budget', 'null')")
        argv = ['run', '--agent', 'control-test', '--save', 'test', '--runtime', 'host', '--resume', str(self.root)]
        with patch('sys.argv', argv), self.assertRaisesRegex(SystemExit, '--max-minutes'):
            parse_args()
        with patch('sys.argv', [*argv, '--max-minutes=123']):
            resumed, _ = parse_args()
        self.assertEqual(resumed.max_minutes, 123)

    def test_wall_budget_rejects_invalid_minutes_before_enqueue(self):
        for value in ('0', '-5', 'nan', 'inf', '10000000', '', True, '1e-30'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '分钟'):
                self.runner.control.enqueue('wall_budget', value)
        self.assertEqual(self.runner.control.pending(), [])

    async def test_wall_budget_retries_a_busy_sqlite_writer_without_blocking_the_controller(self):
        control = self.runner.control
        control.heartbeat()
        with self.assertRaisesRegex(ValueError, '当前主控'):
            control.enqueue('wall_budget', '600')
        control.heartbeat(wall_budget_control=True)
        ident = control.enqueue('wall_budget', '600')
        with control._db() as other:
            other.execute('BEGIN IMMEDIATE')
            before = time.monotonic()
            self.task = asyncio.create_task(self.runner._controls())
            await asyncio.sleep(.15)
            self.assertLess(time.monotonic() - before, 2)
            self.assertEqual(control.pending()[0]['id'], ident)
            self.assertIsNone(control.wall_budget_preference())
        await self.wait_for(lambda: not control.pending())
        self.assertEqual(control.snapshot()['actions'][0]['status'], 'submitted')
        self.assertEqual(control.wall_budget_preference(), self.cfg.max_minutes)
        self.assertAlmostEqual(self.runner._play_budget_remaining(), 36000, delta=1)

    async def test_free_roam_rejects_auto_mode_without_changing_config_or_preferences(self):
        self.cfg.play_scope = 'visited'
        self.cfg.completion_policy = 'continue'
        self.cfg.cutscene_mode = 'agent'
        self.runner.turn_active = False
        self.runner.turn_id = None
        self.runner.control.set_cutscene_mode('agent')
        self.runner.session = SimpleNamespace(done=False, cutscene_tool=True, cfg=self.cfg,
            goals=SimpleNamespace(check=lambda values: False, snapshot=lambda: None), goal_values=lambda: {})
        ident = self.runner.control.enqueue('cutscene_mode', 'auto')
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: not self.runner.control.pending())
        row = next(r for r in self.runner.control.snapshot()['actions'] if r['id'] == ident)
        self.assertEqual(row['status'], 'error')
        self.assertIn('自由探索', row['detail'])
        self.assertEqual(self.cfg.cutscene_mode, 'agent')
        self.assertEqual(self.runner.control.cutscene_preference(), 'agent')

    async def test_codex_catalog_effort_is_not_blocked_by_shared_controls(self):
        self.runner.turn_active=False;self.runner.turn_id=None
        self.effort_levels = ['medium', 'minimal', 'ultra']
        self.runner.control.enqueue('effort','ultra')
        self.task=asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda:self.runner.manual_effort=='ultra')
        self.assertEqual(self.metrics.state.effort_pending,'ultra')
        self.assertEqual(RunControl(self.root).effort_preference(),'ultra')
        self.assertEqual([call.args[0] for call in self.runner.rpc.request.await_args_list], ['model/list'])

    async def test_active_effort_change_steers_without_interrupting_or_waiting_for_action(self):
        async with self.runner.action_lock:
            self.runner.control.enqueue('effort','low')
            self.task=asyncio.create_task(self.runner._controls())
            await self.wait_for(lambda:any(call.args[0] == 'turn/steer' for call in self.runner.rpc.request.await_args_list))
        self.assertEqual(self.runner.rpc.request.await_args.args[0],'turn/steer')
        self.assertFalse(self.runner.paused)
        self.assertNotIn('turn/interrupt',[call.args[0] for call in self.runner.rpc.request.await_args_list])
        self.assertEqual(self.metrics.state.effort,'medium')
        self.assertEqual(self.metrics.state.effort_pending,'low')

    async def test_single_agent_ultra_alias_preserves_effective_effort(self):
        self.runner.turn_active = False
        self.runner.turn_id = None
        self.metrics.update(model='gpt-6.2-astra', effort='xhigh')
        self.runner.control.enqueue('effort', 'ultra')
        self.effort_levels = ['xhigh', 'max', 'ultra']
        self.assertEqual(await self.runner._agent_effort_policy('ultra'), 'xhigh')
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: self.runner.control.effort_preference() == 'xhigh')
        self.assertEqual(self.runner.manual_effort, 'xhigh')
        self.assertIsNone(self.metrics.state.effort_pending)
        self.assertEqual([call.args[0] for call in self.runner.rpc.request.await_args_list], ['model/list', 'model/list'])

    async def test_manual_effort_blocks_agent_changes_until_auto_is_restored(self):
        self.runner.manual_effort='high';self.runner.control.set_effort('high')
        denied=await self.runner._request('item/tool/call',{'tool':'celeste_set_effort','arguments':{'level':'low'}})
        self.assertFalse(denied['success']);self.server.call_tool.assert_not_called()
        self.runner.turn_active=False;self.runner.turn_id=None
        self.runner.control.enqueue('effort','auto')
        self.task=asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda:self.runner.manual_effort is None)
        self.assertIsNone(self.runner.control.effort_preference())
        allowed=await self.runner._request('item/tool/call',{'tool':'celeste_set_effort','arguments':{'level':'low'}})
        self.assertTrue(allowed['success'])

    async def test_new_manual_choice_survives_inflight_turn_start(self):
        self.metrics.update(effort='high');self.runner.manual_effort='high'
        self.metrics.request_effort(None)
        self.runner._record_turn_effort('low','low')
        self.assertEqual(self.metrics.state.effort,'low')
        self.assertEqual(self.metrics.state.effort_pending,'high')

    async def test_pause_waits_for_inflight_action_and_blocks_next_action(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def action(*args):
            entered.set()
            await release.wait()
            return CallToolResult(content=[])
        self.server.call_tool.side_effect = action
        first = asyncio.create_task(self.runner._request("item/tool/call", {"tool": "celeste_act", "arguments": {}}))
        await asyncio.wait_for(entered.wait(), 3)
        ident = self.runner.control.enqueue("pause")
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: self.runner.paused)
        self.assertEqual(self.runner.control.pending()[0]["id"], ident)
        denied = await self.runner._request("item/tool/call", {"tool": "celeste_act", "arguments": {}})
        self.assertFalse(denied["success"])
        self.assertEqual(self.server.call_tool.call_count, 1)
        release.set()
        await first
        await self.wait_for(lambda: not self.runner.control.pending())
        self.assertTrue(self.runner.control.snapshot()["paused"])
        self.assertEqual(self.metrics.state.status, "paused")

    async def test_user_message_steers_same_thread_while_paused(self):
        self.runner.paused = True
        self.runner.control.enqueue("message", "解释一下你卡在哪里")
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: self.runner.control.snapshot()["messages"][0]["status"] == "submitted")
        call = self.runner.rpc.request.call_args
        self.assertEqual(call.args[0], "turn/steer")
        self.assertEqual(call.args[1]["threadId"], "thread")
        self.assertEqual(call.args[1]["expectedTurnId"], "turn")
        self.assertIn("解释一下", call.args[1]["input"][0]["text"])
        self.assertIn(self.runner._paused_notice(), call.args[1]["input"][0]["text"])
        self.assertIn('可以编辑工作区文件', call.args[1]["input"][0]["text"])
        self.assertIn('工作区程序可按要求运行', call.args[1]["input"][0]["text"])
        self.server.call_tool.assert_not_called()

    async def test_resume_does_not_count_as_quota_wait(self):
        self.runner.paused = True
        self.runner.pause_at = __import__('time').monotonic()
        self.metrics.pause()
        self.runner.control.enqueue("resume")
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: not self.runner.paused)
        self.assertEqual(self.metrics.state.quota_waits, 0)
        self.assertEqual(self.metrics.state.waited_s, 0)

    async def test_chat_only_cannot_resume_or_access_game(self):
        self.runner.chat_only = True
        self.runner.paused = True
        self.runner.control.enqueue("resume")
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: not self.runner.control.pending())
        self.assertTrue(self.runner.paused)
        self.assertEqual(self.runner.control.snapshot()["actions"][0]["status"], "error")
        for name in ("celeste_act", "celeste_observe"):
            result = await self.runner._request("item/tool/call", {"tool": name, "arguments": {}})
            self.assertFalse(result["success"])
            self.assertIn("聊天阶段", result["contentItems"][0]["text"])
        from orchestrator.codex_native import native_tool_hook
        self.metrics.update(tool_calls=0)
        allowed = await native_tool_hook(self.runner, {'token':self.runner.native_token,
            'hook_event_name':'PreToolUse', 'tool_name':'Bash', 'tool_use_id':'chat-plan',
            'session_id':'thread', 'turn_id':'turn', 'tool_input':{'command':'python planner.py'}})
        self.assertEqual(allowed['decision'], 'allow')
        from orchestrator.codex_native import finish_native_tools
        finish_native_tools(self.runner)
        self.assertFalse(self.metrics.tools_running)
        self.server.call_tool.assert_not_called()

    async def test_fast_toggle_persists_without_interrupting_active_reply(self):
        self.runner.fast_mode = False
        self.runner.turn_fast = False
        self.runner.control.enqueue("fast", "on")
        self.task = asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda: not self.runner.control.pending())
        self.assertTrue(self.runner.fast_mode)
        self.assertTrue(RunControl(self.root).fast_preference())
        self.assertTrue(self.runner.control.snapshot()["fast_pending"])
        self.assertEqual(self.runner.rpc.request.await_args.args[0],'turn/steer')
        self.assertNotIn('turn/interrupt',[call.args[0] for call in self.runner.rpc.request.await_args_list])
        with self.assertRaises(ValueError):
            self.runner.control.enqueue("fast", "unexpected")

    async def test_fast_change_does_not_wait_for_action_lock_and_pending_clears_next_turn(self):
        self.runner.fast_mode=False;self.runner.turn_fast=False
        async with self.runner.action_lock:
            self.runner.control.enqueue('fast','on')
            self.task=asyncio.create_task(self.runner._controls())
            await self.wait_for(lambda:self.runner.rpc.request.await_count==1)
        self.assertEqual(self.runner.rpc.request.await_args.args[0],'turn/steer')
        self.runner.turn_fast=True;self.runner.turn_id='next-turn'
        await self.wait_for(lambda:not self.runner.control.snapshot().get('fast_pending'))
        self.assertEqual(self.runner.rpc.request.await_count,1)

    async def test_fast_off_requests_natural_turn_end_and_deduplicates(self):
        self.runner.fast_mode=True;self.runner.turn_fast=True
        self.runner.control.enqueue('fast','off')
        self.task=asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda:self.runner.rpc.request.await_count==1)
        self.assertFalse(self.runner.fast_mode)
        self.assertTrue(self.runner.control.snapshot()['fast_pending'])
        await self.runner._yield_for_fast_change()
        self.assertEqual(self.runner.rpc.request.await_count,1)
        self.assertEqual(self.runner.rpc.request.await_args.args[0],'turn/steer')
        self.runner.turn_fast=False;self.runner.turn_id='next-turn'
        await self.wait_for(lambda:not self.runner.control.snapshot().get('fast_pending'))

    async def test_fast_changed_during_turn_start_steers_after_acknowledgment(self):
        self.runner.fast_mode=False;self.runner.turn_fast=False;self.runner.turn_id=None
        self.runner.control.enqueue('fast','on')
        self.task=asyncio.create_task(self.runner._controls())
        await self.wait_for(lambda:not self.runner.control.pending())
        self.runner.rpc.request.assert_not_called()
        self.runner.turn_id='acknowledged-turn'
        await self.wait_for(lambda:self.runner.rpc.request.await_count==1)
        self.assertEqual(self.runner.rpc.request.await_args.args[1]['expectedTurnId'],'acknowledged-turn')

    async def test_fast_notice_states_pause_setting_in_words(self):
        self.runner.fast_mode=True;self.runner.turn_fast=False
        for paused,expected in ((False,'当前试玩设置：运行。'),(True,'当前试玩设置：暂停。')):
            with self.subTest(paused=paused):
                self.runner.paused=paused;self.runner.turn_id=f'turn-{paused}'
                await self.runner._yield_for_fast_change()
                text=self.runner.rpc.request.await_args.args[1]['input'][0]['text']
                self.assertIn('用户更新了 Fast 设置：开启',text)
                self.assertIn(expected,text)
                self.assertNotIn('True',text);self.assertNotIn('False',text)

    def test_disconnected_controller_never_reports_fast_pending(self):
        self.runner.control.heartbeat(stopped=True,fast_pending=True,fast=False)
        self.assertFalse(self.runner.control.snapshot()['fast_pending'])

    def test_wake_requires_finished_native_run(self):
        from orchestrator.chat import can_wake
        self.assertFalse(can_wake(self.root))
        (self.root / "run_state.json").write_text(json.dumps({"engine":"codex", "session_id":"thread"}), encoding='utf-8')
        (self.root / "summary.json").write_text(json.dumps({"completed":False}), encoding='utf-8')
        self.assertFalse(can_wake(self.root))
        (self.root / "summary.json").write_text(json.dumps({"completed":True}), encoding='utf-8')
        self.assertTrue(can_wake(self.root))

    def test_hud_can_wake_after_wall_budget_expires(self):
        (self.root / 'run_state.json').write_text(json.dumps({'engine': 'codex', 'session_id': 'thread'}), encoding='utf-8')
        (self.root / 'summary.json').write_text(json.dumps({
            'status': 'stopped', 'completed': False, 'user_stopped': False, 'game_released': True,
            'retained_for_resume': False, 'wall_budget_remaining_s': 0,
        }), encoding='utf-8')
        http = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.root))
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = f'http://127.0.0.1:{http.server_port}/api/control'
        try:
            with opener.open(url) as response:
                state = json.load(response)
            self.assertFalse(state['control']['connected'])
            self.assertTrue(state['can_wake'])
            post = urllib.request.Request(url, data=json.dumps({'run': str(self.root), 'kind': 'wake'}).encode(),
                                          headers={'Content-Type': 'application/json'})
            with patch('orchestrator.background.launch', return_value=(self.root / 'chat-host', {})) as launch:
                with opener.open(post) as response:
                    self.assertEqual(json.load(response), {'waking': True})
            launch.assert_called_once_with(['--run', str(self.root)], service='chat')
            control = RunControl(self.root)
            self.assertEqual(control.pending(), [])
            control.heartbeat(chat_only=True)
            post = urllib.request.Request(url, data=json.dumps({
                'run': str(self.root), 'kind': 'message', 'text': '试玩时发送', 'chat_only': False,
            }).encode(), headers={'Content-Type': 'application/json'})
            with self.assertRaises(urllib.error.HTTPError) as error:
                opener.open(post)
            with error.exception as rejection:
                self.assertEqual(rejection.code, 400)
                self.assertIn('主控连接已变化', json.load(rejection)['error'])
            post = urllib.request.Request(url, data=json.dumps({
                'run': str(self.root), 'kind': 'message', 'text': '你好', 'chat_only': True,
            }).encode(), headers={'Content-Type': 'application/json'})
            with opener.open(post) as response:
                message_id = json.load(response)['id']
            self.assertEqual([(row['id'], row['text']) for row in control.pending()], [(message_id, '你好')])
        finally:
            http.shutdown()
            http.server_close()
            thread.join()

    def test_late_hud_send_cannot_cross_from_play_into_chat(self):
        sender = RunControl(self.root)
        controller = RunControl(self.root)
        controller.heartbeat(chat_only=False)
        play_mode = sender.snapshot()['chat_only']
        controller.heartbeat(stopped=True)
        with self.assertRaisesRegex(ValueError, '主控连接已变化'):
            sender.enqueue('message', '试玩期间发出的消息', connected_mode=play_mode)
        controller.heartbeat(chat_only=True)
        with self.assertRaisesRegex(ValueError, '主控连接已变化'):
            sender.enqueue('message', '试玩期间发出的消息', connected_mode=play_mode)
        self.assertEqual(sender.pending(), [])

    def test_repeated_chat_attachment_preserves_messages_for_chat(self):
        control = RunControl(self.root)
        with patch('orchestrator.control.time.time', return_value=100):
            old_message = control.enqueue('message', '未送达的试玩消息')
        finished_wall = 110
        with patch('orchestrator.control.time.time', return_value=120):
            control.heartbeat(chat_only=True)
            message = control.enqueue('message', '新的聊天消息', connected_mode=True)
        with self.assertRaisesRegex(ValueError, '主控仍在线'):
            with patch('orchestrator.control.time.time', return_value=121):
                control.close_play_queue_for_chat(finished_wall)
        self.assertEqual([row['id'] for row in control.pending()], [old_message, message])
        control.heartbeat(stopped=True)
        control.close_play_queue_for_chat(finished_wall)
        self.assertEqual([row['id'] for row in control.pending()], [message])
        control.close_play_queue_for_chat(finished_wall + 20)  # 维护可能重新写入结束摘要。
        self.assertEqual([row['id'] for row in control.pending()], [message])

    def test_server_rejects_wrong_run_and_cross_site_posts(self):
        control = RunControl(self.root)
        control.heartbeat(paused=True)
        http = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.root))
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            for run, origin in (("wrong-run", "http://127.0.0.1"), (str(self.root), "https://evil.example")):
                req = urllib.request.Request(f"http://127.0.0.1:{http.server_port}/api/control",
                    data=json.dumps({"run": run, "kind": "message", "text": "hello"}).encode(),
                    headers={"Content-Type": "application/json", "Origin": origin})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    opener.open(req)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
            self.assertEqual(control.pending(), [])
        finally:
            http.shutdown()
            http.server_close()
            thread.join()

    def test_private_hud_queues_messages_only_through_the_controller_pipe(self):
        from overlay.player_control_pipe import serve

        legacy_control = RunControl(self.root)
        (self.root / 'private_hud_control').touch()
        control = RunControl(self.root)
        control.heartbeat(paused=True, wall_budget_control=True)
        with ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.root)) as http:
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(f'http://127.0.0.1:{http.server_port}/api/control',
                    data=json.dumps({'run': str(self.root), 'kind': 'message', 'text': 'loopback'}).encode(),
                    headers={'Content-Type': 'application/json'})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req)
                with error.exception as response:
                    self.assertIn('专用 HUD', json.load(response)['error'])
            finally:
                http.shutdown()
                thread.join()
        requests = io.StringIO(json.dumps(['old-run', 'message', 'wrong']) + '\n' +
                               json.dumps([str(self.root), 'message', 'from HUD']) + '\n' +
                               json.dumps([str(self.root), 'wall_budget', '600']) + '\n')
        replies = io.StringIO()
        serve(self.root, requests, replies)
        refused, accepted, budget = map(json.loads, replies.getvalue().splitlines())
        self.assertIn('error', refused)
        pending, budget_change = control.pending()
        self.assertEqual((pending['id'], pending['text']), (accepted['id'], 'from HUD'))
        self.assertEqual((budget_change['id'], budget_change['kind'], budget_change['text']),
                         (budget['id'], 'wall_budget', '600'))
        self.assertFalse(legacy_control.snapshot()['connected'])
        self.assertEqual(legacy_control.pending(), [])


if __name__ == "__main__":
    unittest.main()
