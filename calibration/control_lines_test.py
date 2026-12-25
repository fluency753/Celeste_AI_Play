"""两条控制线（orchestrator/lines.py）：锁与最新运行按桥接端口区分、副本换线改常驻核心端口、控制台按线查状态与开跑。

只用临时目录与模拟的系统边界（命名互斥锁、端口、后台启动），不连游戏、不读写本机配置。
"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from orchestrator import lines
from orchestrator.launch_options import resume_args


def make_instance(root: Path, name='main', settings: str | None = None) -> Path:
    target = root / 'local' / 'instances' / name
    (target / 'Mods').mkdir(parents=True)
    (target / 'Saves').mkdir()
    (target / 'Celeste.exe').write_bytes(b'')
    (target / 'celeste-ai-instance.json').write_text(json.dumps(
        {'format': 1, 'name': name, 'window_title': 'Celeste AI Play'}), encoding='utf-8')
    if settings is not None:
        (target / 'Saves' / lines.RUNTIME_SETTINGS).write_bytes(settings.encode('utf-8'))
    return target


def make_run(root: Path, agent: str, stamp: str, bridge_port: int | None) -> Path:
    run = root / 'runs' / agent / stamp
    run.mkdir(parents=True)
    state = {'agent': agent, 'save': 'test'}
    if bridge_port is not None:
        state['bridge_port'] = bridge_port
    (run / 'run_state.json').write_text(json.dumps(state), encoding='utf-8')
    return run


class LineTableTests(unittest.TestCase):
    def test_default_line_keeps_the_original_mutex_name(self):
        self.assertEqual(lines.controller_mutex(47774), 'Local\\CelesteAIPlayController')
        self.assertEqual(lines.controller_mutex(), 'Local\\CelesteAIPlayController')
        self.assertEqual(lines.controller_mutex(47784), 'Local\\CelesteAIPlayController-47784')
        with self.assertRaises(ValueError):
            lines.controller_mutex('47784')

    def test_second_line_ports_do_not_overlap_the_first(self):
        first, second = lines.LINES
        self.assertEqual((first.bridge_port, first.clock_port, first.mcp_port), (47774, 47776, 47780))
        self.assertEqual((second.bridge_port, second.clock_port, second.mcp_port), (47784, 47786, 47781))
        self.assertIs(lines.by_bridge(47784), second)
        self.assertIsNone(lines.by_bridge(47790))
        with self.assertRaises(ValueError):
            lines.get(3)

    def test_ports_are_read_from_controller_arguments(self):
        self.assertEqual(lines.argv_port(['--agent', 'a', '--bridge-port', '47784'], '--bridge-port', 47774), 47784)
        self.assertEqual(lines.argv_port(['--mcp-port=47781'], '--mcp-port', 47780), 47781)
        self.assertEqual(lines.argv_port(['--resume', 'x'], '--bridge-port', 47774), 47774)
        # 与 argparse 一样，给了两次时以后面的为准（控制台在表单参数后面附上第二条线的端口）
        self.assertEqual(lines.argv_port(['--bridge-port', '47790', '--bridge-port', '47784'], '--bridge-port', 47774), 47784)


class LatestRunTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_second_line_never_moves_the_shared_latest_pointer(self):
        first = make_run(self.root, 'a', '20261214-010000', 47774)
        second = make_run(self.root, 'b', '20261214-020000', 47784)
        lines.publish_latest(first, 47774, root=self.root)
        lines.publish_latest(second, 47784, root=self.root)
        self.assertEqual((self.root / 'runs/latest.txt').read_text(encoding='utf-8'), str(first))
        self.assertEqual(lines.latest_run(root=self.root), first)
        self.assertEqual(lines.latest_run(47774, root=self.root), first)
        self.assertEqual(lines.latest_run(47784, root=self.root), second)

    def test_single_line_follows_latest_txt_exactly(self):
        # 只用第一条线（或本版以前）：latest.txt 指向的运行没写端口也算第一条线
        old = make_run(self.root, 'a', '20261201-010000', None)
        (self.root / 'runs/latest.txt').write_text(str(old), encoding='utf-8')
        self.assertEqual(lines.latest_run(47774, root=self.root), old)
        self.assertIsNone(lines.latest_run(47784, root=self.root))

    def test_runs_from_before_the_pointers_are_found_by_their_port(self):
        line_one = make_run(self.root, 'a', '20261211-010000', 47774)
        line_two = make_run(self.root, 'b', '20261212-010000', 47784)
        (self.root / 'runs/latest.txt').write_text(str(line_two), encoding='utf-8')
        self.assertEqual(lines.latest_run(47784, root=self.root), line_two)
        self.assertEqual(lines.latest_run(47774, root=self.root), line_one)

    def test_failed_publication_keeps_both_prior_owners(self):
        first = make_run(self.root, 'a', '20261214-010000', 47774)
        custom = make_run(self.root, 'b', '20261214-020000', 47888)
        failed = make_run(self.root, 'c', '20261214-030000', 47774)
        lines.publish_latest(first, root=self.root)
        lines.publish_latest(custom, 47888, root=self.root)
        write = lines._write_text
        for blocked in (lines.pointer(47774, self.root), self.root / 'runs/latest.txt'):
            def fail(path, text):
                if path == blocked:
                    raise PermissionError('fixture')
                write(path, text)
            with patch.object(lines, '_write_text', fail), self.assertRaises(PermissionError):
                lines.publish_latest(failed, root=self.root)
            self.assertEqual(lines.latest_run(root=self.root), custom)
            self.assertEqual(lines.latest_run(47774, root=self.root), first)

    def test_unpublished_startup_never_counts_as_a_legacy_run(self):
        from orchestrator import run
        first = make_run(self.root, 'a', '20261214-010000', 47784)
        with patch.object(run, 'REPO_ROOT', self.root):
            new = run.make_run_dir('b', publish=False, bridge_port=47784)
        self.assertEqual(lines.run_bridge_port(new), 47784)
        (new / 'run_state.json').write_text('{"bridge_port":47784}', encoding='utf-8')
        self.assertEqual(lines.latest_run(47784, root=self.root), first)
        with patch.object(lines, '_write_text', side_effect=PermissionError('fixture')), self.assertRaises(PermissionError):
            lines.publish_latest(new, 47784, root=self.root)
        self.assertEqual(lines.latest_run(47784, root=self.root), first)
        with patch.object(run, 'REPO_ROOT', self.root):
            custom = run.make_run_dir('c', bridge_port=47888)
        self.assertEqual(lines.run_bridge_port(custom), 47888)
        self.assertEqual(lines.latest_run(47784, root=self.root), first)

    def test_first_publication_failure_excludes_new_directory_from_legacy_lookup(self):
        first = make_run(self.root, 'a', '20261214-010000', 47774)
        custom = make_run(self.root, 'b', '20261214-020000', 47888)
        lines.publish_latest(custom, 47888, root=self.root)
        failed = make_run(self.root, 'c', '20261214-030000', 47774)
        write = lines._write_text
        def fail(path, text):
            if path.name == 'latest.txt':
                raise PermissionError('fixture')
            write(path, text)
        with patch.object(lines, '_write_text', fail), self.assertRaises(PermissionError):
            lines.publish_latest(failed, root=self.root)
        self.assertEqual(lines.latest_run(47774, root=self.root), first)
        self.assertEqual(lines.latest_run(root=self.root), custom)

    def test_restore_only_rewrites_pointers_that_still_name_the_failed_run(self):
        before = make_run(self.root, 'a', '20261214-010000', 47774)
        failed = make_run(self.root, 'a', '20261214-020000', 47774)
        lines.publish_latest(failed, 47774, root=self.root)
        lines.restore_latest(failed, before, 47774, root=self.root)
        self.assertEqual(lines.latest_run(47774, root=self.root), before)
        self.assertEqual(lines.pointer(47774, self.root).read_text(encoding='utf-8'), str(before))


class RuntimePortTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(lines, 'REPO_ROOT', self.root))
        self.personal = self.root / 'Celeste'
        self.personal.mkdir()
        (self.personal / 'Celeste.exe').write_bytes(b'')
        self.enterContext(patch.object(lines, 'first_line_dir', return_value=self.personal))
        self.running = []
        self.enterContext(patch('orchestrator.game_instance.game_processes', side_effect=lambda _d: self.running))

    def prefs(self) -> dict:
        path = self.root / 'configs' / 'local.console.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}

    def test_missing_settings_mean_default_ports(self):
        target = make_instance(self.root)
        self.assertEqual(lines.runtime_ports(target), (47774, 47776))
        self.assertIs(lines.line_of_game(target), lines.FIRST)

    def test_assigning_the_second_line_rewrites_only_the_two_ports_and_keeps_a_backup(self):
        original = 'Port: 47774\r\nClockPort: 47776\r\nOther: kept\r\n'
        target = make_instance(self.root, settings=original)
        result = lines.assign(target, 2, log=lambda _m: None)
        settings = target / 'Saves' / lines.RUNTIME_SETTINGS
        self.assertEqual(settings.read_bytes().decode('utf-8'), 'Port: 47784\r\nClockPort: 47786\r\nOther: kept\r\n')
        self.assertEqual(Path(result['backup']).read_bytes().decode('utf-8'), original)
        self.assertEqual(lines.runtime_ports(target), (47784, 47786))
        self.assertEqual(Path(self.prefs()[lines.SECOND_LINE_PREF]), target.resolve())
        self.assertEqual(lines.second_line_dir(), target.resolve())
        self.assertEqual(lines.configured(), [lines.FIRST, lines.SECOND])

        lines.assign(target, 1, log=lambda _m: None)
        self.assertEqual(lines.runtime_ports(target), (47774, 47776))
        self.assertNotIn(lines.SECOND_LINE_PREF, self.prefs())
        self.assertEqual(lines.configured(), [lines.FIRST])

    def test_a_fresh_copy_gets_a_settings_file_without_a_backup(self):
        target = make_instance(self.root)
        result = lines.assign(target, 2, log=lambda _m: None)
        self.assertIsNone(result['backup'])
        self.assertEqual((target / 'Saves' / lines.RUNTIME_SETTINGS).read_text(encoding='utf-8'),
                         'Port: 47784\nClockPort: 47786\n')

    def test_personal_install_running_game_and_first_line_game_are_refused(self):
        with self.assertRaisesRegex(ValueError, '个人安装'):
            lines.assign(self.personal, 2, log=lambda _m: None)
        target = make_instance(self.root, settings='Port: 47774\nClockPort: 47776\n')
        self.running = [4242]
        with self.assertRaisesRegex(ValueError, '正在运行'):
            lines.assign(target, 2, log=lambda _m: None)
        self.running = []
        with patch.object(lines, 'first_line_dir', return_value=target):
            with self.assertRaisesRegex(ValueError, '游戏位置'):
                lines.assign(target, 2, log=lambda _m: None)
        self.assertEqual(lines.runtime_ports(target), (47774, 47776))   # 拒绝时什么都没改
        self.assertEqual(self.prefs(), {})

    def test_second_line_launch_arguments_carry_ports_game_and_no_recording(self):
        self.assertEqual(lines.launch_argv(lines.FIRST), [])
        with self.assertRaisesRegex(ValueError, '还没有指定'):
            lines.launch_argv(lines.SECOND)
        target = make_instance(self.root)
        lines.assign(target, 2, log=lambda _m: None)
        self.assertEqual(lines.launch_argv(lines.SECOND),
                         ['--bridge-port', '47784', '--mcp-port', '47781', '--celeste-dir', str(target.resolve()),
                          '--no-record'])
        # 设置被改回默认端口（例如手动改过）时不开跑
        (target / 'Saves' / lines.RUNTIME_SETTINGS).write_text('Port: 47774\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '47774'):
            lines.launch_argv(lines.SECOND)


class ControllerLeaseTests(unittest.TestCase):
    def test_cli_controller_on_the_second_line_holds_its_own_mutex(self):
        from orchestrator.game_process import hold_cli_controller_lease

        class Kernel:
            def __init__(self):
                self.created = []

            def CreateMutexW(self, _attributes, _owner, name):
                self.created.append(name)
                return 1000 + len(self.created)

            def CloseHandle(self, _handle):
                pass

        kernel = Kernel()
        hold_cli_controller_lease({}, kernel=kernel, last_error=lambda: 0, bridge_port=47784)
        hold_cli_controller_lease({}, kernel=kernel, last_error=lambda: 0)
        self.assertEqual(kernel.created, ['Local\\CelesteAIPlayController-47784', 'Local\\CelesteAIPlayController'])


class ConsoleLineTests(unittest.TestCase):
    def setUp(self):
        from overlay import console_api
        self.api = console_api
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(console_api, 'REPO_ROOT', self.root))
        self.enterContext(patch.object(console_api, 'LAUNCH_RECORD', self.root / 'local/console/last_launch.json'))
        self.enterContext(patch.object(console_api, 'PREFS', self.root / 'configs/local.console.json'))
        self.enterContext(patch.object(console_api, 'machine_payload', return_value={}))
        self.enterContext(patch.object(console_api, 'profiles_payload', return_value={}))
        self.enterContext(patch.object(console_api, 'load_prefs', return_value={}))
        self.mutexes, self.ports = [], []
        self.enterContext(patch.object(console_api, '_mutex_exists', side_effect=lambda n: self.mutexes.append(n) or False))
        self.enterContext(patch.object(console_api, '_port_open', side_effect=lambda p: self.ports.append(p) or False))

    def test_each_line_is_checked_by_its_own_lock_and_tool_port(self):
        self.assertFalse(self.api.orchestrator_status()['running'])
        self.assertFalse(self.api.orchestrator_status(47784)['running'])
        self.assertEqual(self.mutexes, ['Local\\CelesteAIPlayController', 'Local\\CelesteAIPlayController-47784'])
        self.assertEqual(self.ports, [47780, 47781])

    def test_a_fresh_second_line_run_does_not_make_the_first_line_busy(self):
        run = make_run(self.root, 'b', '20261214-020000', 47784)
        lines.publish_latest(run, 47784, root=self.root)
        import time
        (run / 'metrics.json').write_text(json.dumps({'written_wall': time.time()}), encoding='utf-8')
        self.assertTrue(self.api.orchestrator_status(47784)['running'])
        self.assertFalse(self.api.orchestrator_status(47774)['running'])
        self.assertTrue(self.api.any_running())

    def test_custom_startup_routes_lights_and_release_before_run_state(self):
        from orchestrator import run
        with patch.object(run, 'REPO_ROOT', self.root):
            startup = run.make_run_dir('fixture', bridge_port=47888)
        self.assertFalse((startup / 'run_state.json').exists())
        with (patch.object(self.api, 'game_status', side_effect=lambda p: {'running': True, 'active': True, 'port': p}),
              patch.object(self.api, 'obs_status', return_value={}), patch.object(self.api, '_manual_release_target', None),
              patch('orchestrator.lines.second_line_dir', return_value=None),
              patch('orchestrator.gamepaths._configured_sources', return_value=[])):
            shown = self.api.status()
        self.assertEqual(shown['game']['port'], 47888)
        self.assertEqual(shown['lines'][0]['game']['port'], 47888)
        self.assertEqual(shown['release_target'], {'run': str(startup), 'bridge_port': 47888})
        with (patch.object(self.api, '_mutex_exists', side_effect=lambda name: name.endswith('-47888')),
              patch.object(self.api, 'game_status', side_effect=lambda p: {'running': True, 'active': p == 47774, 'port': p}),
              patch.object(self.api, 'obs_status', return_value={}), patch.object(self.api, '_manual_release_target', None),
              patch('orchestrator.lines.second_line_dir', return_value=None),
              patch('orchestrator.gamepaths._configured_sources', return_value=[]),
              patch('tools.bridge_client.BridgeClient') as bridge):
            shown = self.api.status()
            self.assertTrue(shown['orchestrator']['running'])
            self.assertEqual(shown['release_target'], {'run': str(startup), 'bridge_port': 47888})
            with self.assertRaisesRegex(ValueError, '主控还在运行'):
                self.api.release()
            bridge.assert_not_called()

    def test_a_run_on_a_custom_bridge_port_belongs_to_the_first_line(self):
        own = make_run(self.root, 'own', '20261214-010000', 47774)
        custom = make_run(self.root, 'custom', '20261214-020000', 47888)
        (custom / 'run_state.json').write_text(json.dumps(
            {'agent': 'custom', 'save': 'test', 'bridge_port': 47888, 'mcp_port': 47891}), encoding='utf-8')
        lines.publish_latest(own, 47774, root=self.root)
        lines.publish_latest(custom, 47888, root=self.root)
        busy = set()        # 正开着的主控锁与工具端口
        with (patch.object(self.api, '_mutex_exists', side_effect=lambda name: name in busy),
              patch.object(self.api, '_port_open', side_effect=lambda port: port in busy),
              patch.object(self.api, 'game_status', side_effect=lambda port: {'running': True, 'active': port == 47888, 'port': port}),
              patch.object(self.api, 'obs_status', return_value={}), patch.object(self.api, '_manual_release_target', None),
              patch('orchestrator.lines.second_line_dir', return_value=self.root / 'copy'),
              patch('orchestrator.gamepaths._configured_sources', return_value=[]),
              patch('tools.bridge_client.BridgeClient') as bridge):
            bridge.return_value.call.return_value = {}
            for held in ('Local\\CelesteAIPlayController-47888', 47891):     # 锁或它自己的工具端口，任一个在就算在跑
                with self.subTest(held=held):
                    busy.clear()
                    busy.add(held)
                    shown = self.api.status()
                    self.assertEqual(shown['run']['dir'], str(custom))
                    self.assertTrue(shown['orchestrator']['running'])
                    self.assertEqual(shown['release_target'], {'run': str(custom), 'bridge_port': 47888})
                    first, second = shown['lines']
                    self.assertEqual((first['running'], first['agent'], first['game']['port']), (True, 'custom', 47888))
                    self.assertFalse(second['running'])
                    self.assertTrue(self.api.any_running())
                    with self.assertRaisesRegex(ValueError, '主控还在运行'):
                        self.api.release()
            bridge.assert_not_called()
            busy.clear()
            busy.add(47780)         # 它停了，第一条线自己的主控还在跑
            shown = self.api.status()
            self.assertEqual((shown['run']['dir'], shown['orchestrator']['running']), (str(own), True))
            from overlay import server
            with patch.object(server, 'REPO_ROOT', self.root):
                self.assertEqual(server.current_run(None, server.requested_line(47774)).resolve(), own.resolve())
            busy.clear()            # 都停了：回到最近一次运行，可以交还它的游戏
            shown = self.api.status()
            self.assertEqual((shown['run']['dir'], shown['orchestrator']['running']), (str(custom), False))
            self.assertFalse(self.api.any_running())
            self.assertTrue(self.api.release(expected_target=shown['release_target'])['released'])
            self.assertEqual(bridge.call_args.kwargs['port'], 47888)
            self.assertIsNone(self.api.status(47784)['run']['dir'])

    def test_launch_records_are_kept_per_line(self):
        self.assertEqual(self.api.launch_record(47774), self.api.LAUNCH_RECORD)
        self.assertEqual(self.api.launch_record(47784).name, 'last_launch-47784.json')

    def test_starting_on_the_second_line_adds_its_arguments_and_checks_only_that_line(self):
        launched = []
        with (patch('orchestrator.launch_options.build', return_value=['--agent', 'x', '--save', 'test']),
              patch('orchestrator.lines.launch_argv', side_effect=lambda line: ['--bridge-port', '47784'] if line.number == 2 else []) as extra,
              patch.object(self.api, '_profile', return_value='default'),
              patch.object(self.api, '_launch', side_effect=lambda argv, port: launched.append((argv, port)) or {})):
            actual = self.api.start({}, bridge_port=47784)
            self.api.start({})
            with patch('orchestrator.launch_options.normalize', return_value={}):
                self.assertEqual(self.api.preview({}, bridge_port=47784)['command'], actual['command'])
        self.assertEqual(launched[0], (['--agent', 'x', '--save', 'test', '--bridge-port', '47784'], 47784))
        self.assertEqual(extra.call_args_list[0].args, (lines.SECOND,))
        self.assertEqual(extra.call_args_list[1].args, (lines.FIRST,))
        with self.assertRaises(ValueError):
            self.api.start({}, bridge_port=47790)

    def test_first_line_cannot_override_its_port_with_the_second_line(self):
        with (patch('orchestrator.launch_options.build', return_value=['--bridge-port', '47784']) as build,
              patch('orchestrator.launch_options.normalize', return_value={}),
              patch.object(self.api, '_profile', return_value='default'), patch.object(self.api, '_launch') as launch):
            for entry in (self.api.preview, self.api.start):
                with self.assertRaisesRegex(ValueError, '第二条线'):
                    entry({})
            launch.assert_not_called()
            build.return_value = ['--bridge-port', '47888']
            self.assertIn('47888', self.api.preview({})['command'])

    def test_invalid_lower_priority_directory_does_not_override_the_selected_game(self):
        import os
        from orchestrator.saves import inventory
        second = make_instance(self.root, 'copy')
        (second / 'Saves' / '4.celeste').write_text('<SaveData><Name>copy</Name></SaveData>', encoding='utf-8')
        for value in (0, 1):
            with (patch.dict(os.environ, {'CELESTE_DIR': str(second)}),
                  patch('orchestrator.gamepaths._console_prefs', return_value={'celeste_dir': value}),
                  patch('orchestrator.gamepaths._deploy_answers', return_value={})):
                self.assertEqual(inventory(), [{'slot': 4, 'name': 'copy'}])

    def test_excluded_second_copy_cannot_mask_invalid_first_line_configuration(self):
        import os
        second = make_instance(self.root, 'copy')
        deployed = make_instance(self.root)
        with (patch.dict(os.environ, {'CELESTE_DIR': str(second)}),
              patch('orchestrator.gamepaths._console_prefs', return_value={'celeste_dir': 1}),
              patch('orchestrator.gamepaths._deploy_answers', return_value={'celeste_dir': str(deployed)}),
              patch('orchestrator.lines.second_line_dir', return_value=second)):
            self.assertIn('celeste_dir', self.api.options()['saves_error'])
            self.assertEqual(self.api.options(47784)['save_game_dir'], str(second))

    def test_invalid_first_directory_type_still_lists_second_line(self):
        import os
        second = make_instance(self.root, 'copy')
        (second / 'Saves' / '3.celeste').write_text('<SaveData><Name>copy</Name></SaveData>', encoding='utf-8')
        with (patch.dict(os.environ, {'CELESTE_DIR': ''}),
              patch('orchestrator.gamepaths._deploy_answers', return_value={}),
              patch('orchestrator.gamepaths._console_prefs', return_value={'celeste_dir': 1}),
              patch('orchestrator.lines.second_line_dir', return_value=second),
              patch.object(self.api, 'game_status', return_value={})):
            self.assertIn('celeste_dir', self.api.options()['saves_error'])
            self.assertEqual(self.api.options(47784)['saves'], [{'slot': 3, 'name': 'copy'}])
            self.assertEqual([row['game_dir'] for row in self.api.lines_payload()], [None, str(second)])

    def test_bad_first_save_path_does_not_disable_second_line(self):
        first = make_instance(self.root)
        (first / 'everest-env.txt').write_text(f'EVEREST_SAVEPATH={self.root / "outside"}', encoding='utf-8')
        second = make_instance(self.root, 'copy')
        (second / 'Saves' / '3.celeste').write_text('<SaveData><Name>copy</Name></SaveData>', encoding='utf-8')
        with (patch('orchestrator.gamepaths._celeste_sources', return_value=[(first, 'console')]),
              patch('orchestrator.lines.second_line_dir', return_value=second)):
            self.assertIn('EVEREST_SAVEPATH', self.api.options()['saves_error'])
            self.assertEqual(self.api.options(47784)['saves'], [{'slot': 3, 'name': 'copy'}])
            with self.assertRaisesRegex(ValueError, 'EVEREST_SAVEPATH'):
                self.api.start({})

    def test_manual_directory_and_line_bar_exclude_the_second_copy(self):
        second = make_instance(self.root, 'copy')
        first = make_instance(self.root)
        with (patch.object(self.api, 'PREFS', self.root / 'prefs.json'),
              patch('orchestrator.gamepaths._configured_sources', return_value=[(second, 'console'), (first, 'deploy')]),
              patch('orchestrator.gamepaths.running_game_dir', side_effect=AssertionError('unexpected lookup')),
              patch('orchestrator.lines.second_line_dir', return_value=second),
              patch.object(self.api, 'game_status', return_value={})):
            with self.assertRaisesRegex(ValueError, '第二条线'):
                self.api.save_prefs({'celeste_dir': str(second)})
            self.assertFalse(self.api.PREFS.exists())
            self.assertEqual([row['game_dir'] for row in self.api.lines_payload()], [str(first), str(second)])

    def test_first_line_without_a_save_hint_rejects_the_only_second_copy(self):
        with (patch('orchestrator.gamepaths._celeste_sources', return_value=[(self.root / 'copy', 'running')]),
              patch('orchestrator.lines.second_line_dir', return_value=self.root / 'copy'),
              patch.object(self.api, '_launch') as launch, patch('orchestrator.game_instance.launch') as game):
            for entry in (self.api.preview, self.api.start):
                with self.assertRaisesRegex(ValueError, '第一条线'):
                    entry({})
            with self.assertRaisesRegex(ValueError, '第一条线'):
                self.api.instance_launch()
            for extra in (['--bridge-port', '47784'], ['--celeste-dir=copy']):
                with self.assertRaisesRegex(ValueError, '追加参数'):
                    self.api.start({}, extra=extra)
            launch.assert_not_called()
            game.assert_not_called()

    def test_start_refuses_saves_from_a_replaced_instance(self):
        with (patch('orchestrator.launch_options.build', return_value=['--agent', 'x']),
              patch('orchestrator.lines.launch_argv', return_value=['--celeste-dir', 'new', '--no-record']),
              patch.object(self.api, '_profile', return_value='default'),
              patch.object(self.api, '_launch') as launch):
            with self.assertRaisesRegex(ValueError, '游戏目录已变化'):
                self.api.start({}, bridge_port=47784, save_game_dir='old')
            launch.assert_not_called()

    def test_recording_start_is_refused_while_the_other_line_runs(self):
        busy = {47774: False, 47784: True}
        with (patch('orchestrator.launch_options.build', return_value=['--agent', 'x', '--record']),
              patch.object(self.api, '_profile', return_value='default'),
              patch.object(self.api, 'orchestrator_status', side_effect=lambda port=47774: {'running': busy[port]}),
              patch.object(self.api, '_launch', return_value={}) as launch):
            with self.assertRaisesRegex(ValueError, '不同时录像'):
                self.api.start({})
            launch.assert_not_called()
            with patch('orchestrator.launch_options.build', return_value=['--agent', 'x', '--no-record']):
                self.api.start({})
            launch.assert_called_once()

    def test_a_label_playing_on_the_other_line_cannot_be_started_or_resumed(self):
        # 同一个标签是同一个容器：第二条线照样开跑的话，会把第一条线正在玩的智能体关掉
        busy = {'Local\\CelesteAIPlayController', 'Local\\celeste-agent-shared-explore'}
        rows = [{'dir': str(self.root / name), 'agent': name, 'mode': 'explore', 'resumable': True, 'parked': False,
                 'bridge_port': 47784} for name in ('shared', 'another')]
        def start(agent, mode='explore', *more):
            with (patch('orchestrator.launch_options.build', return_value=['--agent', agent, '--mode', mode, *more]),
                  patch('orchestrator.lines.launch_argv', return_value=['--bridge-port', '47784', '--no-record'])):
                self.api.start({}, bridge_port=47784)
        with (patch.object(self.api, '_mutex_exists', side_effect=lambda name: name in busy),
              patch.object(self.api, '_profile', return_value='default'), patch.object(self.api, 'runs', return_value=rows),
              patch('orchestrator.launch_options.resume_args', return_value=['--agent', 'x']),
              patch.object(self.api, '_launch', return_value={}) as launch):
            with self.assertRaisesRegex(ValueError, '正在用智能体标签 shared'):
                start('shared')
            with self.assertRaisesRegex(ValueError, '智能体标签 shared，等那边结束再续跑'):
                self.api.resume(rows[0]['dir'])
            launch.assert_not_called()
            start('another')
            start('shared', 'speedrun')                 # 速通和探索是两个容器
            start('shared', 'explore', '--no-agent')
            self.api.resume(rows[1]['dir'])
            busy.clear()
            start('shared')
            self.assertEqual(launch.call_count, 5)

    def test_a_busy_line_is_reported_before_its_own_label(self):
        busy = {'Local\\CelesteAIPlayController-47784', 'Local\\celeste-agent-x-explore'}
        with (patch('orchestrator.launch_options.build', return_value=['--agent', 'x', '--mode', 'explore', '--no-record']),
              patch('orchestrator.lines.launch_argv', return_value=['--bridge-port', '47784']),
              patch.object(self.api, '_mutex_exists', side_effect=lambda name: name in busy),
              patch.object(self.api, '_profile', return_value='default'),
              self.assertRaisesRegex(ValueError, '第二条线已有主控在运行')):
            self.api.start({}, bridge_port=47784)

    def test_line_buttons_appear_only_with_a_second_line(self):
        def latest(port=None, root=None):
            self.assertNotEqual(port, 47784, '不该为没启用的第二条线翻找运行')
            return None
        with (patch('orchestrator.lines.second_line_dir', return_value=None),
              patch('orchestrator.gamepaths._configured_sources', return_value=[]),
              patch.object(self.api, 'game_status', return_value={'running': False}),
              patch('orchestrator.lines.latest_run', side_effect=latest)):
            rows = self.api.lines_payload()
        self.assertEqual([r['number'] for r in rows], [1])
        copy = self.root / 'copy'
        with (patch('orchestrator.lines.second_line_dir', return_value=copy),
              patch('orchestrator.gamepaths._configured_sources', return_value=[]),
              patch.object(self.api, 'game_status', return_value={'running': False})):
            rows = self.api.lines_payload()
        self.assertEqual([(r['number'], r['bridge_port'], r['game_dir'], r['running']) for r in rows],
                         [(1, 47774, None, False), (2, 47784, str(copy), False)])

    def test_the_start_form_lists_the_saves_of_the_selected_line(self):
        for game, slot, name in (('own', 0, 'mine'), ('copy', 3, 'spare')):
            (self.root / game / 'Saves').mkdir(parents=True)
            (self.root / game / 'Saves' / f'{slot}.celeste').write_text(f'<SaveData><Name>{name}</Name></SaveData>', encoding='utf-8')
        with (patch('orchestrator.gamepaths._celeste_sources', return_value=[(self.root / 'copy', 'running'), (self.root / 'own', 'steam')]) as found,
              patch('orchestrator.lines.second_line_dir', return_value=self.root / 'copy')):
            selected = self.api.options()
            self.assertEqual(selected['saves'], [{'slot': 0, 'name': 'mine'}])
            self.assertEqual(selected['save_game_dir'], str(self.root / 'own'))
            self.assertEqual(selected['game']['path'], str(self.root / 'own'))
            with patch('orchestrator.game_instance.launch') as launch:
                self.api.instance_launch()
                launch.assert_called_once_with(self.root / 'own', background=True)
            found.return_value = [(self.root / 'new', 'running')]
            with patch.object(self.api, '_profile', return_value='default'), self.assertRaisesRegex(ValueError, '游戏目录已变化'):
                self.api.start({}, save_game_dir=selected['save_game_dir'])
            self.assertEqual(self.api.options(47784)['saves'], [{'slot': 3, 'name': 'spare'}])
        with patch('orchestrator.lines.second_line_dir', return_value=None):
            shown = self.api.options(47784)
        self.assertEqual((shown['saves'], '还没有指定第二条线' in shown['saves_error']), ([], True))

    def test_line_assignment_refuses_while_that_line_runs(self):
        with patch.object(self.api, 'orchestrator_status', return_value={'running': True}):
            with self.assertRaisesRegex(ValueError, '第二条线'):
                self.api.line_assign({'dir': str(self.root), 'line': 2})
        with self.assertRaises(ValueError):
            self.api.line_assign({'dir': str(self.root), 'line': 5})


class ServerLineTests(unittest.TestCase):
    def test_query_line_selects_only_known_non_default_lines(self):
        from overlay.server import line_port, requested_line
        self.assertIsNone(requested_line(None))
        self.assertIsNone(requested_line('47774'))
        self.assertEqual(requested_line('47784'), 47784)
        self.assertEqual(line_port(None), 47774)
        self.assertEqual(line_port(47784), 47784)
        for bad in ('47790', 'x', '-1'):
            with self.assertRaises(ValueError):
                requested_line(bad)


class ServerControlLineTests(unittest.TestCase):
    """HUD 服务的 /api/control 与 /hud/state：不带 line 时照旧跟随 runs/latest.txt，带 line 时看那条线的运行。"""

    def setUp(self):
        import threading
        from orchestrator.control import RunControl
        from overlay.server import ThreadingHTTPServer, make_handler
        # 接口给出的运行目录是展开过的完整路径；Windows 的临时目录可能是缩写（RUNNER~1），先展开再比
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch('overlay.server.REPO_ROOT', self.root))
        self.enterContext(patch.object(lines, 'REPO_ROOT', self.root))
        self.first = make_run(self.root, 'a', '20261214-010000', 47774)
        self.second = make_run(self.root, 'b', '20261214-020000', 47784)
        lines.publish_latest(self.first, 47774, root=self.root)
        lines.publish_latest(self.second, 47784, root=self.root)
        for run in (self.first, self.second):
            RunControl(run).heartbeat(note_control=True)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(None))
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(lambda: (self.server.shutdown(), worker.join(3), self.server.server_close()))

    def get(self, path):
        from urllib.request import urlopen
        with urlopen(f'http://127.0.0.1:{self.server.server_port}{path}', timeout=10) as response:
            return json.load(response)

    def post(self, body):
        from urllib.request import Request, urlopen
        request = Request(f'http://127.0.0.1:{self.server.server_port}/api/control', data=json.dumps(body).encode(),
                          headers={'Content-Type': 'application/json'})
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    def test_views_follow_the_requested_line(self):
        default = self.get('/api/control')
        self.assertEqual(default['run'], str(self.first))
        self.assertTrue(default['session_management'])
        second = self.get('/api/control?line=47784')
        self.assertEqual(second['run'], str(self.second))
        self.assertFalse(second['session_management'])
        self.assertEqual(second['sessions'], [])
        self.assertTrue(second['control']['connected'])
        self.assertEqual(self.get('/hud/state?line=47784')['run'], str(self.second))
        self.assertEqual(self.get('/hud/state')['run'], str(self.first))
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as error:
            self.get('/api/control?line=47790')
        with error.exception:
            self.assertEqual(error.exception.code, 400)

    def test_appending_a_map_goal_uses_the_catalog_and_receipt_of_the_selected_line(self):
        from urllib.error import HTTPError
        from orchestrator.control import RunControl
        maps = {run: [{'sid': f'Collab/{run.parent.name}/Map', 'mode': 0}] for run in (self.first, self.second)}
        for run, rows in maps.items():
            (run / 'campaign_catalog.json').write_text(json.dumps({'maps': rows}), encoding='utf-8')
            RunControl(run).heartbeat(map_task_append_control=True)
        self.assertEqual(self.get('/api/control/map-catalog'), {'run': str(self.first), 'maps': maps[self.first]})
        self.assertEqual(self.get('/api/control/map-catalog?line=47784'), {'run': str(self.second), 'maps': maps[self.second]})
        with self.assertRaises(HTTPError) as error:
            self.get('/api/control/map-catalog?line=47790')
        with error.exception:
            self.assertEqual(error.exception.code, 400)
        goal = json.dumps({'goal': {'kind': 'clear', 'map': maps[self.second][0]}, 'expected_total': 1})
        ident = self.post({'run': str(self.second), 'kind': 'map_task_append', 'text': goal, 'line': 47784, 'chat_only': False})['id']
        self.assertEqual([row['text'] for row in RunControl(self.second).pending()], [goal])
        self.assertEqual(RunControl(self.first).pending(), [])
        RunControl(self.second).mark(ident, 'submitted', '已追加地图目标')
        receipt = self.get(f'/api/control?line=47784&map_append_id={ident}')['control']['map_append_receipt']
        self.assertEqual((receipt['id'], receipt['detail']), (ident, '已追加地图目标'))

    def test_messages_reach_only_the_selected_line(self):
        from urllib.error import HTTPError
        from orchestrator.control import RunControl
        self.post({'run': str(self.second), 'kind': 'note', 'text': '第二条线的留言', 'line': 47784})
        self.assertEqual([a['text'] for a in RunControl(self.second).pending()], ['第二条线的留言'])
        self.assertEqual(RunControl(self.first).pending(), [])
        # 页面还以为自己在第二条线上、请求却没带 line：当作第一条线，运行对不上就拒绝
        with self.assertRaises(HTTPError) as error:
            self.post({'run': str(self.second), 'kind': 'note', 'text': 'x'})
        with error.exception:
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(HTTPError) as error:
            self.post({'run': str(self.second), 'kind': 'switch', 'text': 'x', 'line': 47784})
        with error.exception:
            self.assertIn('会话管理', json.load(error.exception)['error'])


@unittest.skipUnless(__import__('shutil').which('node'), '需要 Node.js 运行页面函数')
class ConsoleLineBarTests(unittest.TestCase):
    """控制台顶部的控制线按钮：只有一条线时不出现、请求不带参数；有两条时可选，选中第二条后请求带 line。"""

    def test_line_bar_and_queries(self):
        import subprocess
        page = (Path(__file__).resolve().parents[1] / 'overlay' / 'console.html').read_text(encoding='utf-8')
        start = page.index('const FIRST_LINE = 47774;')
        end = page.index('async function selectLine(')
        harness = r"""
const source = require("fs").readFileSync(0, "utf8");
function el() { return {hidden: false, children: [], replaceChildren(...c) { this.children = c; }}; }
const els = {lineBar: el()};
const $ = id => els[id];
const document = {createElement() { return {attrs: {}, children: [], className: "", title: "", type: "",
  setAttribute(k, v) { this.attrs[k] = v; }, append(...c) { this.children.push(...c); }, addEventListener() {}}; }};
const ui = {line: 47774, status: {orchestrator: {running: false}, lines: [
  {number: 1, label: "第一条线", bridge_port: 47774, mcp_port: 47780, running: false}]}};
function running() { return !!(ui.status && ui.status.orchestrator && ui.status.orchestrator.running); }
eval(source);
function selectLine(port){ ui.line=port;renderLineBar(); }
const out = {};
renderLineBar(); out.single = {hidden: els.lineBar.hidden, query: lineQuery()};
ui.status.lines.push({number: 2, label: "第二条线", bridge_port: 47784, mcp_port: 47781, running: true, agent: "opus"});
renderLineBar(); out.both = {hidden: els.lineBar.hidden, buttons: els.lineBar.children.length, any: anyRunning(),
  pressed: els.lineBar.children.map(b => b.attrs["aria-pressed"]), text: els.lineBar.children[1].children[1]};
ui.line = 47784; out.second = {query: lineQuery(), amp: lineQuery("&")};
ui.status.lines.pop(); renderLineBar(); out.fallback = {line: ui.line, hidden: els.lineBar.hidden};
console.log(JSON.stringify(out));
"""
        result = subprocess.run(['node', '-e', harness], input=page[start:end], capture_output=True, text=True,
                                encoding='utf-8', timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out['single'], {'hidden': True, 'query': ''})
        self.assertEqual(out['both']['hidden'], False)
        self.assertEqual(out['both']['buttons'], 2)
        self.assertTrue(out['both']['any'])
        self.assertEqual(out['both']['pressed'], ['true', 'false'])
        self.assertEqual(out['both']['text'], '第二条线 · 运行中 · opus')
        self.assertEqual(out['second'], {'query': '?line=47784', 'amp': '&line=47784'})
        self.assertEqual(out['fallback'], {'line': 47774, 'hidden': True})   # 第二条线撤掉后回到第一条

    def test_requests_carry_the_selected_line(self):
        page = (Path(__file__).resolve().parents[1] / 'overlay' / 'console.html').read_text(encoding='utf-8')
        for needle in ('getJSON("/api/console/status" + lineQuery())', 'getJSON("/hud/state" + lineQuery())',
                       'getJSON("/api/control/map-catalog" + lineQuery())',
                       'const query = new URLSearchParams(lineQuery());', 'getJSON("/api/control" + (query.size ? "?" + query : ""))',
                       'postJSON("/api/console/start", { options: formOptions(), line: ui.line, save_game_dir: ui.options.save_game_dir })',
                       'postJSON("/api/console/release", { line: ui.line, target: (ui.status || {}).release_target })'):
            self.assertIn(needle, page)
        import re
        bodies = re.findall(r'postJSON\("/api/control", \{([^}]*)\}', page)
        self.assertGreaterEqual(len(bodies), 2)
        for body in bodies:                      # 发给智能体的每个控制请求都带上选中的线
            self.assertIn('line: ui.line', body)


class ResumeArgsTests(unittest.TestCase):
    def test_resume_keeps_the_line_ports_and_game_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run = make_run(root, 'b', '20261214-020000', 47784)
        (run / 'run_state.json').write_text(json.dumps({
            'agent': 'b', 'save': 'test', 'engine': 'claude', 'bridge_port': 47784, 'mcp_port': 47781,
            'celeste_dir': r'D:\game\instances\main'}), encoding='utf-8')
        with patch('orchestrator.launch_options.REPO_ROOT', root):
            argv = resume_args(run)
        self.assertEqual(argv[argv.index('--bridge-port') + 1], '47784')
        self.assertEqual(argv[argv.index('--mcp-port') + 1], '47781')
        self.assertEqual(argv[argv.index('--celeste-dir') + 1], r'D:\game\instances\main')

    def test_first_line_resume_arguments_are_unchanged(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run = make_run(root, 'a', '20261214-010000', 47774)
        with patch('orchestrator.launch_options.REPO_ROOT', root):
            argv = resume_args(run)
        self.assertEqual(argv, ['--agent', 'a', '--save', 'test', '--resume', str(run.resolve()), '--bridge-port', '47774'])


if __name__ == '__main__':
    unittest.main()
