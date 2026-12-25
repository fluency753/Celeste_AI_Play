"""AI 专用游戏副本：创建与更新只动副本、身份核验、OBS 按副本窗口标题采集（orchestrator/game_instance.py）。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import DEFAULT, patch

from orchestrator import game_instance, gamepaths
from orchestrator.bridge_requirements import validate_bridge


VANILLA_SETTINGS = b'\xef\xbb\xbf<Settings>\r\n  <LaunchWithFMODLiveUpdate>true</LaunchWithFMODLiveUpdate>\r\n  <!-- <LaunchWithFMODLiveUpdate>true</LaunchWithFMODLiveUpdate> -->\r\n  <LaunchInDebugMode>true</LaunchInDebugMode>\r\n</Settings>\r\n'
EVEREST_SETTINGS = b'\xef\xbb\xbfLaunchWithFMODLiveUpdateInEverest: true # audio work\r\nDebugModeInEverest: true\r\n'


def setUpModule():
    setting = patch.dict(os.environ, {'EVEREST_SAVEPATH': ''})
    setting.start()
    unittest.addModuleCleanup(setting.stop)


def fake_game(root: Path) -> Path:
    """一个最小的个人安装：游戏本体、个人 Mod 与存档、日志和备份。"""
    root.mkdir(parents=True)
    (root / 'Celeste.exe').write_bytes(b'exe')
    (root / 'Celeste.dll').write_bytes(b'dll')
    (root / 'Content/Maps').mkdir(parents=True)
    (root / 'Content/Maps/1.bin').write_bytes(b'map')
    (root / 'log.txt').write_text('personal log', encoding='utf-8')
    (root / 'Celeste.tas').write_text('tas', encoding='utf-8')
    for module in ('CelesteAIRuntime', 'CelesteAIBridge', 'SpringCollab2020.zip'):
        target = root / 'Mods' / module
        if module.endswith('.zip'):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b'zip')
        else:
            (target / 'bin').mkdir(parents=True)
            (target / 'everest.yaml').write_text(f'- Name: {module}\n', encoding='utf-8')
    (root / 'Mods/blacklist.txt').write_text('x', encoding='utf-8')
    (root / 'Saves').mkdir()
    for name in ('0.celeste', '8.celeste', 'settings.celeste', 'modsettings-Everest.celeste', 'modsettings-Foo.celeste'):
        (root / 'Saves' / name).write_text(name, encoding='utf-8')
    (root / 'Backups').mkdir()
    (root / 'Backups/old.celeste').write_text('b', encoding='utf-8')
    return root


class CreateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = fake_game(self.root / 'Steam/Celeste')

    def test_copy_keeps_only_game_ai_mods_and_initial_settings(self):
        marker = game_instance.create('main', self.source, self.root / 'instances/main', log=lambda _: None)
        target = Path(marker['dir'])
        self.assertTrue((target / 'Celeste.exe').is_file())
        self.assertEqual((target / 'Content/Maps/1.bin').read_bytes(), b'map')
        self.assertEqual(sorted(p.name for p in (target / 'Mods').iterdir()), ['CelesteAIBridge', 'CelesteAIRuntime'])
        self.assertEqual(sorted(p.name for p in (target / 'Saves').iterdir()),
                         ['modsettings-Everest.celeste', 'settings.celeste'])   # 不复制任何存档
        for absent in ('log.txt', 'Celeste.tas', 'Backups'):
            self.assertFalse((target / absent).exists(), absent)
        self.assertEqual((target / 'steam_appid.txt').read_text(encoding='ascii'), '480')
        self.assertEqual(game_instance.info(target)['window_title'], 'Celeste AI Play')
        self.assertEqual(marker['missing_mods'], [])
        # 源安装原样
        self.assertTrue((self.source / 'Saves/8.celeste').is_file())
        self.assertFalse((self.source / game_instance.MARKER).exists())

    def test_refuses_unsafe_targets_and_sources(self):
        target = self.root / 'instances/main'
        target.mkdir(parents=True)
        (target / 'keep.txt').write_text('x', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '已存在且不为空'):
            game_instance.create('main', self.source, target, log=lambda _: None)
        with self.assertRaisesRegex(ValueError, '源安装里面'):
            game_instance.create('main', self.source, self.source / 'ai', log=lambda _: None)
        with self.assertRaisesRegex(ValueError, '名字'):
            game_instance.create('../x', self.source, self.root / 'y', log=lambda _: None)
        with self.assertRaisesRegex(ValueError, '冒号'):
            game_instance.create('x', self.source, self.root / 'y', title='a:b', log=lambda _: None)
        made = game_instance.create('copy', self.source, self.root / 'instances/copy', log=lambda _: None)
        with self.assertRaisesRegex(ValueError, '本身就是 AI 副本'):
            game_instance.create('again', made['dir'], self.root / 'instances/again', log=lambda _: None)

    def test_creation_turns_off_both_live_update_settings_in_the_copy(self):
        source_saves = self.source / 'Saves'
        vanilla = source_saves / 'settings.celeste'
        everest = source_saves / 'modsettings-Everest.celeste'
        vanilla.write_bytes(VANILLA_SETTINGS)
        everest.write_bytes(EVEREST_SETTINGS)
        marker = game_instance.create('ai', self.source, self.root / 'instance', log=lambda _: None)
        saves = Path(marker['dir']) / 'Saves'
        self.assertEqual((saves / vanilla.name).read_bytes(), VANILLA_SETTINGS.replace(b'>true<', b'>false<', 1))
        self.assertEqual((saves / everest.name).read_bytes(), EVEREST_SETTINGS.replace(b': true', b': false', 1))
        self.assertEqual(vanilla.read_bytes(), VANILLA_SETTINGS)
        self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS)

    def test_creation_can_retry_after_an_unreadable_setting(self):
        everest = self.source / 'Saves/modsettings-Everest.celeste'
        everest.write_bytes(b'LaunchWithFMODLiveUpdateInEverest: [')
        target = self.root / 'instance'
        target.mkdir()
        with self.assertRaisesRegex(RuntimeError, '无法读取 Everest YAML'):
            game_instance.create('ai', self.source, target, log=lambda _: None)
        self.assertEqual(list(target.iterdir()), [])
        everest.write_bytes(EVEREST_SETTINGS)
        marker = game_instance.create('ai', self.source, target, log=lambda _: None)
        self.assertEqual(Path(marker['dir']), target.resolve())

    def test_creation_does_not_inherit_shared_everest_paths(self):
        target = self.root / 'instance'
        (self.source / 'EverestXDGFlag').touch()
        env_file = self.source / 'everest-env.txt'
        env_file.write_text("EVEREST_SAVEPATH!=..\n", encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'EVEREST_SAVEPATH'):
            game_instance.create('ai', self.source, target, log=lambda _: None)
        self.assertFalse(target.exists())
        env_file.write_text("EVEREST_LOG_FILENAME=game.log\n", encoding='utf-8')
        game_instance.create('ai', self.source, target, log=lambda _: None)
        self.assertFalse((target / 'EverestXDGFlag').exists())
        self.assertEqual((target / env_file.name).read_bytes(), env_file.read_bytes())

    def test_creation_copies_legacy_everest_preferences_without_other_mod_settings(self):
        (self.source / 'Saves/modsettings-Everest.celeste').unlink()
        legacy = self.source / 'ModSettings-OBSOLETE'
        legacy.mkdir()
        (legacy / 'Everest.yaml').write_bytes(EVEREST_SETTINGS)
        (legacy / 'PrivateMod.yaml').write_text('private', encoding='utf-8')
        target = self.root / 'instance'
        game_instance.create('ai', self.source, target, log=lambda _: None)
        self.assertEqual((target / 'Saves/modsettings-Everest.celeste').read_bytes(),
                         EVEREST_SETTINGS.replace(b': true', b': false', 1))
        self.assertEqual((legacy / 'Everest.yaml').read_bytes(), EVEREST_SETTINGS)
        self.assertFalse((target / legacy.name).exists())

    def test_missing_ai_mods_are_reported(self):
        for module in ('CelesteAIRuntime', 'CelesteAIBridge'):
            (self.source / 'Mods' / module / 'everest.yaml').unlink()
        marker = game_instance.create('main', self.source, self.root / 'i', log=lambda _: None)
        self.assertEqual(marker['missing_mods'], ['CelesteAIRuntime', 'CelesteAIBridge'])

    def test_update_refreshes_the_game_but_keeps_instance_state(self):
        marker = game_instance.create('main', self.source, self.root / 'i', log=lambda _: None)
        target = Path(marker['dir'])
        (target / 'Saves/0.celeste').write_text('ai save', encoding='utf-8')
        (self.source / 'Content/Maps/1.bin').write_bytes(b'new map')
        updated = game_instance.update(target, log=lambda _: None)
        self.assertEqual((target / 'Content/Maps/1.bin').read_bytes(), b'new map')
        self.assertEqual((target / 'Saves/0.celeste').read_text(encoding='utf-8'), 'ai save')
        self.assertEqual(sorted(p.name for p in (target / 'Mods').iterdir()), ['CelesteAIBridge', 'CelesteAIRuntime'])
        self.assertEqual((target / 'steam_appid.txt').read_text(encoding='ascii'), '480')
        self.assertIn('updated', updated)
        self.assertEqual(game_instance.info(target)['name'], 'main')

    def test_copy_saves_copies_whole_slots_and_never_overwrites(self):
        saves = self.source / 'Saves'
        (saves / '8.celeste').write_text('<SaveData><Name>opus5.5</Name></SaveData>', encoding='utf-8')
        for name in ('8-modsave-Everest.celeste', '8-modsession-Everest.celeste', '8-modsavedata.celeste',
                     '80.celeste', '80-modsave-Everest.celeste', '1-modsave-Everest.celeste', '10.celeste'):
            (saves / name).write_text(name, encoding='utf-8')
        marker = game_instance.create('main', self.source, self.root / 'i', log=lambda _: None)
        target = Path(marker['dir'])
        before = {p.name: p.read_bytes() for p in saves.iterdir()}
        copied = game_instance.copy_saves([8, 0], target, log=lambda _: None)
        self.assertEqual(copied, [{'slot': 8, 'name': 'opus5.5', 'files': 4}, {'slot': 0, 'name': '', 'files': 1}])
        self.assertEqual(sorted(p.name for p in (target / 'Saves').iterdir()),
                         ['0.celeste', '8-modsave-Everest.celeste', '8-modsavedata.celeste',
                          '8-modsession-Everest.celeste', '8.celeste', 'modsettings-Everest.celeste',
                          'settings.celeste'])           # 80、10、1- 开头的都不是槽 8 / 0
        self.assertEqual({p.name: p.read_bytes() for p in saves.iterdir()}, before)   # 源安装原样
        (target / 'Saves/8.celeste').write_text('ai progress', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '已经有存档槽 8'):
            game_instance.copy_saves([10, 8], target, log=lambda _: None)
        self.assertEqual((target / 'Saves/8.celeste').read_text(encoding='utf-8'), 'ai progress')
        self.assertFalse((target / 'Saves/10.celeste').exists())      # 先全部核对，有一个不行就都不复制
        with self.assertRaisesRegex(ValueError, '没有存档槽 3'):
            game_instance.copy_saves([3], target, log=lambda _: None)
        with self.assertRaisesRegex(ValueError, '整数'):
            game_instance.copy_saves([-1], target, log=lambda _: None)
        with self.assertRaisesRegex(ValueError, '不是 AI 副本'):
            game_instance.copy_saves([8], self.source, log=lambda _: None)
        with patch.object(game_instance, 'game_processes', side_effect=lambda d: [1] if Path(d) == self.source.resolve() else []):
            with self.assertRaisesRegex(RuntimeError, '正在运行'):
                game_instance.copy_saves([10], target, log=lambda _: None)

    def test_invalid_markers_are_not_instances(self):
        folder = self.root / 'x'
        folder.mkdir()
        for content in ('not json', '{"format": 2, "window_title": "t"}', '{"format": 1, "window_title": ""}', '[]'):
            (folder / game_instance.MARKER).write_text(content, encoding='utf-8')
            self.assertIsNone(game_instance.info(folder), content)


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.marker = game_instance.create('main', fake_game(Path(self.temp.name) / 'Steam/Celeste'),
                                           Path(self.temp.name) / 'i', log=lambda _: None)

    def test_running_steam_counts_even_when_the_registry_shows_no_user(self):
        # 实测：Steam 重新打开、登录后注册表 ActiveProcess 仍是 0，游戏照样连得上
        with patch.object(game_instance, '_steam_user', return_value=0), \
                patch.object(game_instance, 'steam_running', return_value=True):
            self.assertTrue(game_instance.steam_ready())
        with patch.object(game_instance, '_steam_user', return_value=0), \
                patch.object(game_instance, 'steam_running', return_value=False):
            self.assertFalse(game_instance.steam_ready())

    def test_stale_login_waits_for_the_new_steam_process_and_user(self):
        from unittest.mock import MagicMock
        registry = MagicMock()
        values = {'SteamExe': 'steam.exe', 'ActiveUser': 1234, 'pid': 100}
        registry.QueryValueEx.side_effect = lambda key, name: (values[name], 0)
        running = []
        polls = []

        def tasklist(*args, **kwargs):
            return MagicMock(stdout=''.join(f'"steam.exe","{pid}","Console"\n' for pid in running))

        def advance(_):
            polls.append((values['pid'], values['ActiveUser']))
            if len(polls) == 1:
                running.append(200)  # 客户端更新后已换进程，注册表还是旧的登录记录
            elif len(polls) == 2:
                values.update(pid=200, ActiveUser=0)
            elif len(polls) == 3:
                values.update(ActiveUser=1234)
            else:
                self.fail('新进程已登录，仍未返回')

        with patch.dict(sys.modules, winreg=registry), patch.object(game_instance.sys, 'platform', 'win32'), \
                patch.object(game_instance.subprocess, 'run', side_effect=tasklist), \
                patch.object(game_instance, '_detached') as start, patch.object(game_instance.time, 'sleep', advance):
            self.assertFalse(game_instance.steam_ready())
            game_instance.ensure_steam(log=lambda _: None)
            game_instance.ensure_steam(log=lambda _: None)
        start.assert_called_once_with(['steam.exe', '-silent'])
        self.assertEqual(polls, [(100, 1234), (100, 1234), (200, 0)])

    def test_a_freshly_started_steam_is_awaited_until_it_logs_in(self):
        users = iter([0, 0, 1234])
        with patch.object(game_instance, 'steam_ready', return_value=False), \
                patch.object(game_instance, '_steam_registry', return_value=('steam.exe', 0, 0)), \
                patch.object(game_instance, '_steam_user', side_effect=lambda: next(users)), \
                patch.object(game_instance, '_detached') as start, patch.object(game_instance.time, 'sleep'):
            game_instance.ensure_steam(log=lambda _: None)
        start.assert_called_once_with(['steam.exe', '-silent'])

    def test_stale_login_does_not_skip_timeout_when_the_new_client_never_registers(self):
        with patch.object(game_instance, '_steam_registry', return_value=('steam.exe', 1234, 100)), \
                patch.object(game_instance, 'steam_running', return_value=False), \
                patch.object(game_instance, '_detached') as start, \
                patch.object(game_instance.time, 'monotonic', side_effect=[0, 1, 11]), \
                patch.object(game_instance.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, '没有登录完成'):
                game_instance.ensure_steam(wait_s=10, log=lambda _: None)
        start.assert_called_once_with(['steam.exe', '-silent'])

    def steam_after_start(self, record, clients):
        """静默启动 Steam 以后等了几秒。clients 是 [(从第几秒起, steam.exe 的进程号或 None), ...]；
        record(秒) 给出注册表里的 (ActiveUser, pid)。只替掉注册表、tasklist、启动进程和时钟。"""
        from unittest.mock import MagicMock
        clock, launched, registry = [0.0], [], MagicMock()
        registry.QueryValueEx.side_effect = lambda key, name: (
            {'SteamExe': 'steam.exe', 'ActiveUser': record(clock[0])[0], 'pid': record(clock[0])[1]}[name], 0)

        def tasklist(*args, **kwargs):
            pid = [pid for start, pid in clients if start <= clock[0]][-1] if launched else None
            return MagicMock(stdout=f'"steam.exe","{pid}","Console"\n' if pid else '信息: 没有运行的任务匹配指定标准。\n')

        with patch.dict(sys.modules, winreg=registry), patch.object(game_instance.sys, 'platform', 'win32'), \
                patch.object(game_instance.subprocess, 'run', side_effect=tasklist), \
                patch.object(game_instance, '_detached', side_effect=launched.append), \
                patch.object(game_instance.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(game_instance.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            game_instance.ensure_steam(log=lambda _: None)
        self.assertEqual(launched, [['steam.exe', '-silent']])
        return clock[0]

    def test_a_login_record_steam_never_refreshes_does_not_block_the_launch(self):
        # 实测（12-25，断电重启后）：新的 steam.exe 一秒内登录成功，注册表里却一直是上一次的进程号和用户
        waited = self.steam_after_start(lambda now: (1234, 34812), [(0, 29940)])
        self.assertTrue(game_instance.STEAM_UNLISTED_S <= waited <= game_instance.STEAM_UNLISTED_S + 4, waited)
        # 实测（11-07）：重新打开后两个值一直是 0
        waited = self.steam_after_start(lambda now: (0, 0), [(0, 29940)])
        self.assertTrue(game_instance.STEAM_UNLISTED_S <= waited <= game_instance.STEAM_UNLISTED_S + 4, waited)

    def test_a_replaced_steam_process_restarts_the_unlisted_wait(self):
        # 客户端先更新自己：旧进程退出，换一个新进程再登录
        settle = game_instance.STEAM_UNLISTED_S
        waited = self.steam_after_start(lambda now: (1234, 34812), [(0, 100), (settle - 4, None), (settle, 200)])
        self.assertTrue(2 * settle <= waited <= 2 * settle + 4, waited)

    def test_a_listed_steam_still_waits_for_the_login(self):
        # 登记的就是这个进程、只是还没登录（例如停在登录窗口）：照旧等到登录，等不到就报错
        waited = self.steam_after_start(lambda now: (1234 if now >= 100 else 0, 29940), [(0, 29940)])
        self.assertTrue(100 <= waited <= 104, waited)
        with self.assertRaisesRegex(RuntimeError, '没有登录完成'):
            self.steam_after_start(lambda now: (0, 29940), [(0, 29940)])

    def launch(self, poll, *, on_spawn=None, running=(), background=False):
        class Process:
            pid = 99
            returncode = 1

            def poll(self):
                return poll

        with patch.object(game_instance.sys, 'platform', 'win32'), \
                patch.object(game_instance, 'game_processes', return_value=list(running)), \
                patch.object(game_instance, 'ensure_steam'), \
                patch.object(game_instance, '_detached', side_effect=on_spawn, return_value=Process()) as start, \
                patch.object(game_instance, 'apply_title', return_value=True), \
                patch.object(game_instance.time, 'sleep'):
            self.start = start
            return game_instance.launch(self.marker['dir'], background=background, log=lambda _: None)

    def test_launch_updates_existing_settings_before_the_game_starts(self):
        saves = Path(self.marker['dir']) / 'Saves'
        vanilla = saves / 'settings.celeste'
        everest = saves / 'modsettings-Everest.celeste'
        vanilla.write_bytes(VANILLA_SETTINGS)
        everest.write_bytes(EVEREST_SETTINGS)

        def check_settings(*args, **kwargs):
            self.assertEqual(vanilla.read_bytes(), VANILLA_SETTINGS.replace(b'>true<', b'>false<', 1))
            self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS.replace(b': true', b': false', 1))
            return DEFAULT

        self.assertTrue(self.launch(None, on_spawn=check_settings)['started'])
        self.start.assert_called_once()
        with patch('orchestrator.session_store.replace_file') as replace:
            self.assertTrue(self.launch(None, on_spawn=check_settings)['started'])
        replace.assert_not_called()

    def test_launch_turns_off_legacy_everest_settings_only_if_they_are_used(self):
        target = Path(self.marker['dir'])
        modern = target / 'Saves/modsettings-Everest.celeste'
        legacy = target / 'ModSettings/Everest.yaml'
        legacy.parent.mkdir()
        setting = b'LaunchWithFMODLiveUpdateInEverest: "TRUE"\nDebugModeInEverest: true\n'
        legacy.write_bytes(setting)
        self.assertTrue(self.launch(None)['started'])
        self.assertEqual(legacy.read_bytes(), setting)
        modern.unlink()
        self.assertTrue(self.launch(None)['started'])
        self.assertEqual(legacy.read_bytes(), setting.replace(b'"TRUE"', b'false'))
        self.assertFalse(modern.exists())

    def test_launch_understands_valid_edited_xml_and_yaml_settings(self):
        saves = Path(self.marker['dir']) / 'Saves'
        xml = ('<Settings><Unrelated><LaunchWithFMODLiveUpdate>true</LaunchWithFMODLiveUpdate></Unrelated>'
               '<LaunchWithFMODLiveUpdate >tr<!-- note -->ue</LaunchWithFMODLiveUpdate></Settings>')
        (saves / 'settings.celeste').write_bytes(xml.encode('utf-16'))
        everest = saves / 'modsettings-Everest.celeste'
        for text in ("  'LaunchWithFMODLiveUpdateInEverest': true\r\n  DebugModeInEverest: true\r\n",
                     "{LaunchWithFMODLiveUpdateInEverest: true, DebugModeInEverest: true}\n"):
            with self.subTest(text=text):
                everest.write_bytes(text.encode('utf-8-sig'))
                self.assertTrue(self.launch(None)['started'])
                self.assertEqual(everest.read_bytes(), text.replace(': true', ': false', 1).encode('utf-8-sig'))
        self.assertEqual((saves / 'settings.celeste').read_text(encoding='utf-16'),
                         xml.replace('tr<!-- note -->ue', 'false'))

    def test_launch_preserves_other_keys_after_a_multiline_everest_setting(self):
        everest = Path(self.marker['dir']) / 'Saves/modsettings-Everest.celeste'
        for style in ('|', '|-', '>'):
            with self.subTest(style=style):
                text = f'LaunchWithFMODLiveUpdateInEverest: {style} # audio\r\n  true\r\nDebugModeInEverest: true\r\n'
                everest.write_bytes(text.encode('utf-8'))
                self.assertTrue(self.launch(None)['started'])
                self.assertEqual(everest.read_bytes(), text.replace('  true', '  false').encode('utf-8'))

    def test_launch_handles_utf16_game_settings_without_a_bom(self):
        vanilla = Path(self.marker['dir']) / 'Saves/settings.celeste'
        xml = '<Settings><LaunchWithFMODLiveUpdate>true</LaunchWithFMODLiveUpdate></Settings>'
        for encoding in ('utf-16-le', 'utf-16-be'):
            with self.subTest(encoding=encoding):
                vanilla.write_bytes(xml.encode(encoding))
                self.assertTrue(self.launch(None)['started'])
                self.assertEqual(vanilla.read_bytes(), xml.replace('>true<', '>false<').encode(encoding))

    def test_launch_refuses_a_shared_everest_save_root_before_spawning(self):
        target = Path(self.marker['dir'])
        everest = target / 'Saves/modsettings-Everest.celeste'
        everest.write_bytes(EVEREST_SETTINGS)
        (target / 'everest-env.txt').write_text("'EVEREST_SAVEPATH!'= '..'\n", encoding='utf-16')
        with self.assertRaisesRegex(RuntimeError, 'EVEREST_SAVEPATH'):
            self.launch(None)
        self.start.assert_not_called()
        self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS)

    def test_background_launch_returns_settings_error_to_the_caller(self):
        everest = Path(self.marker['dir']) / 'Saves/modsettings-Everest.celeste'
        everest.write_bytes(b'LaunchWithFMODLiveUpdateInEverest: [')
        with patch.object(game_instance.threading, 'Thread') as worker, \
                self.assertRaisesRegex(RuntimeError, '无法读取 Everest YAML'):
            self.launch(None, background=True)
        worker.assert_not_called()
        self.start.assert_not_called()

    def test_launch_uses_an_existing_save_root_inside_the_instance(self):
        target = Path(self.marker['dir'])
        (target / 'everest-env.txt').write_text('EVEREST_SAVEPATH=profile\n', encoding='utf-8')
        default_settings = target / 'Saves/modsettings-Everest.celeste'
        default_settings.write_bytes(EVEREST_SETTINGS)
        settings = target / 'profile/Saves/modsettings-Everest.celeste'
        settings.parent.mkdir(parents=True)
        settings.write_bytes(EVEREST_SETTINGS)
        self.assertTrue(self.launch(None)['started'])
        self.assertEqual(settings.read_bytes(), EVEREST_SETTINGS.replace(b': true', b': false', 1))
        self.assertEqual(default_settings.read_bytes(), EVEREST_SETTINGS)

    def test_launch_refuses_an_old_copy_that_loads_shared_everest_mods(self):
        target = Path(self.marker['dir'])
        (target / 'EverestXDGFlag').touch()
        everest = target / 'Saves/modsettings-Everest.celeste'
        everest.write_bytes(EVEREST_SETTINGS)
        with self.assertRaisesRegex(RuntimeError, 'EverestXDGFlag'):
            self.launch(None, background=True)
        self.start.assert_not_called()
        self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS)

    def test_failed_settings_replace_blocks_game_and_can_be_retried(self):
        from orchestrator import session_store

        saves = Path(self.marker['dir']) / 'Saves'
        vanilla = saves / 'settings.celeste'
        everest = saves / 'modsettings-Everest.celeste'
        vanilla.write_bytes(VANILLA_SETTINGS)
        everest.write_bytes(EVEREST_SETTINGS)
        replace = session_store.replace_file

        def replace_only_first(pending, destination):
            if destination == everest:
                raise PermissionError('settings are locked')
            return replace(pending, destination)

        with patch.object(session_store, 'replace_file', side_effect=replace_only_first), \
                self.assertRaisesRegex(PermissionError, 'settings are locked'):
            self.launch(None)
        self.start.assert_not_called()
        self.assertEqual(vanilla.read_bytes(), VANILLA_SETTINGS.replace(b'>true<', b'>false<', 1))
        self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS)
        self.assertFalse(list(saves.glob('*.tmp')))
        self.assertTrue(self.launch(None)['started'])
        self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS.replace(b': true', b': false', 1))

    def test_running_copy_is_not_reconfigured(self):
        everest = Path(self.marker['dir']) / 'Saves/modsettings-Everest.celeste'
        everest.write_bytes(EVEREST_SETTINGS)
        self.assertFalse(self.launch(None, running=[99])['started'])
        self.start.assert_not_called()
        self.assertEqual(everest.read_bytes(), EVEREST_SETTINGS)

    def registry(self, values):
        """假的 winreg：values = {(HKCU|HKLM, 程序路径): 兼容性设置}。"""
        class Key:
            def __init__(self, items):
                self.items = items

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeWinreg:
            HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE = 'HKCU', 'HKLM'

            @staticmethod
            def OpenKey(hive, path):
                assert path == r'Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers'
                return Key([(name, value, 1) for (where, name), value in values.items() if where == hive])

            @staticmethod
            def EnumValue(key, index):
                if index >= len(key.items):
                    raise OSError('no more values')
                return key.items[index]

        environ = {k: v for k, v in os.environ.items() if k != '__COMPAT_LAYER'}
        return patch.dict(sys.modules, {'winreg': FakeWinreg}), patch.dict(os.environ, environ, clear=True)

    def launched_layer(self, values):
        modules, environ = self.registry(values)
        with modules, environ:
            self.launch(None)
        env = self.start.call_args.kwargs.get('env')
        return None if env is None else env.get('__COMPAT_LAYER')

    def test_launch_passes_the_compatibility_settings_like_steam(self):
        # 实测（150% 缩放）：Steam 启动的个人游戏带 __COMPAT_LAYER=HighDpiAware、窗口 1920×1080 物理像素；
        # 控制台直接启动的副本不认注册表里的同一设置，窗口被放大成 2880×1620、画面发虚
        instance = str(Path(self.marker['dir']) / 'Celeste.exe')
        source = str(Path(self.marker['source']) / 'Celeste.exe')
        self.assertEqual(self.launched_layer({('HKCU', instance): '~ HIGHDPIAWARE'}), 'HIGHDPIAWARE')
        self.assertEqual(self.launched_layer({('HKCU', instance): 'DPIUNAWARE', ('HKCU', source): 'HIGHDPIAWARE'}),
                         'DPIUNAWARE')
        # 副本自己没设时沿用个人游戏的设置；提权类选项不放进环境变量（会让启动直接失败）
        self.assertEqual(self.launched_layer({('HKLM', source): '~ RUNASADMIN HIGHDPIAWARE'}), 'HIGHDPIAWARE')
        self.assertIsNone(self.launched_layer({('HKCU', source): 'RUNASADMIN'}))
        self.assertIsNone(self.launched_layer({}))

    def test_an_existing_compatibility_variable_is_left_alone(self):
        modules, environ = self.registry({('HKCU', str(Path(self.marker['dir']) / 'Celeste.exe')): 'HIGHDPIAWARE'})
        with modules, environ, patch.dict(os.environ, {'__COMPAT_LAYER': 'RunAsInvoker'}):
            self.launch(None)
        self.assertIsNone(self.start.call_args.kwargs.get('env'))

    def test_launch_reports_a_game_that_exits_right_away(self):
        self.assertEqual(self.launch(None)['pid'], 99)
        with self.assertRaisesRegex(RuntimeError, '启动后退出了.*Steam'):
            self.launch(1)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.recording_config = patch('orchestrator.recording.LOCAL_CONFIG', self.root / 'local.recording.json')
        self.recording_config.start()
        self.addCleanup(self.recording_config.stop)
        self.source = fake_game(self.root / 'Steam/Celeste')
        self.marker = game_instance.create('main', self.source, self.root / 'instances/main', log=lambda _: None)
        os.environ.pop('CELESTE_DIR', None)
        self.prefs = patch.object(gamepaths, '_console_prefs', return_value={'celeste_dir': self.marker['dir']})
        self.prefs.start()
        self.addCleanup(self.prefs.stop)
        self.deploy = patch.object(gamepaths, '_deploy_answers', return_value={})
        self.deploy.start()
        self.addCleanup(self.deploy.stop)

    def hello(self, runtime):
        return {'bridge': '1.10.1', 'create_save': True, 'dialog_choices': True, 'story_text': True,
                'entry_guard': True, 'runtime_path': runtime, 'process_id': 7}

    def test_current_follows_the_configured_game_location_only(self):
        self.assertEqual(game_instance.current()['dir'], self.marker['dir'])
        self.assertEqual(gamepaths.celeste_dir_info()['instance']['name'], 'main')
        with patch.object(gamepaths, '_console_prefs', return_value={'celeste_dir': str(self.source)}):
            self.assertIsNone(game_instance.current())
            self.assertIsNone(gamepaths.celeste_dir_info()['instance'])
        with patch.object(gamepaths, '_console_prefs', return_value={}):
            self.assertIsNone(game_instance.current())   # 自动查找到的游戏不算副本模式

    def test_identity_accepts_only_the_instance_bridge(self):
        inside = str(Path(self.marker['dir']) / 'Mods/CelesteAIRuntime/bin/CelesteAIRuntime.dll')
        outside = str(self.source / 'Mods/CelesteAIRuntime/bin/CelesteAIRuntime.dll')
        with patch('orchestrator.action_policy.require_pico8_guard'):
            self.assertEqual(game_instance.check_identity(self.hello(inside))['name'], 'main')
            with self.assertRaisesRegex(RuntimeError, '不是 AI 副本'):
                validate_bridge(self.hello(outside))
            with self.assertRaisesRegex(RuntimeError, '没有报告模组路径'):
                validate_bridge(self.hello(None))
            with patch.object(gamepaths, '_console_prefs', return_value={'celeste_dir': str(self.source)}):
                self.assertIsNone(game_instance.check_identity(self.hello(outside)))   # 不是副本模式：照旧

    def test_obs_captures_the_instance_window_by_title(self):
        from tools import obs_setup
        cfg = obs_setup.load_config()
        self.assertEqual(obs_setup.capture_target(cfg), ('Celeste AI Play:SDL_app:Celeste.exe', 1))
        sources = {s['id']: s['settings'] for s in obs_setup.scene_collection(cfg)['sources']}
        self.assertEqual((sources['game_capture']['window'], sources['game_capture']['priority']),
                         ('Celeste AI Play:SDL_app:Celeste.exe', 1))
        self.assertEqual(sources['wasapi_process_output_capture']['priority'], 1)
        with patch.object(gamepaths, '_console_prefs', return_value={'celeste_dir': str(self.source)}):
            self.assertEqual(obs_setup.capture_target(cfg), (cfg['game_window'], 2))

    def test_existing_obs_collection_is_retargeted_only_while_obs_is_closed(self):
        from tools import obs_setup
        for local in ({}, {'collection': '我的测试场景 2', 'collection_file': 'my_test_scene_2'}):
            with self.subTest(local=local):
                (self.root / 'local.recording.json').write_text(json.dumps(local), encoding='utf-8')
                cfg = obs_setup.load_config()
                with patch.object(gamepaths, '_console_prefs', return_value={'celeste_dir': str(self.source)}):
                    collection = obs_setup.scene_collection(cfg)
                custom = {'id': 'game_capture', 'name': 'other', 'settings': {'window': 'Other:Cls:other.exe', 'priority': 2}}
                collection['sources'].append(custom)
                path = self.root / 'obs/basic/scenes' / f"{cfg.get('collection_file', cfg['collection'])}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(collection), encoding='utf-8')
                original = path.read_bytes()
                with patch.object(obs_setup, 'obs_config_dir', return_value=self.root / 'obs'), \
                     patch.object(obs_setup, 'obs_running', return_value=True), \
                     patch.object(obs_setup, 'plugin_log_status', return_value={}):
                    self.assertFalse(obs_setup.sync_game_capture(path, cfg))
                    self.assertEqual(path.read_bytes(), original)
                    self.assertIn('关闭 OBS', obs_setup.capture_mismatch(cfg))
                with patch.object(obs_setup, 'obs_config_dir', return_value=self.root / 'obs'), \
                     patch.object(obs_setup, 'obs_running', return_value=False), \
                     patch.object(obs_setup, 'plugin_log_status', return_value={}):
                    self.assertTrue(obs_setup.sync_game_capture(path, cfg))
                    self.assertIsNone(obs_setup.capture_mismatch(cfg))
                data = json.loads(path.read_text(encoding='utf-8'))
                windows = {s['name']: (s['settings']['window'], s['settings']['priority'])
                           for s in data['sources'] if s['id'] in obs_setup.GAME_SOURCES}
                self.assertEqual(windows['Celeste 游戏画面'], ('Celeste AI Play:SDL_app:Celeste.exe', 1))
                self.assertEqual(windows['Celeste 游戏声音'], ('Celeste AI Play:SDL_app:Celeste.exe', 1))
                self.assertEqual(windows['other'], ('Other:Cls:other.exe', 2))


if __name__ == '__main__':
    unittest.main()
