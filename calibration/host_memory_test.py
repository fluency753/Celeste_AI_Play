"""本机内存：主控把本机实际物理内存写进工作区，本机总用量超过上限时随下一次工具结果提醒一次，不暂停。
不连接游戏或模型；读到的本机内存用假读数代替（真实读取只核对字段与范围）。"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import chapter_plan_test as plans
from orchestrator.agent import ClaudeRunner
from orchestrator.config import RunConfig
from orchestrator.goals import GoalManager
from orchestrator.host_memory import GB, HostMemoryMonitor, read_host_memory
from orchestrator.metrics import Metrics
from orchestrator.note_reminders import NoteReminders
from orchestrator.tool_gate import decide_tool


def reading(used_gb, total_gb=47.4):
    total = int(total_gb * GB)
    return {'total': total, 'available': total - int(used_gb * GB), 'used': int(used_gb * GB)}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'game' / 'host_memory.json'
        self.now = 0.0
        self.values = []
        self.sent = []
        self.monitor = HostMemoryMonitor(42, self.path, self.sent.append, interval=5,
                                         reader=lambda: self.values.pop(0), clock=lambda: self.now, wall=lambda: 1000.0)

    def step(self, used_gb, advance=5.0):
        self.values.append(reading(used_gb))
        record = self.monitor.tick()
        self.now += advance
        return record

    def test_publishes_host_reading_and_reminds_once_per_excursion(self):
        self.step(30)
        data = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual((data['used_gb'], data['limit_gb'], data['over_limit'], data['scope']), (30.0, 42.0, False, 'host'))
        self.assertAlmostEqual(data['available_gb'] + data['used_gb'], data['total_gb'], places=1)
        self.assertEqual(self.sent, [])
        self.step(43)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('43.0 GB', self.sent[0])
        self.assertIn('不会因此暂停', self.sent[0])
        self.assertTrue(json.loads(self.path.read_text(encoding='utf-8'))['over_limit'])
        self.step(44)
        self.step(41.5)            # 刚回到上限以下：还在回差里，不重新开始
        self.step(43)
        self.assertEqual(len(self.sent), 1)
        self.step(40.5)            # 回落超过 1 GB：再超过时重新提醒
        self.step(42.5)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])     # 原子替换，不留临时文件

    def test_reads_at_most_once_per_interval_and_skips_unreadable(self):
        self.values.append(reading(30))
        self.monitor.tick()
        self.now += 4.9
        self.assertIsNone(self.monitor.tick())       # 间隔没到：不读也不写
        self.assertEqual(self.values, [])
        self.now += .1
        self.values.append(None)
        self.assertIsNone(self.monitor.tick())       # 读不到：保留上一次的文件
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8'))['used_gb'], 30.0)

    def test_real_reading_is_physical_memory_of_this_machine(self):
        value = read_host_memory()
        self.assertIsNotNone(value)
        self.assertGreater(value['total'], 0)
        self.assertEqual(value['used'], value['total'] - value['available'])
        self.assertTrue(0 <= value['available'] <= value['total'])

    def test_system_message_rides_the_next_tool_result_and_keeps_latest(self):
        notes = NoteReminders(None, lambda: 60)
        notes.system_message('host_memory', '旧')
        notes.system_message('host_memory', '新')
        self.assertEqual(notes.take(), '新')
        self.assertEqual(notes.take(), '')
        self.assertEqual(notes.take_delivered(), [])


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)          # 后进先出：事件日志先关，再删目录（Windows 不能删打开着的文件）
        self.root = Path(folder.name)

    def runner(self, root, limit):
        cfg = RunConfig(agent='test', save='test', model='sonnet', runtime='container',
                        knowledge_profile='full', sim=False)
        cfg.host_memory_limit_gb = limit
        metrics = Metrics(root / 'metrics.json', 'test', 'sonnet', 'medium', 100)
        session = SimpleNamespace(cfg=cfg, metrics=metrics, workspace=root / 'workspace', action_policy_supported=1,
                                  done=False, done_reason='', goals=GoalManager(root),
                                  goal_values=lambda: {'room': 'start', 'map_complete': False})
        runner = ClaudeRunner(cfg, root, session, metrics, '')
        self.addCleanup(runner._events.close)
        return runner, session

    async def test_heartbeat_publishes_and_reminds_without_pausing(self):
        root = self.root
        with patch('orchestrator.host_memory.read_host_memory', return_value=reading(43.5)):
            runner, session = self.runner(root, 42)
            task = asyncio.create_task(runner._heartbeat())
            path = root / 'workspace' / 'game' / 'host_memory.json'
            try:
                async with asyncio.timeout(15):
                    while not path.exists():
                        await asyncio.sleep(.02)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(json.loads(path.read_text(encoding='utf-8'))['over_limit'])
            self.assertFalse(runner.paused)
            decision = await decide_tool('Bash', session=session)
            self.assertEqual(decision['decision'], 'allow')
            self.assertIn('43.5 GB', decision['context'])
            self.assertNotIn('43.5 GB', (await decide_tool('Bash', session=session))['context'])

    async def test_no_limit_publishes_nothing(self):
        runner, _ = self.runner(self.root, None)
        self.assertIsNone(runner.host_memory)
        runner._host_memory_tick()
        self.assertFalse((self.root / 'workspace' / 'game' / 'host_memory.json').exists())


class SettingTests(unittest.TestCase):
    def test_prompt_explains_host_file_only_when_limited(self):
        from orchestrator.prompting import play_prompt
        cfg = RunConfig(agent='test', save='test', model='sonnet', runtime='container', knowledge_profile='full', sim=False)
        self.assertNotIn('host_memory.json', play_prompt(cfg))
        cfg.host_memory_limit_gb = 42
        text = play_prompt(cfg)
        self.assertIn('/workspace/game/host_memory.json', text)
        self.assertIn('42 GB', text)
        self.assertIn('Docker 的虚拟机', text)

    def test_cli_sets_limit_and_resume_keeps_it(self):
        from orchestrator.run import write_run_state
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg, _ = plans.ResumeExtensionTests.parse(None, root, '--no-agent', '--no-record', '--host-memory-limit-gb', '42')
            self.assertEqual(cfg.host_memory_limit_gb, 42)
            with self.assertRaises(SystemExit), patch.object(sys, 'stderr'):
                plans.ResumeExtensionTests.parse(None, root, '--no-agent', '--no-record', '--host-memory-limit-gb', '0')
            write_run_state(root, cfg, 'session', None)
            self.assertEqual(json.loads((root / 'run_state.json').read_text(encoding='utf-8'))['host_memory_limit_gb'], 42)
            run = plans.ResumeExtensionTests.make_run(None, root, [[1, 0, None]], [], {'host_memory_limit_gb': 40})
            cfg, _ = plans.ResumeExtensionTests.parse(None, root, '--resume', str(run))
            self.assertEqual(cfg.host_memory_limit_gb, 40)
            cfg, _ = plans.ResumeExtensionTests.parse(None, root, '--resume', str(run), '--host-memory-limit-gb', '38')
            self.assertEqual(cfg.host_memory_limit_gb, 38)


if __name__ == '__main__':
    unittest.main()
