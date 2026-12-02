"""速通里自己切换目标章节与面（--free-target 的 switch_target）与只放行解锁和心数的控制台命令（--console-unlock）。"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from calibration import chapter_plan_test as plans
from calibration import detour_test
from calibration.speedrun_attempt_test import SpeedrunBridge
from orchestrator.action_policy import ActionPermissions, configure
from orchestrator.config import CHAPTER_SIDS, RunConfig
from orchestrator.game_session import ActError, GameSession
from orchestrator.metrics import Metrics
from orchestrator.modes import game_tools
from orchestrator.segments import Piece
from orchestrator.server import build_server

CITY, RESORT, RIDGE = CHAPTER_SIDS[1], CHAPTER_SIDS[3], CHAPTER_SIDS[4]


class ConsoleBridge(SpeedrunBridge):
    """桥接替身：hello 报告放行的控制台命令，console_command 按游戏的 cheat、hearts 改存档状态。"""

    def __init__(self, *args, console=('cheat', 'hearts'), **kw):
        super().__init__(*args, **kw)
        self.console, self.cheat, self.hearts, self.console_calls = list(console), False, 0, []

    def call(self, command, **options):
        if command == 'console_command':
            self.commands.append(command)
            self.console_calls.append((options['name'], list(options['args'])))
            before = self.cheat, self.hearts
            if options['name'] == 'cheat':
                self.cheat = not self.cheat
            else:
                self.hearts = int(options['args'][0]) if options['args'] else 24
            return {'command': options['name'], 'slot': self.slot, 'level_set': 'Celeste',
                    'cheat_mode_before': before[0], 'cheat_mode': self.cheat, 'hearts_before': before[1],
                    'hearts': self.hearts, 'unlocked_areas': 10 if self.cheat else 2, 'unlocked_modes': 3 if self.cheat else 1}
        reply = super().call(command, **options)
        if command == 'hello':
            reply['console_commands'] = self.console
            reply['settings_menu_guard'] = True
        return reply


class TasTargetTests(unittest.TestCase):
    act = detour_test.DetourSessionTests.act
    leave_to_map = detour_test.DetourSessionTests.leave_to_map
    enter = detour_test.DetourSessionTests.enter

    def tas_session(self, *, free_target=True, console=True, bridge=None, start=(CITY, 'A')):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = RunConfig(agent='test', save='test', model='test', runtime='host', save_slot=7, mode='speedrun',
                        cutscene_mode='agent', chapter=1, chapters=[1], collision_image='off',
                        completion_policy='continue', provider_info={'images': False},
                        free_target=free_target, console_unlock=console)
        cfg.thought_lead_s = 0
        configure(cfg, ActionPermissions(restart_chapter=True, return_to_map=True, save_quit=True))
        (root / 'run_state.json').write_text('{}', encoding='utf-8')
        session = GameSession(cfg, root, Metrics(root / 'metrics.json', 'test', 'test', 'high', 600))
        self.addCleanup(session.close, release=False)
        game = bridge or ConsoleBridge(start=start, save='test')
        with patch('orchestrator.game_session.BridgeClient', return_value=game):
            session.connect()
        return session, game, root

    # ---- switch_target

    def test_switch_moves_entry_gate_and_commits_only_on_entering_the_new_target(self):
        session, game, root = self.tas_session()
        result = session.switch_target(4, 'b')
        self.assertTrue(result['pending_entry'])
        self.assertIn('请自己用暂停菜单返回地图', result['note'])
        self.assertEqual(session.navigation.target, Piece(4, side='B'))
        self.assertEqual(session.piece, Piece(1))
        self.assertEqual(session._step_options()['action_policy']['entry_target']['maps'], [{'sid': RIDGE, 'side': 'B'}])
        state = json.loads((root / 'run_state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['navigation_remaining'], [[4, 0, None, 'B']])
        self.assertTrue(state['piece_pending'])
        self.assertEqual(json.loads((root / 'target_switch.jsonl').read_text(encoding='utf-8'))['to'], [4, 0, None, 'B'])
        self.leave_to_map(session, game)
        blocked = self.enter(session, game, CITY, 'A')            # 原目标已经不在门禁里
        self.assertEqual(blocked.result['stop'], 'entry_blocked')
        self.act(session, ['1,B', '5'], '回到选章')
        outcome = self.enter(session, game, RIDGE, 'B')
        for _ in range(3):
            if session.piece == Piece(4, side='B'):
                break
            outcome = self.act(session, ['20'], '等进入关卡')
        self.assertEqual(session.piece, Piece(4, side='B'))
        self.assertFalse(session.chapter_finished)
        self.assertTrue(any('已确认你进入' in note for note in outcome.auto_notes), outcome.auto_notes)
        state = json.loads((root / 'run_state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['navigation_remaining'], [[4, 0, None, 'B']])
        self.assertFalse(state['piece_pending'])

    def test_pending_switch_tells_the_agent_to_enter_by_itself(self):
        session, game, _ = self.tas_session()
        session.switch_target('3')
        self.leave_to_map(session, game)
        outcome = self.act(session, ['5'], '在选章界面')
        self.assertTrue(any('目标已切换为' in note for note in outcome.auto_notes), outcome.auto_notes)
        self.assertFalse(any('上一段已完成' in note for note in outcome.auto_notes))

    def test_switching_back_before_entry_cancels_and_same_target_is_refused(self):
        session, _, root = self.tas_session()
        with self.assertRaisesRegex(ActError, '已经是当前目标'):
            session.switch_target(1)
        session.switch_target(3)
        session.switch_target(5, 'C')                              # 还没进入：覆盖上一次
        self.assertEqual(session.navigation.target, Piece(5, side='C'))
        result = session.switch_target(1, 'A')
        self.assertFalse(result['pending_entry'])
        self.assertFalse(session.chapter_finished)
        self.assertEqual(session.navigation.target, Piece(1))
        state = json.loads((root / 'run_state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['navigation_remaining'], [[1, 0, None]])
        self.assertFalse(state['piece_pending'])

    def test_goto_room_explains_a_pending_switch_and_core_numbering_is_spelled_out(self):
        session, _, _ = self.tas_session()
        session.switch_target(3)
        with self.assertRaisesRegex(ActError, '还没从选章界面进入'):
            session.goto_room('a-00')
        session.switch_target(1)
        session._pending_complete = True
        with self.assertRaisesRegex(ActError, '等主控核验'):
            session.goto_room('1')
        session._pending_complete = False
        with self.assertRaisesRegex(ActError, '核心 9'):
            session.switch_target(8)

    def test_verified_completion_tells_the_agent_what_was_recorded(self):
        session, _, _ = self.tas_session()
        panel = {'scene': 'Overworld', 'menu': {'current': 'OuiChapterPanel', 'panelReady': False}}
        session._pending_complete = True
        note = session._completion_panel_note(panel)
        self.assertIn('等主控核验', note)
        self.assertNotIn('已登记', note)
        session._pending_complete = False
        session.metrics.update(chapter=CITY)
        session._chapter_complete(timed_ticks=335750000)
        notes = session._take_detour_notes()
        self.assertTrue(any('主控已核验这次通关并写进分段成绩' in n and '1975 帧' in n and '共' not in n for n in notes), notes)
        self.assertEqual(session.metrics.state.splits[-1]['ticks'], 335750000)

    def test_invalid_or_disabled_switches_change_nothing(self):
        session, _, _ = self.tas_session()
        for chapter, side in ((0, 'B'), (10, 'B'), (8, 'A'), (11, 'A'), ('不存在', 'A'), (2, 'D')):
            with self.subTest(chapter=chapter, side=side), self.assertRaises(ActError):
                session.switch_target(chapter, side)
        self.assertEqual(session.navigation.target, Piece(1))
        session._pending_complete = True
        with self.assertRaisesRegex(ActError, '正在确认通关'):
            session.switch_target(3)
        disabled, _, _ = self.tas_session(free_target=False)
        with self.assertRaisesRegex(ActError, '--free-target'):
            disabled.switch_target(3)

    def test_tools_are_registered_only_with_their_switches(self):
        cfg = RunConfig(agent='t', save='t', model='t', mode='speedrun')
        configure(cfg, ActionPermissions(restart_chapter=True, return_to_map=True, save_quit=True))
        self.assertNotIn('switch_target', game_tools(cfg))
        self.assertNotIn('console_command', game_tools(cfg))
        cfg.free_target = cfg.console_unlock = True
        self.assertIn('switch_target', game_tools(cfg))
        self.assertIn('console_command', game_tools(cfg))
        session, _, _ = self.tas_session()
        server = build_server(session)
        names = {tool.name for tool in asyncio.run(server.list_tools())}
        self.assertTrue({'switch_target', 'console_command'} <= names)
        result = asyncio.run(server.call_tool('switch_target', {'chapter': 3}))
        self.assertFalse(result.is_error, result)
        self.assertEqual(session.navigation.target, Piece(3))

    def test_cli_switches_need_untimed_continuing_single_chapter_and_resume_keeps_them(self):
        from orchestrator.run import write_run_state
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for argv in (['--chapters', '1'], ['--chapters', '1,2', '--completion-policy', 'continue'],
                         ['--chapters', '1', '--completion-policy', 'continue', '--mode', 'explore']):
                with self.subTest(argv=argv), self.assertRaises(SystemExit), patch.object(sys, 'stderr'):
                    plans.ResumeExtensionTests.parse(None, root, '--no-agent', '--no-record', '--free-target', *argv)
            cfg, _ = plans.ResumeExtensionTests.parse(None, root, '--no-agent', '--no-record', '--chapters', '1',
                                                       '--completion-policy', 'continue', '--free-target', '--console-unlock')
            self.assertTrue(cfg.free_target)
            self.assertTrue(cfg.console_unlock)
            write_run_state(root, cfg, 'session', None)
            state = json.loads((root / 'run_state.json').read_text(encoding='utf-8'))
            self.assertTrue(state['free_target'])
            self.assertTrue(state['console_unlock'])
            run = plans.ResumeExtensionTests.make_run(None, root, [[4, 0, None, 'B']], [], {
                'mode': 'speedrun', 'completion_policy': 'continue', 'free_target': True, 'console_unlock': True,
                'navigation_remaining': [[4, 0, None, 'B']]})
            cfg, _ = plans.ResumeExtensionTests.parse(None, root, '--resume', str(run))
            self.assertTrue(cfg.free_target)
            self.assertTrue(cfg.console_unlock)
            self.assertEqual(cfg.plan, [Piece(4, side='B')])

    # ---- console_command

    def test_console_is_refused_inside_a_valid_attempt_and_runs_in_practice(self):
        session, game, root = self.tas_session()
        with self.assertRaisesRegex(ActError, '计时有效'):
            session.console_command('cheat')
        self.assertEqual(game.console_calls, [])
        session.goto_room('practice')                               # 练习：计时变灰
        result = session.console_command('cheat')
        self.assertTrue(result['cheat_mode'])
        self.assertIn('已解锁全部章节', result['note'])
        result = session.console_command('HEARTS 24')
        self.assertEqual(result['hearts'], 24)
        self.assertEqual(game.console_calls, [('cheat', []), ('hearts', ['24'])])
        rows = [json.loads(line) for line in (root / 'console_commands.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['command'] for row in rows], ['cheat', 'hearts'])
        self.assertTrue(rows[0]['result']['cheat_mode'])

    def test_console_runs_outside_levels(self):
        session, game, _ = self.tas_session()
        self.leave_to_map(session, game)
        self.assertEqual(session.console_command('hearts')['hearts'], 24)
        self.assertEqual(game.console_calls, [('hearts', [])])

    def test_console_only_allows_unlock_and_heart_commands(self):
        session, game, _ = self.tas_session()
        session.goto_room('practice')
        for command in ('load 5', 'givekey', 'hearts 24 Celeste', 'hearts -1', 'hearts 1000', 'cheat now', '',
                        'hearts ２', 'x' * 41):
            with self.subTest(command=command), self.assertRaises(ActError):
                session.console_command(command)
        self.assertEqual(game.console_calls, [])
        old, _, _ = self.tas_session(bridge=ConsoleBridge(start=(CITY, 'A'), save='test', console=()))
        old.goto_room('practice')
        with self.assertRaisesRegex(ActError, '1.29.0'):
            old.console_command('cheat')
        disabled, _, _ = self.tas_session(console=False)
        with self.assertRaisesRegex(ActError, '--console-unlock'):
            disabled.console_command('cheat')


if __name__ == '__main__':
    unittest.main()
