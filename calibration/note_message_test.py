"""不打断的用户留言（控制指令 note）：不中断当前一轮，随下一次工具调用的结果送达；
这一轮没有再调用工具时随下一轮消息送达；只送一次。不连接游戏或模型。"""
import asyncio
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import AsyncMock, Mock

from orchestrator.agent import ClaudeRunner
from orchestrator.config import RunConfig
from orchestrator.control import RunControl
from orchestrator.goals import GoalManager
from orchestrator.metrics import Metrics
from orchestrator.note_reminders import NoteReminders
from orchestrator.tool_gate import decide_tool
from overlay.history import user_messages
from overlay.server import make_handler


class NoteDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = RunConfig(agent='test', save='test', model='sonnet', runtime='host',
                             knowledge_profile='explore', sim=False)
        self.metrics = Metrics(self.root / 'metrics.json', 'test', 'sonnet', 'medium', 100)
        self.session = SimpleNamespace(cfg=self.cfg, metrics=self.metrics, workspace=None, action_policy_supported=1,
            done=False, done_reason='目标达成', goals=GoalManager(self.root),
            goal_values=lambda: {'room': 'start', 'map_complete': False})
        self.session.finish_user_stop = Mock()
        self.runner = ClaudeRunner(self.cfg, self.root, self.session, self.metrics, '')
        self.packets = []

        def write(raw):
            packet = json.loads(raw)
            self.packets.append(packet)
            if packet['type'] == 'control_request':
                self.runner._handle({'type': 'control_response', 'response': {
                    'request_id': packet['request_id'], 'subtype': 'success'}})
        self.runner.proc = SimpleNamespace(stdin=SimpleNamespace(write=write, drain=AsyncMock()))
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.runner._events.close()
        self.temp.cleanup()

    async def until(self, condition):
        async with asyncio.timeout(15):     # 上限而已：慢的机器上 3 秒不够
            while not condition():
                await asyncio.sleep(.01)

    def controls(self):
        task = asyncio.create_task(self.runner._controls())
        self.tasks.append(task)
        self.runner.control_task = task

    def action(self, ident):
        return next(a for a in self.runner.control.snapshot()['actions'] if a['id'] == ident)

    async def test_note_rides_next_tool_result_without_interrupting(self):
        await self.runner._send('first')
        ident = self.runner.control.enqueue('note', '别白等，先把队列续起来')
        self.controls()
        await self.until(lambda: self.action(ident)['status'] == 'waiting')
        await asyncio.sleep(.3)
        # 普通消息会立即中断这一轮（runtime_controls_test）；不打断的留言不发中断
        self.assertFalse(any(p['type'] == 'control_request' for p in self.packets))
        self.assertEqual(self.runner.pending_messages, [])
        decision = await decide_tool('Bash', session=self.session)
        self.assertEqual(decision['decision'], 'allow')
        self.assertIn('别白等，先把队列续起来', decision['context'])
        self.assertIn('不打断当前操作', decision['context'])
        await self.until(lambda: self.action(ident)['status'] == 'submitted')
        self.assertIn('工具结果', self.action(ident)['detail'])
        again = await decide_tool('Bash', session=self.session)
        self.assertNotIn('别白等', again['context'])
        # 下一轮消息不重复带上已送达的留言
        self.runner.turn_active = False
        self.runner.turn_done.set()
        await self.runner._next_user_turn('continue')
        self.assertEqual(self.packets[-1]['message']['content'], 'continue')

    async def test_note_without_tool_call_rides_next_turn_once(self):
        await self.runner._send('first')
        ident = self.runner.control.enqueue('note', '下一轮再看这条')
        self.controls()
        await self.until(lambda: self.action(ident)['status'] == 'waiting')
        self.runner.turn_active = False
        self.runner.turn_done.set()
        await self.runner._next_user_turn('continue')
        content = self.packets[-1]['message']['content']
        self.assertTrue(content.startswith('continue'))
        self.assertIn('下一轮再看这条', content)
        self.assertEqual(self.action(ident)['status'], 'submitted')
        decision = await decide_tool('Bash', session=self.session)
        self.assertNotIn('下一轮再看这条', decision['context'])

    async def test_heartbeat_reports_note_control(self):
        self.controls()
        await self.until(lambda: self.runner.control.snapshot().get('note_control'))


class NoteQueueTests(unittest.TestCase):
    def test_codex_take_marks_delivered_once(self):
        notes = NoteReminders(None, lambda: 60)
        notes.user_message(7, '  看一下后台  ')
        self.assertIn('（用户留言·不打断当前操作）\n看一下后台', notes.take())
        self.assertEqual(notes.take_delivered(), ['7'])
        self.assertEqual(notes.take_delivered(), [])
        self.assertEqual(notes.take(), '')
        self.assertEqual(notes.withdraw_user_messages(), [])

    def test_withdraw_keeps_other_reminders(self):
        notes = NoteReminders(None, lambda: 60, user_note='原留言')
        notes.compacted('c1')
        notes.user_message(3, '新留言')
        self.assertEqual([ident for ident, _ in notes.withdraw_user_messages()], ['3'])
        self.assertIn('原留言', notes.take())
        self.assertEqual(notes.take_delivered(), [])


class NoteControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_note_validates_and_shows_in_history(self):
        control = RunControl(self.root)
        for text in ('', ' ', 'x' * 4001):
            with self.assertRaises(ValueError):
                control.enqueue('note', text)
        ident = control.enqueue('note', '不打断的留言')
        self.assertEqual([m['text'] for m in control.snapshot()['messages']], ['不打断的留言'])
        self.assertEqual([row[0] for row in user_messages(self.root)], [ident])

    def post(self, port, kind, text):
        request = urllib.request.Request(f'http://127.0.0.1:{port}/api/control',
            data=json.dumps({'run': str(self.root), 'kind': kind, 'text': text}).encode(),
            headers={'Content-Type': 'application/json'})
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request)

    def test_server_requires_note_capable_controller(self):
        control = RunControl(self.root)
        control.heartbeat(paused=False)
        http = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.root))
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post(http.server_port, 'note', '旧主控收不到')
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            self.assertEqual(control.pending(), [])
            control.heartbeat(paused=False, note_control=True)
            with self.post(http.server_port, 'note', '新主控随工具结果送达') as response:
                ident = json.loads(response.read())['id']
            self.assertEqual([row['id'] for row in control.pending()], [ident])
            self.assertEqual(control.pending()[0]['kind'], 'note')
        finally:
            http.shutdown()
            http.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
