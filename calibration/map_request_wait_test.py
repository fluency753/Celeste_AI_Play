"""智能体申请进范围外的地图以后：等用户决定时不自动续轮、不算空转，现实用时停表；批准或拒绝后把结果告诉它再继续。
两种执行器各用一个按脚本回答的假模型端跑完整的主循环，不连接游戏或模型。"""
import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from calibration.map_task_test import CATALOG, MAP_B, OTHER, SIDE, goal
from orchestrator.agent import ClaudeRunner
from orchestrator.codex_agent import CodexRunner
from orchestrator.config import RunConfig
from orchestrator.game_session import GameSession
from orchestrator.map_task import Map, MapTask
from orchestrator.metrics import Metrics
from orchestrator.play_lifecycle import MAX_IDLE_TURNS
from orchestrator.server import build_server
from orchestrator.tool_gate import decide_tool

ASK = 'request_map_entry'


class FakeClaude:
    """Claude Code 进程的替身：每收到一条用户消息，就按脚本放出一轮输出。"""
    def __init__(self, case):
        self.case, self.stdin, self.stdout = case, self, asyncio.StreamReader()
        self.returncode, self.exited, self.closed = None, asyncio.Event(), False

    def emit(self, event):
        self.stdout.feed_data((json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8'))

    def write(self, raw):
        packet = json.loads(raw)
        if packet['type'] == 'control_request':
            self.case.interrupts += 1
            self.emit({'type': 'control_response', 'response': {'request_id': packet['request_id'], 'subtype': 'success'}})
            return
        self.case.start_turn(packet['message']['content'], self.use_tool, self.end_turn)

    async def use_tool(self, name, arguments):
        ident = f'tool-{self.case.tool_count}'
        self.emit({'type': 'assistant', 'message': {'id': ident, 'model': 'opus', 'content': [
            {'type': 'tool_use', 'id': ident, 'name': name if name == 'Bash' else 'mcp__celeste__' + name, 'input': arguments}]}})
        text = await self.case.call(name, arguments)
        self.emit({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': ident}]}})
        return text

    def end_turn(self):
        self.emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '好的', 'usage': {'output_tokens': 1}})

    def exit(self, code=0):
        if self.returncode is None:
            self.returncode = code
            self.stdout.feed_eof()
            self.exited.set()

    async def drain(self):
        pass

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True
        self.exit()

    async def wait(self):
        await self.exited.wait()
        return self.returncode

    terminate = kill = exit


class MapRequestCases:
    """两种执行器共用的场景。脚本是每一轮要调用的工具名；脚本用完后智能体每轮只说话、不调用工具。"""
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for target, value in {'orchestrator.config.REPO_ROOT': self.root, 'orchestrator.prompting.OVERRIDES': self.root/'prompts',
                              'orchestrator.personal_prompts.STORE': self.root/'personal.json'}.items():
            replacement = patch(target, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        spec = {'goals': [goal('clear', MAP_B)]}
        self.cfg = RunConfig(agent='fixture', save='fixture', model='opus' if self.engine == 'claude' else 'test',
                             engine=self.engine, runtime='host' if self.engine == 'claude' else 'container', mode='explore',
                             sim=False, play_scope='map_task', cutscene_mode='agent', map_task=spec)
        self.metrics = Metrics(self.root/'metrics.json', 'fixture', 'fixture', 'medium', 3600)
        self.metrics.start_play()
        self.session = GameSession(self.cfg, self.root, self.metrics)
        self.addCleanup(self.session.close, release=False)
        self.session.map_task = MapTask(spec, CATALOG, self.root, 4)
        self.session.client = Mock(sock=None)
        self.server = build_server(self.session)
        self.script, self.messages, self.replies = [], [], []
        self.tool_count = self.interrupts = 0
        self.turn_tasks = []
        self.runner = self.make_runner()
        self.addCleanup(self.runner.close_events)

    def start_turn(self, text, use_tool, end_turn):
        self.messages.append(text)
        tools = self.script.pop(0) if self.script else []

        async def turn():
            for name in tools:
                if callable(name):
                    await name()
                    continue
                self.tool_count += 1
                arguments = {**OTHER, 'reason': '需要先去这张图'} if name == ASK else {}
                self.replies.append(await use_tool(name, arguments))
            end_turn()

        self.turn_tasks.append(asyncio.create_task(turn()))

    async def call(self, name, arguments):
        if name != ASK:
            return ''
        return '\n'.join(block.text for block in (await self.server.call_tool(name, arguments)).content)

    async def until(self, condition):
        async with asyncio.timeout(15):     # 上限而已：慢的机器上也够
            while not condition():
                for task in (self.run_task, *self.turn_tasks):
                    if task.done() and task.exception():
                        task.result()
                await asyncio.sleep(.01)

    async def play(self, script):
        self.script = script
        self.run_task = asyncio.create_task(self.run_player())
        self.addAsyncCleanup(self.finish)

    async def finish(self):
        tasks = (self.run_task, *self.turn_tasks)
        for task in tasks:
            task.cancel()
        async with asyncio.timeout(15):
            await asyncio.gather(*tasks, return_exceptions=True)

    async def waits(self, turns):
        """发出第 turns 轮以后停下来等，不再自己往下发。"""
        await self.until(lambda: len(self.messages) == turns and self.metrics.state.status == 'map_wait')
        elapsed = self.metrics.elapsed()
        await asyncio.sleep(.6)
        self.assertEqual(len(self.messages), turns)
        self.assertAlmostEqual(self.metrics.elapsed(), elapsed, 3)      # 等用户的时间不算现实用时
        self.assertFalse(self.run_task.done())

    def decide(self, approve):
        [request] = self.session.map_task.status()['requests']
        return self.runner.control.enqueue('map_task_entry', json.dumps({'id': request['id'], 'approve': approve}))

    async def check_decision(self, approve, wording):
        await self.play([['observe', ASK]])
        await self.waits(1)
        self.assertIn('没有别的事可做时结束本轮', self.replies[1])
        self.assertIn('等你在控制台批准或拒绝', (self.root/'public_events.jsonl').read_text(encoding='utf-8'))
        self.decide(approve)
        await self.until(lambda: len(self.messages) > 1)
        self.assertIn(wording, self.messages[1])
        self.assertIn('第 1 个目标', self.messages[1])
        self.assertIn(OTHER['sid'], self.messages[1])
        self.assertNotIn('{tool:', self.messages[1])
        self.assertGreater(self.runner.paused_seconds, .5)
        self.assertIsNone(self.runner.pause_at)
        self.assertNotEqual(self.metrics.state.status, 'map_wait')
        self.assertEqual(Map.read(OTHER) in self.session.map_task.allowed(), approve)

    async def test_approval_reaches_the_waiting_player(self):
        await self.check_decision(True, '用户批准了范围外地图的申请')

    async def test_refusal_reaches_the_waiting_player(self):
        await self.check_decision(False, '用户拒绝了范围外地图的申请')

    async def test_a_turn_with_other_work_goes_on_before_waiting(self):
        await self.play([[ASK, 'Bash'], ['narrate']])
        await self.waits(2)

    async def test_user_message_and_note_reach_a_waiting_player_and_never_count_as_idle(self):
        await self.play([[ASK]])
        await self.waits(1)
        for number in range(MAX_IDLE_TURNS + 1):       # 每次只回话、不调用工具
            # 上一轮还没结束就发的消息会并进那一轮（Codex），不另开一轮：等它回到等待再发下一句
            await self.until(lambda: len(self.messages) == number + 1 and self.metrics.state.status == 'map_wait')
            self.runner.control.enqueue('message' if number % 2 else 'note', f'第 {number} 句话')
            await self.until(lambda: len(self.messages) == number + 2)
            self.assertIn(f'第 {number} 句话', self.messages[-1])
        await self.waits(MAX_IDLE_TURNS + 2)

    async def test_pause_and_resume_take_over_a_waiting_player(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.runner.control.enqueue('pause')
        await self.until(lambda: self.runner.paused and not self.runner.pausing and self.metrics.state.status == 'paused')
        self.decide(True)
        await self.until(lambda: not self.session.map_task.status()['requests'])
        await asyncio.sleep(.3)
        self.assertEqual(len(self.messages), 1)         # 暂停时有了结果也不唤起
        self.runner.control.enqueue('resume')
        await self.until(lambda: len(self.messages) > 1)
        self.assertIn('用户已恢复试玩', self.messages[1])
        self.assertIn('用户批准了范围外地图的申请', self.messages[1])

    async def test_interrupted_refusal_is_reported_as_history_on_resume(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.runner.control.enqueue('pause')
        await self.until(lambda: self.runner.paused and not self.runner.pausing)
        ident = self.decide(False)
        await self.until(lambda: any(row['id'] == ident and row['status'] == 'submitted'
                                     for row in self.runner.control.snapshot()['actions']))
        self.runner.control.enqueue('interrupt')
        self.assertIn('用户中断', await asyncio.wait_for(self.run_task, 15))
        self.assertEqual(len(self.messages), 1)
        self.session.map_task = None  # Exclusive host acquires the thread first.
        self.runner = self.make_runner()
        self.addCleanup(self.runner.close_events)
        self.session.map_task = MapTask(self.cfg.map_task, CATALOG, self.root, 4)
        await self.play([['observe']])
        await self.until(lambda: len(self.messages) >= 3)  # Both turns started after turn/start acknowledgment.
        history = self.messages[1]
        self.assertIn('历史决定', history)
        self.assertIn('用户拒绝了范围外地图的申请', history)
        self.assertIn(OTHER['sid'], history)
        self.assertNotIn('历史决定', self.messages[2])
        self.assertFalse(self.runner.note_reminders.has_turn_message())

    async def test_answer_while_paused_keeps_the_map_wait_on_resume(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.runner.control.enqueue('pause')
        await self.until(lambda: self.runner.paused and not self.runner.pausing)
        self.runner.control.enqueue('message', '说说目前进度')
        await self.until(lambda: len(self.messages) == 2 and not self.runner.turn_active)
        self.runner.control.enqueue('resume')
        await self.waits(2)
        self.decide(False)
        await self.until(lambda: len(self.messages) >= 3)
        self.assertIn('用户拒绝了', self.messages[2])

    async def test_interrupt_ends_the_wait_without_another_turn(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.runner.control.enqueue('interrupt')
        async with asyncio.timeout(15):
            reason = await self.run_task
        self.assertIn('用户中断', reason)
        self.assertEqual(len(self.messages), 1)

    async def test_wait_preserves_clock_across_redundant_and_paired_resume(self):
        await self.play([[ASK]])
        await self.until(lambda: self.metrics.state.status == 'map_wait')
        elapsed = self.metrics.elapsed()
        for commands in [('resume',), ('pause', 'resume'), ('pause',)]:
            for kind in commands:
                ident = self.runner.control.enqueue(kind)
            await self.until(lambda: any(r['id'] == ident and r['status'] == 'submitted'
                                         for r in self.runner.control.snapshot()['actions']))
            if commands == ('pause',):
                self.assertEqual(self.metrics.state.status, 'paused')
                ident = self.runner.control.enqueue('resume')
                await self.until(lambda: not self.runner.paused)
            self.assertEqual((self.metrics.state.status, len(self.messages)), ('map_wait', 1))
            self.assertEqual(self.metrics.elapsed(), elapsed)
        self.decide(False)
        await self.until(lambda: len(self.messages) >= 2)
        self.assertIn(OTHER['sid'], self.messages[1])
        self.assertIsNone(self.runner.pause_at)

    async def test_another_pending_request_does_not_hide_ready_decision(self):
        async def decide_first():
            [first] = self.session.map_task.pending_requests()
            await self.call(ASK, {**SIDE, 'reason': '另一个入口'})
            self.runner.control.enqueue('map_task_entry', json.dumps({'id': first['id'], 'approve': True}))
            await self.until(lambda: self.runner.note_reminders.has_turn_message())

        await self.play([[ASK, decide_first]])
        await self.until(lambda: self.metrics.state.status == 'map_wait')
        self.assertEqual(len(self.messages), 2)
        self.assertIn(OTHER['sid'], self.messages[1])
        self.decide(False)
        await self.until(lambda: len(self.messages) >= 3)
        self.assertIn(SIDE['sid'], self.messages[2])
        self.assertNotIn(OTHER['sid'], self.messages[2])

    async def test_turn_boundary_waits_for_last_bridge_decision(self):
        entered, release = threading.Event(), threading.Event()

        def bridge(command, **options):
            if command == 'map_task_admission':
                entered.set()
                if not release.wait(15):
                    raise TimeoutError('未释放桥接测试边界')
            return {}

        async def decide_now():
            self.decide(True)
            await self.until(entered.is_set)

        self.session.client.call.side_effect = bridge
        try:
            await self.play([[ASK, decide_now]])
            await self.until(lambda: self.metrics.state.status == 'map_wait' or len(self.messages) > 1)
            self.assertEqual(len(self.messages), 1)
            self.assertTrue(self.runner._deciding_map_entry)
        finally:
            release.set()
        await self.until(lambda: len(self.messages) > 1)
        self.assertIn('用户批准了范围外地图的申请', self.messages[1])

    async def test_failed_bridge_update_still_releases_the_player(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.session.client.call.side_effect = OSError('bridge is gone')
        ident = self.decide(True)
        await self.until(lambda: len(self.messages) > 1)
        row = next(r for r in self.runner.control.snapshot()['actions'] if r['id'] == ident)
        self.assertEqual(row['status'], 'error')
        self.assertIn('bridge is gone', row['detail'])
        self.assertIn('尚未确认桥接同步', row['detail'])
        self.assertIn('尚未确认桥接同步', self.messages[1])
        [saved] = self.session.map_task.status()['sync_pending']
        self.assertEqual(saved['state'], 'approved')
        self.session.client.call.side_effect = None
        self.session._flush_map_task_admission()
        self.assertFalse(self.session.map_task.status()['sync_pending'])
        self.assertEqual(len(self.runner.note_reminders.peek()), 1)
        self.assertIn('用户批准了范围外地图的申请', self.runner.note_reminders.take())
        self.session.resolve_map_entry(saved['id'], True)
        self.assertFalse(self.runner.note_reminders.peek())


class ClaudeMapRequestTests(MapRequestCases, unittest.IsolatedAsyncioTestCase):
    engine = 'claude'

    def make_runner(self):
        return ClaudeRunner(self.cfg, self.root, self.session, self.metrics, '', resume_note='开始')

    async def run_player(self):
        self.process = FakeClaude(self)
        with patch.object(ClaudeRunner, '_command', return_value=['claude-fixture']), \
             patch('asyncio.create_subprocess_exec', AsyncMock(return_value=self.process)):
            return await self.runner.run()

    async def test_host_map_reply_reaches_mcp_without_container_hook(self):
        async def decided():
            self.decide(False)
            await self.until(lambda: self.runner.note_reminders.has_turn_message())
            for _ in range(2):
                result = await self.server.call_tool('narrate', {'thought': '查看入口'})
                self.replies.append('\n'.join(block.text for block in result.content))

        await self.play([[ASK, decided]])
        await self.until(lambda: len(self.replies) == 3)
        self.assertIn('用户拒绝了范围外地图的申请', self.replies[1])
        self.assertNotIn('用户拒绝了范围外地图的申请', self.replies[2])
        self.assertFalse(self.runner.note_reminders.has_turn_message())

    async def test_without_a_request_idle_turns_still_end_the_run(self):
        await self.play([['observe']])
        async with asyncio.timeout(15):
            self.assertEqual(await self.run_task, f'连续 {MAX_IDLE_TURNS} 轮没有调用工具')

    async def test_decision_during_a_turn_comes_with_the_next_tool_without_interrupting(self):
        results = {}

        async def decided():
            self.decide(True)
            await self.until(lambda: not self.session.map_task.status()['requests'])
            await self.until(lambda: self.runner.note_reminders.peek())
            results.update(await decide_tool('mcp__celeste__act', session=self.session))

        await self.play([[ASK, 'Bash', decided]])
        await self.until(lambda: results)
        self.assertIn('用户批准了范围外地图的申请', results['context'])
        self.assertEqual(self.interrupts, 0)

    async def test_process_exit_while_waiting_is_reported(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.process.exit(3)
        async with asyncio.timeout(15):
            self.assertIn('退出码 3', await self.run_task)


class CodexMapRequestTests(MapRequestCases, unittest.IsolatedAsyncioTestCase):
    engine = 'codex'

    def make_runner(self):
        self.steered = []
        runner = CodexRunner(self.cfg, self.root, self.session, self.metrics, 'fixture', game_server=self.server,
                             resume_note='开始')

        async def use_tool(name, arguments):
            if name == 'Bash':
                self.metrics.count_tool_in_turn()       # 原生 Shell 由 App Server 的事件计数
                return ''
            if name != ASK:
                self.metrics.add(tool_calls=1)
                runner._count_waiting_tool('celeste_' + name)
                return ''
            result = await runner._request('item/tool/call', {
                'callId': f'tool-{self.tool_count}', 'tool': 'celeste_' + name, 'arguments': arguments})
            return '\n'.join(item['text'] for item in result['contentItems'])

        async def request(method, params, *, timeout=None):
            if method == 'model/list':
                from calibration.model_catalog_test import model
                return {'data': [model('test')]}
            if method == 'thread/start':
                return {'thread': {'id': 'thread'}, 'model': 'test', 'activePermissionProfile': {'id': params['permissions']}}
            if method == 'thread/goal/set':
                return {'goal': dict(params)}
            if method == 'turn/start':
                turn = {'id': f'turn-{len(self.messages) + 1}'}
                runner._event('turn/started', {'threadId': 'thread', 'turn': turn})
                self.start_turn(params['input'][0]['text'], use_tool, lambda: runner._event(
                    'turn/completed', {'threadId': 'thread', 'turn': {**turn, 'status': 'completed'}}))
                return {'turn': turn}
            if method == 'turn/steer':
                self.steered.append((len(self.messages), params['input'][0]['text']))      # 送进第几轮，送了什么
                return {'turnId': params['expectedTurnId']}
            return {}

        runner.rpc.start, runner.rpc.close = AsyncMock(), AsyncMock()
        runner.rpc.request = AsyncMock(side_effect=request)
        runner.rpc.reader = asyncio.get_running_loop().create_future()
        return runner

    async def run_player(self):
        return await self.runner.run()

    async def test_game_exit_before_native_continuation_is_a_controller_error(self):
        from orchestrator.pause_callback import owner
        self.cfg.native_continuation = True
        self.cfg.pause_callback_command = 'exit 0'
        callback = owner(self.cfg, self.root)
        self.addCleanup(callback.close)

        async def game_exited():
            self.session.game_exit_notice = lambda: '测试游戏已退出'

        await self.play([[game_exited]])
        await self.until(lambda: self.runner.paused)
        callback.close()
        [path] = (self.root / 'pause_callbacks').glob('*.json')
        event = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual((event['kind'], event['reason_author'], event['category']),
                         ('error', 'controller', 'external_dependency'))
        self.assertEqual(len(self.messages), 1)

    async def test_decision_during_a_turn_follows_the_next_tool_in_the_same_turn(self):
        async def decided():
            self.decide(True)
            await self.until(lambda: self.runner.note_reminders.peek())
            self.assertEqual(self.steered, [])

        await self.play([[ASK, decided, ASK]])
        await self.until(lambda: len(self.replies) == 2)
        [(turn, text)] = self.steered
        self.assertEqual(turn, 1)
        self.assertIn('用户批准了范围外地图的申请', text)

    async def test_app_server_exit_while_waiting_keeps_the_run_for_recovery(self):
        await self.play([[ASK]])
        await self.waits(1)
        self.runner.rpc.reader.set_result(None)
        async with asyncio.timeout(15):
            with self.assertRaisesRegex(ConnectionError, '等待批准地图申请期间'):
                await self.run_task


if __name__ == '__main__':
    unittest.main()
