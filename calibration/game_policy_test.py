"""The two adapters consume the same present facts and tool categories."""
from contextlib import ExitStack
from types import SimpleNamespace
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from orchestrator.config import RunConfig
from orchestrator.game_policy import CONTROL_TOOLS, GAME_ACTIONS, denial, is_game_tool


class AdapterPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_adapters_use_current_policy_at_actual_server_entry(self):
        from orchestrator.agent import ClaudeRunner
        from orchestrator.codex_agent import CodexRunner
        from orchestrator.game_session import GameSession
        from orchestrator.metrics import Metrics
        from orchestrator.server import build_server
        for adapter, engine in ((ClaudeRunner, 'claude'), (CodexRunner, 'codex')):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as folder, \
                 patch('orchestrator.config.REPO_ROOT', Path(folder)), ExitStack() as cleanup:
                root = Path(folder)
                cfg = RunConfig(agent='test', save='test', model='stub', engine=engine,
                                mode='explore', knowledge_profile='explore', sim_assist=True,
                                cutscene_mode='agent')
                metrics = Metrics(root / 'metrics.json', 'test', 'stub', 'high', 100)
                session = GameSession(cfg, root, metrics)
                try:
                    server = build_server(session)
                    runner = (adapter(cfg, root, session, metrics, 'fixture', game_server=server)
                              if engine == 'codex' else adapter(cfg, root, session, metrics, 'fixture'))
                    cleanup.callback(runner.close_events)
                    runner.turn_active, runner.turn_id = True, 'turn'
                    snapshots = []
                    session.client = SimpleNamespace(call=lambda *a, **kw: snapshots.append(a) or {'state': {'frame': 9}})
                    prediction = {'info': {'frame': 9}, 'results': [{'stop': 'done', 'frames': [[10, 1, 2]]}]}
                    async def invoke(ident):
                        args = {'candidates': [['1,R']], 'request_id': ident}
                        if engine == 'codex':
                            result = await runner._request('item/tool/call', {
                                'tool': 'celeste_simulate', 'callId': ident, 'arguments': args})
                            return result['contentItems'][0]['text']
                        return (await server.call_tool('simulate', args)).content[0].text
                    with patch('orchestrator.simulation.available', return_value=True), \
                         patch('orchestrator.sim_assist.run_predictions', return_value=prediction) as worker:
                        successful = json.loads(await invoke('running'))
                        self.assertEqual(successful['energy']['balance'], 57)
                        for flag in ('paused', 'pausing', 'prepare_only', 'chat_only',
                                     'goal_finishing', 'model_waiting', 'stop_requested'):
                            setattr(runner, flag, True)
                            text = await invoke(flag)
                            self.assertNotIn('Error executing tool', text)
                            self.assertNotIn('"receipt"', text)
                            setattr(runner, flag, False)
                        cfg.sim_assist = False
                        self.assertIn('未启用', await invoke('disabled'))
                        worker.assert_called_once()
                    self.assertEqual(len(snapshots), 1)
                    self.assertEqual(session.sim_energy.snapshot()['balance'], 57)
                finally:
                    session._frames_log.close()
                    session._decisions_log.close()

    async def test_control_effort_is_available_in_chat_but_manual_choice_is_respected(self):
        from orchestrator.agent import ClaudeRunner
        from orchestrator.codex_agent import CodexRunner
        from orchestrator.metrics import Metrics
        from orchestrator.server import build_server
        for engine in ('claude', 'codex'):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as folder, \
                 patch('orchestrator.config.REPO_ROOT', Path(folder)), ExitStack() as cleanup:
                root = Path(folder)
                model = 'stub' if engine == 'claude' else 'gpt-6.2-astra'
                cfg = RunConfig(agent='test', save='test', model=model, engine=engine)
                metrics = Metrics(root / 'metrics.json', 'test', model, 'high', 100)
                if engine == 'claude':
                    session = SimpleNamespace(cfg=cfg, metrics=metrics, workspace=None, done=False, run_dir=root)
                    server = build_server(session)
                    runner = ClaudeRunner(cfg, root, session, metrics, 'fixture', chat_only=True)
                    runner._validate_effort = AsyncMock(return_value=None)
                else:
                    from calibration.model_catalog_test import model as catalog_model
                    runner = CodexRunner(cfg, root, None, metrics, 'fixture', chat_only=True)
                    runner.rpc.request = AsyncMock(return_value={'data': [catalog_model(model,
                        supportedReasoningEfforts=[{'reasoningEffort': value} for value in ('high', 'xhigh', 'max')])]})
                cleanup.callback(runner.close_events)
                runner.turn_active, runner.turn_id = True, 'turn'
                async def request():
                    args = {'level': 'low' if engine == 'claude' else 'ultra', 'reason': 'fixture'}
                    if engine == 'claude':
                        return (await server.call_tool('set_effort', args)).content[0].text
                    result = await runner._request('item/tool/call', {
                        'tool': 'celeste_set_effort', 'callId': 'effort', 'arguments': args})
                    return result['contentItems'][0]['text']
                self.assertIn('登记', await request())
                self.assertEqual(metrics.state.effort_pending, 'low' if engine == 'claude' else 'xhigh')
                runner.manual_effort = 'high'
                self.assertIn('固定', await request())


class GamePolicyTests(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(done=False, goals=SimpleNamespace(stop_motion=threading.Event()))
        self.controller = SimpleNamespace(
            cfg=RunConfig(agent='test', save='test', model='stub', mode='explore', live=True,
                          sim_assist=True, cutscene_mode='agent', allow_detour=True),
            session=self.session, prepare_only=False, chat_only=False, goal_finishing=False,
            stop_requested=False, model_waiting=False, paused=False, pausing=False)

    def test_game_actions_require_running_while_controls_remain_available(self):
        from orchestrator.action_policy import ActionPermissions, configure
        speedrun = RunConfig(agent='test', save='test', model='test', mode='speedrun')
        configure(speedrun, ActionPermissions(restart_chapter=True))
        self.assertIsNotNone(denial(self.controller, 'start_speedrun_recording'))
        speedrun.speedrun_record_on_demand = True
        # 切换目标与控制台命令只在开了对应开关的运行里注册
        tasopt = RunConfig(agent='test', save='test', model='test', mode='speedrun', free_target=True, console_unlock=True)
        for name in GAME_ACTIONS:
            cfg = (speedrun if name in {'goto_room', 'start_speedrun_recording', 'practice_savestate'}
                   else tasopt if name in {'switch_target', 'console_command'} else self.controller.cfg)
            with patch.object(self.controller, 'cfg', cfg):
                self.assertIsNone(denial(self.controller, name))
                for flag in ('prepare_only', 'chat_only', 'goal_finishing', 'stop_requested',
                             'model_waiting', 'paused', 'pausing'):
                    with self.subTest(tool=name, flag=flag):
                        setattr(self.controller, flag, True)
                        self.assertIsNotNone(denial(self.controller, name))
                        for control in CONTROL_TOOLS:
                            self.assertIsNone(denial(self.controller, control))
                        setattr(self.controller, flag, False)

    def test_report_is_available_paused_but_needs_a_live_session(self):
        self.controller.paused = True
        self.assertIsNone(denial(self.controller, 'stop_run'))
        for flag in ('chat_only', 'prepare_only', 'goal_finishing', 'stop_requested'):
            setattr(self.controller, flag, True)
            self.assertIsNotNone(denial(self.controller, 'stop_run'))
            setattr(self.controller, flag, False)
        self.controller.session = None
        self.assertIsNotNone(denial(self.controller, 'stop_run'))
        self.assertIsNone(denial(self.controller, 'narrate'))

    def test_game_tools_explain_a_dead_game_while_report_and_controls_stay_available(self):
        notice = []
        self.session.game_exit_notice = lambda: notice[0] if notice else None
        self.assertIsNone(denial(self.controller, 'act'))
        notice.append('游戏进程已退出（退出码 0xC0000005，异常退出）')
        for name in GAME_ACTIONS:
            with self.subTest(tool=name):
                text = denial(self.controller, name)
                self.assertIn('游戏进程已退出（退出码 0xC0000005，异常退出），本次游戏工具未执行', text)
                self.assertIn('external_dependency：游戏进程已退出', text)
        self.assertIsNone(denial(self.controller, 'stop_run'))
        self.assertIsNone(denial(self.controller, 'narrate'))
        notice.clear()                                   # 新的游戏连上之后恢复
        self.assertIsNone(denial(self.controller, 'observe'))

    def test_stop_goal_and_done_are_authoritative_before_hud_catches_up(self):
        self.session.goals.stop_motion.set()
        self.assertIsNotNone(denial(self.controller, 'act'))
        self.session.goals.stop_motion.clear()
        self.session.done = True
        self.assertIsNotNone(denial(self.controller, 'act'))

    def test_registered_optional_tools_follow_current_configuration(self):
        self.controller.cfg.sim_assist = False
        self.assertIn('未启用', denial(self.controller, 'simulate'))
        self.controller.cfg.allow_detour = False
        self.assertIn('未启用', denial(self.controller, 'travel'))

    def test_transport_names_share_policy_without_treating_workspace_as_game(self):
        for prefix in ('', 'celeste_', 'mcp__celeste__'):
            self.assertTrue(is_game_tool(prefix + 'act'))
            self.controller.paused = True
            self.assertIn('暂停', denial(self.controller, prefix + 'act'))
        for tool in ('Bash', 'read', 'apply_patch'):
            self.assertFalse(is_game_tool(tool))


if __name__ == '__main__':
    unittest.main()
